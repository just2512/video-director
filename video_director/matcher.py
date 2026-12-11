"""Asset Matcher：场景 ↔ 素材内容匹配（用户 2026-09-18 点名的核心剪辑价值）。

双路匹配（§十/十一）：
- LLM 语义匹配（主路）：场景 text/role × 素材 description/narrative_concepts，
  LLM 判断"哪个素材最适合表达这句话"，不是词面匹配
- 确定性标签匹配（fallback）：字符级 tag 重合度 + 未用优先，无 LLM 也可跑

匹配输出：每个场景的素材候选优先序，供 ContentMatchPlanner 消费。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from loguru import logger

from video_director.models import AssetRef
from video_director.source_usage_policy import (
    NEVER_REUSE, enforce_assignments,
)


class MatcherError(Exception):
    pass


MATCH_PROMPT = """你是视频剪辑的素材匹配师。给定若干视频素材的语义描述，为每个文案场景选出最匹配的素材。

素材清单（id: 描述 / 叙事概念）：
{assets_desc}

文案场景（id: 文本）：
{scenes_desc}

规则：
1. 画面要能"表达"这句话的意思（语义匹配，不是词面匹配）
2. 每个素材最多用一次（用过的不再选）
3. 素材少于场景时，选最合适的重复使用，但优先覆盖未用素材
4. 只能输出 JSON，格式：
{{"assignments": [{{"scene_id": "S01", "asset_id": "v1"}}, ...]}}"""


# ---------------------------------------------------------------------------
# 概念桥接（§11：词面匹配的根本盲区——"付之一炬"≠"焚烧"字面重合）
# ---------------------------------------------------------------------------
# 场景词 → 视频标注常用概念词。标注端词汇由 bootstrap manifest 约定，
# 此表只做"文案用语 → 标注概念"的单向扩展，出现命中即给足权重。
CONCEPT_BRIDGES: Dict[str, List[str]] = {
    # 焚烧类
    "炬": ["焚烧", "火焰", "烧毁"], "焚": ["焚烧", "火焰"], "烧": ["焚烧", "火焰"],
    "付之一炬": ["焚烧"], "销毁": ["焚烧"],
    # 丧葬类
    "陪葬": ["送葬", "棺椁", "墓室", "古墓"], "入土": ["古墓", "坟冢", "埋葬"],
    "下葬": ["古墓", "坟冢", "送葬"], "埋": ["坟冢", "封土"], "葬": ["送葬", "坟冢"],
    "墓": ["古墓", "墓室", "坟冢"], "坟": ["坟冢"], "棺": ["棺椁", "抬棺"],
    "送葬": ["送葬队伍", "仪仗"], "抬棺": ["抬棺力士"], "力士": ["抬棺力士"],
    "坟冢": ["坟冢"], "封土": ["封土"],
    # 战争/人物类
    "战神": ["将军", "出征", "战场"], "横扫": ["出征", "军队", "战场"],
    "征战": ["出征", "战场", "军队"], "大明": ["宫廷", "龙袍"], "皇帝": ["宫廷", "龙袍"],
    "朱元璋": ["宫廷", "圣旨"], "圣旨": ["圣旨", "文书"], "赐": ["宫廷", "圣旨"],
    # 空间/悬念类
    "空荡": ["空荡", "墓室"], "空荡荡": ["空荡"], "没位置": ["墓室", "空荡"],
    "战利品": ["战利品", "谜团"], "掌心": ["谜团"], "到底": ["谜团", "悬疑"],
    "谜": ["谜团", "悬疑"], "去向": ["谜团"], "谁": ["谜团"],
    # 时间/氛围类
    "夜": ["夜色", "月夜"], "月": ["月夜", "满月"], "当年": ["历史"],
}


def _expand_scene_text(scene_text: str) -> set:
    """场景文本 → 概念扩展词集（原文 chars + 桥接词）。"""
    expanded = set(scene_text)
    for word, concepts in CONCEPT_BRIDGES.items():
        if word in scene_text:
            expanded.update(concepts)
    return expanded


_FILENAME_KEYWORD_STOP_WORDS = {
    "clip", "clips", "video", "videos", "movie", "movies", "media",
    "file", "files", "output", "export", "render", "recording",
    "recordings", "untitled",
}


def _filename_keywords(asset: AssetRef) -> List[str]:
    """零依赖素材语义来源：从文件名 stem 提取中文关键词候选。

    用户素材常带语义文件名（"战场出征.mp4"、"送葬队伍_2.mp4"、"factory-tour.mp4"）。
    提取规则：连续中文片段按 2 字滑动切词 + 完整片段，英文按分隔符切词。
    这是无 API key、无手工标注、无本地模型时的核心匹配信号。
    """
    stem = Path(asset.file).stem
    kw = set()
    # 连续中文片段（≥2 字）
    for seg in re.findall(r"[一-鿿]{2,}", stem):
        kw.add(seg)                    # 完整片段
        for i in range(len(seg) - 1):  # 2 字滑动
            kw.add(seg[i:i + 2])
    # 英文/数字片段（用 - _ 空格 分隔）
    for seg in re.split(r"[-_\s]+", stem):
        s = seg.strip().lower()
        if re.match(r"^[a-z]{3,}$", s) and s not in _FILENAME_KEYWORD_STOP_WORDS:
            kw.add(s)
    return list(kw)


@dataclass(frozen=True)
class Candidate:
    """A material-level retrieval candidate; time bounds cover the whole asset in P0'."""

    asset_id: str
    start: float = 0.0
    end: Optional[float] = None
    score_components: Dict[str, float] = field(default_factory=dict)
    provenance: Dict[str, Any] = field(default_factory=dict)
    score_component_status: Dict[str, str] = field(default_factory=dict)
    ranking_score: Optional[float] = None

    @property
    def score(self) -> float:
        if self.ranking_score is not None:
            return round(float(self.ranking_score), 9)
        return round(sum(float(value) for value in self.score_components.values()), 6)

    def to_dict(self) -> dict:
        return {
            "asset_id": self.asset_id,
            "start": self.start,
            "end": self.end,
            "score": self.score,
            "score_components": dict(self.score_components),
            "score_component_status": dict(self.score_component_status),
            "provenance": dict(self.provenance),
        }


def _score_asset(scene_text: str, asset: AssetRef) -> Dict[str, float]:
    expanded = _expand_scene_text(scene_text)
    asset_keywords = list(asset.keywords)
    filename_keywords = [
        keyword for keyword in _filename_keywords(asset)
        if keyword not in asset_keywords
    ]

    def overlap_score(tags: Sequence[str]) -> float:
        score = 0.0
        for tag in tags:
            chars = [c for c in tag if not c.isspace()]
            if not chars:
                continue
            hits = sum(1 for c in chars if c in expanded)
            if hits == len(chars):
                score += 2.0
            elif hits > 0:
                score += hits / len(chars)
        return score

    keyword_score = overlap_score(asset_keywords)
    filename_score = overlap_score(filename_keywords)
    sources = asset_keywords + filename_keywords

    blob = " ".join(sources) + " " + (asset.description or "")
    concept_score = sum(
        3.0 for word in expanded - set(scene_text)
        if len(word) >= 2 and word in blob
    )
    description_score = 0.0
    if asset.description:
        dhits = sum(1 for char in set(asset.description) if char in expanded)
        description_score = min(dhits * 0.05, 0.6)

    return {
        "keyword_overlap": round(keyword_score, 6),
        "filename_metadata_overlap": round(filename_score, 6),
        "concept_bridge": round(concept_score, 6),
        "description_overlap": round(description_score, 6),
    }


def _score_component_status(asset: AssetRef) -> Dict[str, str]:
    """Distinguish evaluated zero scores from missing or unintegrated channels."""
    return {
        "keyword_overlap": (
            "EVALUATED" if any(str(item).strip() for item in asset.keywords)
            else "NOT_PROVIDED"
        ),
        "filename_metadata_overlap": (
            "EVALUATED" if _filename_keywords(asset) else "NOT_PROVIDED"
        ),
        "concept_bridge": "EVALUATED",
        "description_overlap": (
            "EVALUATED" if str(asset.description or "").strip()
            else "NOT_PROVIDED"
        ),
        "embedding": "NOT_INTEGRATED",
        "ocr": "NOT_INTEGRATED",
        "asr": "NOT_INTEGRATED",
    }

def _constraint_values(value: Any) -> List[str]:
    """Normalize a constraint field without splitting scalar text into characters."""
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [
            item.strip() for item in value
            if isinstance(item, str) and item.strip()
        ]
    return []


def _metadata_constraint_conflicts(scene_requirement: str | dict, asset: AssetRef) -> List[dict]:
    """Reject only explicit positive metadata contradicting a must-not-show rule.

    This is deliberately conservative: descriptions and absent must-show evidence
    are not treated as visual facts. Exact keyword/full-filename matches are
    auditable metadata conflicts, not claims about unseen pixels.
    """
    if not isinstance(scene_requirement, dict):
        return []
    prohibited = _constraint_values(scene_requirement.get("must_not_show"))
    if not prohibited:
        return []

    sources: Dict[str, set[str]] = {"asset_keywords": set(), "filename_stem": set()}
    for value in (getattr(asset, "keywords", None) or []):
        if isinstance(value, str) and value.strip():
            sources["asset_keywords"].add(re.sub(r"\s+", "", value).casefold())
    filename_stem = Path(asset.file).stem
    if filename_stem.strip():
        # Use the complete stem, not recall bigrams: "无酒瓶场景" must not be
        # rejected merely because its Chinese bigrams contain "酒瓶".
        sources["filename_stem"].add(re.sub(r"\s+", "", filename_stem).casefold())

    conflicts = []
    for constraint in prohibited:
        normalized = re.sub(r"\s+", "", constraint).casefold()
        if not normalized:
            continue
        for source, terms in sources.items():
            if normalized in terms:
                conflicts.append({
                    "constraint": constraint,
                    "source": source,
                    "evidence": constraint,
                    "reason": "EXACT_METADATA_MATCH_FOR_MUST_NOT_SHOW",
                })
                break
    return conflicts


def retrieve_candidates(
    scene_requirement: str | dict,
    assets: Dict[str, AssetRef],
    *,
    used_asset_ids: Sequence[str] = (),
    rejections_out: Optional[List[dict]] = None,
) -> List[Candidate]:
    """Return every positive-evidence video candidate, ordered by deterministic score.

    This is the material-level P0' retriever. P0 can later replace only this
    retrieval boundary with shot-segment candidates; allocation stays separate.
    """
    if isinstance(scene_requirement, dict):
        scene_text = str(scene_requirement.get("text") or "")
    else:
        scene_text = str(scene_requirement or "")
    used = set(used_asset_ids)
    candidates: List[Candidate] = []

    if rejections_out is not None:
        rejections_out.clear()
    for aid, asset in assets.items():
        if asset.type != "video":
            continue
        conflicts = _metadata_constraint_conflicts(scene_requirement, asset)
        if conflicts:
            if rejections_out is not None:
                rejections_out.append({
                    "asset_id": aid,
                    "status": "REJECTED",
                    "reason": "MUST_NOT_SHOW_METADATA_CONFLICT",
                    "evidence": conflicts,
                })
            continue
        has_signal = bool(asset.keywords or asset.description or _filename_keywords(asset))
        if not has_signal:
            continue
        components = _score_asset(scene_text, asset)
        component_status = _score_component_status(asset)
        if aid not in used:
            components["unused_asset_preference"] = 0.5
            component_status["unused_asset_preference"] = "RANKING_ADJUSTMENT"
        candidate = Candidate(
            asset_id=aid,
            start=0.0,
            end=(float(asset.duration) if asset.duration and asset.duration > 0 else None),
            score_components=components,
            score_component_status=component_status,
            provenance={
                "source": "deterministic",
                "index_version": "asset-text-v1",
                "evidence": [
                    key for key, value in components.items()
                    if value > 0 and key != "unused_asset_preference"
                ],
                "ranking_adjustments": [
                    key for key in components if key == "unused_asset_preference"
                ],
                "score_sources": {
                    "keyword_overlap": ["asset_keywords"],
                    "filename_metadata_overlap": ["filename_stem"],
                    "description_overlap": ["asset_description"],
                },
                "constraints": {
                    "must_show": _constraint_values(scene_requirement.get("must_show")) if isinstance(scene_requirement, dict) else [],
                    "must_not_show": _constraint_values(scene_requirement.get("must_not_show")) if isinstance(scene_requirement, dict) else [],
                    "evaluation": "NOT_EVALUATED_BY_DETERMINISTIC_METADATA_RETRIEVER",
                },
            },
        )
        # A ranking preference is not retrieval evidence. Keep the positive
        # evidence gate independent from reuse/ordering adjustments. P0' keeps
        # weak positive candidates for later calibrated ranking/rejection.
        evidence_score = sum(
            float(value) for key, value in components.items()
            if key != "unused_asset_preference"
        )
        if evidence_score > 0.0:
            candidates.append(candidate)

    candidates.sort(key=lambda item: (-item.score, item.asset_id))
    return candidates


class CandidateRetriever:
    """Material-level hybrid retriever; global allocation remains unchanged."""

    def __init__(self, assets: Dict[str, AssetRef]):
        self._assets = assets
        self.rejections_by_scene: Dict[str, List[dict]] = {}

    def retrieve(self, shot_requirement: str | dict) -> List[Candidate]:
        rejected: List[dict] = []
        candidates = retrieve_candidates(
            shot_requirement, self._assets, rejections_out=rejected,
        )
        scene_id = str(shot_requirement.get("id") or "") if isinstance(shot_requirement, dict) else ""
        self.rejections_by_scene[scene_id] = rejected

        scene_text = (
            str(shot_requirement.get("text") or "")
            if isinstance(shot_requirement, dict) else str(shot_requirement or "")
        )
        embedding_query = (
            str(shot_requirement.get("embedding_query") or "").strip()
            if isinstance(shot_requirement, dict) else ""
        )
        embedding_query_source = "director_visual_intent" if embedding_query else "scene_text"
        if not embedding_query:
            embedding_query = scene_text
        try:
            # Optional local path: no configured checkpoint means the existing
            # deterministic retriever is returned byte-for-byte behaviorally.
            from video_director.local_embedding_retriever import (
                get_configured_provider,
                rank_assets_by_embedding,
            )
            provider = get_configured_provider()
            if provider is None:
                return candidates
            vector_rows = rank_assets_by_embedding(
                embedding_query, self._assets, provider=provider,
            )
        except Exception as exc:
            logger.warning(f"local embedding unavailable; preserving deterministic retrieval: {exc}")
            return candidates

        rejected_ids = {
            str(item.get("asset_id") or "")
            for item in rejected
            if item.get("status") == "REJECTED"
        }
        vector_rows = [
            row for row in vector_rows
            if isinstance(row, dict) and str(row.get("asset_id") or "") not in rejected_ids
        ]
        if not vector_rows:
            return candidates

        deterministic_rank = {
            item.asset_id: rank
            for rank, item in enumerate(candidates, start=1)
        }
        vector_rank = {
            str(row["asset_id"]): rank
            for rank, row in enumerate(vector_rows, start=1)
        }
        vector_by_id = {str(row["asset_id"]): row for row in vector_rows}
        existing_by_id = {item.asset_id: item for item in candidates}
        merged: List[Candidate] = []

        # Reciprocal-rank fusion combines the existing metadata retriever and
        # the local visual retriever without pretending their raw scores share
        # a calibrated numeric scale. It is ranking only, never a reject gate.
        for asset_id in sorted(set(existing_by_id) | set(vector_by_id)):
            existing = existing_by_id.get(asset_id)
            visual = vector_by_id.get(asset_id)
            components = dict(existing.score_components) if existing else {}
            statuses = dict(existing.score_component_status) if existing else {
                "keyword_overlap": "NOT_EVALUATED",
                "filename_metadata_overlap": "NOT_EVALUATED",
                "concept_bridge": "NOT_EVALUATED",
                "description_overlap": "NOT_EVALUATED",
                "embedding": "NOT_INTEGRATED",
                "ocr": "NOT_INTEGRATED",
                "asr": "NOT_INTEGRATED",
            }
            provenance = dict(existing.provenance) if existing else {
                "source": "local_embedding",
                "index_version": "ffmpeg-shot-index-v1",
                "evidence": [],
                "constraints": {
                    "must_show": _constraint_values(shot_requirement.get("must_show")) if isinstance(shot_requirement, dict) else [],
                    "must_not_show": _constraint_values(shot_requirement.get("must_not_show")) if isinstance(shot_requirement, dict) else [],
                    "evaluation": "NOT_EVALUATED_BY_LOCAL_EMBEDDING",
                },
            }
            fusion_score = 0.0
            if asset_id in deterministic_rank:
                fusion_score += 1.0 / (60 + deterministic_rank[asset_id])
            if visual is not None:
                raw_score = visual.get("score")
                if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                    continue
                components["embedding"] = float(raw_score)
                statuses["embedding"] = "EVALUATED"
                fusion_score += 1.0 / (60 + vector_rank[asset_id])
                provenance["embedding"] = dict(visual.get("provenance") or {})
                provenance["embedding"]["query_source"] = embedding_query_source
                provenance["embedding"]["cosine_similarity"] = float(raw_score)
                provenance["evidence"] = list(provenance.get("evidence") or [])
                if "embedding" not in provenance["evidence"]:
                    provenance["evidence"].append("embedding")
            else:
                statuses["embedding"] = "NOT_AVAILABLE"
            components["retrieval_rank_fusion"] = fusion_score
            provenance["retrieval_fusion"] = {
                "method": "reciprocal_rank_fusion",
                "constant": 60,
                "deterministic_rank": deterministic_rank.get(asset_id),
                "embedding_rank": vector_rank.get(asset_id),
                "used_for": "ranking_only",
            }
            if existing is not None and visual is not None:
                provenance["source"] = "hybrid"
            elif visual is not None:
                provenance["source"] = "local_embedding"
            visual_start = (
                float(visual["start"])
                if visual is not None and visual.get("start") is not None
                else (existing.start if existing is not None else 0.0)
            )
            visual_end = (
                float(visual["end"])
                if visual is not None and visual.get("end") is not None
                else (
                    existing.end if existing is not None
                    else (
                        float(self._assets[asset_id].duration)
                        if self._assets[asset_id].duration and self._assets[asset_id].duration > 0
                        else None
                    )
                )
            )
            merged.append(Candidate(
                asset_id=asset_id,
                start=visual_start,
                end=visual_end,
                score_components=components,
                provenance=provenance,
                score_component_status=statuses,
                ranking_score=fusion_score,
            ))
        merged.sort(key=lambda item: (-item.score, item.asset_id))
        return merged


def deterministic_match(
    scene_texts: List[str] | str,
    scene_ids: List[str] | str,
    assets: Dict[str, AssetRef],
    used: set,
) -> Optional[str]:
    """Compatibility wrapper: return the highest-ranked positive candidate."""
    text = scene_texts if isinstance(scene_texts, str) else " ".join(scene_texts)
    candidates = retrieve_candidates(text, assets, used_asset_ids=tuple(used))
    return candidates[0].asset_id if candidates else None


def _global_unique_assignment(
    scenes: Sequence[dict],
    candidates_by_scene: Dict[str, List[Candidate]],
) -> Dict[str, str]:
    """Maximum-weight one-to-one assignment using a rectangular Hungarian solver.

    One dummy column per scene permits explicit unmatched results. Only positive
    candidate edges can become assignments; absent edges never invent a match.
    """
    scene_ids = [str(scene["id"]) for scene in scenes]
    asset_ids = sorted({
        candidate.asset_id
        for candidates in candidates_by_scene.values()
        for candidate in candidates
    })
    n = len(scene_ids)
    asset_count = len(asset_ids)
    if not n or not asset_count:
        return {}

    # Normalize within each scene before comparing assignments across scenes;
    # raw overlap counts grow with query length and are not cross-query calibrated.
    scores = {}
    for sid, candidates in candidates_by_scene.items():
        scale = max((candidate.score for candidate in candidates), default=0.0)
        if scale <= 0:
            continue
        for candidate in candidates:
            scores[(sid, candidate.asset_id)] = candidate.score / scale
    # Maximize cardinality first, then total evidence score. The bonus exceeds
    # the largest possible score swing across all scenes, so one additional
    # positive match always beats any score-only rearrangement.
    cardinality_bonus = (max(scores.values(), default=0.0) + 1.0) * (n + 1)
    # Minimization costs: negative (cardinality bonus + score) for positive
    # candidate edges; missing edges and per-scene dummy columns cost zero.
    m = asset_count + n
    cost = []
    for sid in scene_ids:
        row = []
        for aid in asset_ids:
            score = scores.get((sid, aid), 0.0)
            row.append(-(cardinality_bonus + score) if score > 0 else 0.0)
        row.extend([0.0] * n)
        cost.append(row)

    # Hungarian algorithm, 1-indexed potentials; n <= m by construction.
    u = [0.0] * (n + 1)
    v = [0.0] * (m + 1)
    p = [0] * (m + 1)
    way = [0] * (m + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [float("inf")] * (m + 1)
        used_cols = [False] * (m + 1)
        while True:
            used_cols[j0] = True
            i0 = p[j0]
            delta = float("inf")
            j1 = 0
            for j in range(1, m + 1):
                if used_cols[j]:
                    continue
                cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                if cur < minv[j]:
                    minv[j] = cur
                    way[j] = j0
                if minv[j] < delta:
                    delta = minv[j]
                    j1 = j
            for j in range(m + 1):
                if used_cols[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break

    assigned_cols = {}
    for j in range(1, m + 1):
        if p[j]:
            assigned_cols[p[j] - 1] = j - 1

    result: Dict[str, str] = {}
    for row_index, column in assigned_cols.items():
        if column >= asset_count:
            continue
        sid = scene_ids[row_index]
        aid = asset_ids[column]
        if scores.get((sid, aid), 0.0) > 0:
            result[sid] = aid
    return result

def llm_match(
    scenes: List[dict],
    assets: Dict[str, AssetRef],
    llm_call,
) -> Dict[str, str]:
    """LLM 语义匹配（主路）。llm_call(prompt) -> str 由调用方注入。

    返回 {scene_id: asset_id}。失败抛 MatcherError（调用方降级 deterministic）。
    """
    assets_desc = "\n".join(
        f"- {aid}: {a.description or '（无描述）'} / 概念: {', '.join(a.keywords) or '无'}"
        for aid, a in assets.items()
        if a.type == "video"
    )
    # §七.2 契约：must_show/must_not_show 进匹配上下文——「必须呈现人物停顿」
    # 或「禁止出现与文案不符的细节」直接影响素材适配判断。
    def _scene_line(s: dict) -> str:
        line = f"- {s['id']}: {s['text']}"
        # Accept both scalar text and list/tuple constraints. A scalar must
        # remain one semantic phrase rather than being split into characters.
        show = _constraint_values(s.get("must_show"))
        not_show = _constraint_values(s.get("must_not_show"))
        if show:
            line += f"｜必须呈现: {'、'.join(show)}"
        if not_show:
            line += f"｜禁止呈现: {'、'.join(not_show)}"
        return line

    scenes_desc = "\n".join(_scene_line(s) for s in scenes)
    prompt = MATCH_PROMPT.format(assets_desc=assets_desc, scenes_desc=scenes_desc)
    raw = llm_call(prompt)
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0:
        raise MatcherError(f"LLM 匹配输出无 JSON: {raw[:200]}")
    parsed = json.loads(raw[start : end + 1])
    scene_ids = {s["id"] for s in scenes}
    video_ids = {k for k, v in assets.items() if v.type == "video"}
    assignments = {}
    for a in parsed.get("assignments", []):
        sid, aid = a.get("scene_id"), a.get("asset_id")
        # 注意：scenes 是 dict 列表，「sid in scenes」比较元素相等永远 False，
        # 会让 LLM 匹配整体失效（永远「结果为空」）。必须按 id 集合判定。
        if sid in scene_ids and aid in video_ids:
            assignments[sid] = aid
    if not assignments:
        raise MatcherError("LLM 匹配结果为空")
    return assignments


def match_assets(
    scenes: List[dict],
    assets: Dict[str, AssetRef],
    llm_call=None,
    *,
    policy_by_scene: Optional[Dict[str, Dict[str, str]]] = None,
    policy_decisions_out: Optional[List[dict]] = None,
    provenance_out: Optional[Dict[str, str]] = None,
    semantic_verdicts_out: Optional[Dict[str, str]] = None,
    candidate_results_out: Optional[List[dict]] = None,
    match_results_out: Optional[List[dict]] = None,
) -> Dict[str, str]:
    """Retrieve multiple evidence-backed candidates and globally allocate them.

    The return mapping contains only matched scenes. Unmatched scenes are
    exposed through match_results_out; no sequential or arbitrary fallback is
    manufactured. This remains a matching-layer contract, not a FilmDocument
    or timeline UNMATCHED implementation.
    """
    scene_ids = [str(scene["id"]) for scene in scenes]
    if policy_decisions_out is not None:
        policy_decisions_out.clear()
    assignments: Dict[str, str] = {}
    provenance: Dict[str, str] = {}
    retriever = CandidateRetriever(assets)
    candidates_by_scene: Dict[str, List[Candidate]] = {
        sid: retriever.retrieve(scene) for sid, scene in zip(scene_ids, scenes)
    }
    rejections_by_scene = dict(retriever.rejections_by_scene)

    # LLM selection is retained as an explicit candidate, not treated as a
    # complete assignment. Its preference is a rank boost, not a calibrated
    # probability or a cross-model similarity score.
    if llm_call is not None:
        try:
            llm_assignments = llm_match(scenes, assets, llm_call)
            for sid, aid in llm_assignments.items():
                current = candidates_by_scene.get(sid, [])
                # An LLM rank preference cannot override an explicit metadata
                # contradiction already rejected by the deterministic gate.
                if any(item.get("asset_id") == aid for item in rejections_by_scene.get(sid, [])):
                    continue
                existing = next((item for item in current if item.asset_id == aid), None)
                highest = max((item.score for item in current), default=0.0)
                components = dict(existing.score_components) if existing else {}
                # With the local visual route active, LLM selection is a third
                # rank signal. Do not let an arbitrary raw-score boost erase
                # visual/metadata agreement; fuse its rank on the same RRF scale.
                hybrid_active = any(item.ranking_score is not None for item in current)
                llm_rank_score = 1.0 / 61.0
                components["llm_rank_preference"] = (
                    llm_rank_score if hybrid_active else highest + 1.0
                )
                component_status = dict(existing.score_component_status) if existing else {
                    "keyword_overlap": "NOT_EVALUATED",
                    "filename_metadata_overlap": "NOT_EVALUATED",
                    "concept_bridge": "NOT_EVALUATED",
                    "description_overlap": "NOT_EVALUATED",
                    "embedding": "NOT_INTEGRATED",
                    "ocr": "NOT_INTEGRATED",
                    "asr": "NOT_INTEGRATED",
                }
                component_status["llm_rank_preference"] = "RANKING_ADJUSTMENT"
                duration = assets[aid].duration
                llm_provenance = {
                        "source": "llm",
                        "index_version": "llm-match-v1",
                        "evidence": ["llm_scene_asset_selection"],
                        "constraints": {
                            "must_show": _constraint_values(next((scene.get("must_show") for scene in scenes if str(scene.get("id")) == sid), None)),
                            "must_not_show": _constraint_values(next((scene.get("must_not_show") for scene in scenes if str(scene.get("id")) == sid), None)),
                            "evaluation": "LLM_PROMPT_ONLY_NOT_VISUALLY_VERIFIED",
                        },
                    }
                if hybrid_active:
                    llm_provenance["retrieval_fusion"] = {
                        **dict(llm_provenance.get("retrieval_fusion") or {}),
                        "llm_rank": 1,
                        "method": "reciprocal_rank_fusion",
                        "constant": 60,
                        "used_for": "ranking_only",
                    }
                    if existing is not None:
                        llm_provenance["source"] = "hybrid"
                        llm_provenance["embedding"] = dict(existing.provenance.get("embedding") or {})
                        llm_provenance["evidence"] = list(existing.provenance.get("evidence") or [])
                        if "llm_scene_asset_selection" not in llm_provenance["evidence"]:
                            llm_provenance["evidence"].append("llm_scene_asset_selection")
                llm_candidate = Candidate(
                    asset_id=aid,
                    start=existing.start if existing is not None else 0.0,
                    end=existing.end if existing is not None else (
                        float(duration) if duration and duration > 0 else None
                    ),
                    score_components=components,
                    score_component_status=component_status,
                    provenance=llm_provenance,
                    ranking_score=(
                        (existing.ranking_score if existing is not None else 0.0) + llm_rank_score
                        if hybrid_active else None
                    ),
                )
                current = [item for item in current if item.asset_id != aid]
                current.append(llm_candidate)
                current.sort(key=lambda item: (-item.score, item.asset_id))
                candidates_by_scene[sid] = current
        except Exception as exc:
            logger.warning(f"LLM 匹配失败，保留确定性多候选召回: {exc}")

    # First pass: globally maximize positive-evidence unique assignments.
    assignments = _global_unique_assignment(scenes, candidates_by_scene)
    # Keep the original one-to-one allocation separate from the second-pass
    # reuse fallback below. Only this snapshot owns global reservations;
    # reuse assignments must not reserve their asset against their own
    # fallback path when the source-usage policy is applied afterward.
    globally_reserved_assignments = dict(assignments)
    for sid, aid in assignments.items():
        selected = next(item for item in candidates_by_scene[sid] if item.asset_id == aid)
        provenance[sid] = str(selected.provenance.get("source") or "deterministic")

    # Second pass: reuse only when the scene has candidates but no unique asset
    # could be allocated. NEVER_REUSE leaves that scene explicitly unmatched.
    last_asset = ""
    for scene in scenes:
        sid = str(scene["id"])
        if sid in assignments:
            last_asset = assignments[sid]
            continue
        candidates = candidates_by_scene.get(sid, [])
        raw_policy = (policy_by_scene or {}).get(sid) or {}
        if not candidates or str(raw_policy.get("reuse_policy") or "reuse_when_needed") == NEVER_REUSE:
            continue
        selected = next((item for item in candidates if item.asset_id != last_asset), candidates[0])
        assignments[sid] = selected.asset_id
        provenance[sid] = str(selected.provenance.get("source") or "deterministic")
        last_asset = selected.asset_id

    # Apply source/provider diversity only within the scene's retrieved candidate
    # set. The old all-assets fallback could replace a semantic candidate with
    # an unrelated asset that had no retrieval evidence.
    matched_scenes = [scene for scene in scenes if str(scene["id"]) in assignments]
    if assignments and assets:
        before = dict(assignments)
        restricted_ids = {
            str(scene["id"]): [item.asset_id for item in candidates_by_scene.get(str(scene["id"]), [])]
            for scene in matched_scenes
        }
        assignments, decisions = enforce_assignments(
            matched_scenes, assets, assignments, list(assets),
            policy_by_scene=policy_by_scene,
            candidate_ids_by_scene=restricted_ids,
            reserved_asset_ids_by_scene={
                sid: [
                    aid for other_sid, aid in globally_reserved_assignments.items()
                    if other_sid != sid
                ]
                for sid in before
            },
        )
        for sid, aid in assignments.items():
            if before.get(sid) != aid:
                provenance[sid] = "policy"
        if policy_decisions_out is not None:
            policy_decisions_out.clear()
            policy_decisions_out.extend(decisions)
        deferred = [item for item in decisions if item.get("reason", "").startswith("存在其他")]
        if deferred:
            logger.info(f"asset usage policy: 调整 {len(deferred)} 个场景的来源/复用选择")

    # Structured candidate and match results are separate from the legacy
    # assignment mapping so existing callers can migrate without guessing.
    if candidate_results_out is not None:
        candidate_results_out.clear()
        for scene in scenes:
            sid = str(scene["id"])
            row = {
                "scene_id": sid,
                "candidates": [item.to_dict() for item in candidates_by_scene.get(sid, [])],
            }
            if rejections_by_scene.get(sid):
                row["rejected_candidates"] = list(rejections_by_scene[sid])
            candidate_results_out.append(row)

    if match_results_out is not None:
        match_results_out.clear()
        for scene in scenes:
            sid = str(scene["id"])
            aid = assignments.get(sid)
            match_results_out.append({
                "scene_id": sid,
                "status": "MATCHED" if aid else "UNMATCHED",
                "asset_id": aid or "",
                "reason": (
                    "EVIDENCE_BACKED_CANDIDATE_ASSIGNED"
                    if aid else (
                        (
                            "NO_CANDIDATE_SURVIVED_EXPLICIT_METADATA_CONSTRAINT"
                            if rejections_by_scene.get(sid)
                            else "NO_POSITIVE_RETRIEVAL_CANDIDATE"
                        )
                        if not candidates_by_scene.get(sid)
                        else "REUSE_POLICY_NEVER_REUSE_OR_ALLOCATION_REJECTED"
                    )
                ),
                "candidate_count": len(candidates_by_scene.get(sid, [])),
                "candidate_asset_ids": [
                    item.asset_id for item in candidates_by_scene.get(sid, [])
                ],
                "provenance": provenance.get(sid, ""),
            })

    # Optional semantic QA remains a non-blocking enhancement; it never creates
    # candidates or changes assignments.
    # §六/§三十四 可选语义增强：Marengo/Pegasus verify_scene_candidates 接入主匹配流。
    # 这是「可选增强失败 ≠ 核心生产失败」的正确落地——provider 不 READY 时整体跳过
    # （不降级也不报错）；READY 时对已匹配场景做语义校验，verdict 经独立返回通道
    # （semantic_verdicts_out）透出，CONFLICT 标记但不擅自改 assignments
    # （最终采用仍由用户/Director 决定，见 visual_qa.py docstring）。
    semantic_verdicts: Dict[str, str] = {}
    try:
        from video_director import provider_matrix as _pm
        semantic_provider_ready = any(
            _pm.state(role, operation).status == _pm.READY
            for role, operation in (
                ("semantic_rerank", "visual.semantic_retrieve"),
                ("visual_qa", "visual.qa"),
                ("vision", "vision.frame_analyze"),
            )
        )
    except Exception:
        semantic_provider_ready = False
    if semantic_provider_ready and assignments:
        try:
            from video_director.visual_qa import verify_scene_candidates
            for s in scenes:
                sid = s["id"]
                aid = assignments.get(sid)
                if not aid or aid not in assets:
                    continue
                a = assets[aid]
                candidates = [{"asset_id": aid, "file": getattr(a, "file", "")}]
                res = verify_scene_candidates(
                    sid, str(s.get("text", "")), candidates, max_qa=1,
                )
                verdicts = res.get("verdicts") or []
                if verdicts:
                    v = str(verdicts[0].get("verdict") or "UNKNOWN")
                    semantic_verdicts[sid] = v
                    if v == "CONFLICT":
                        logger.info(f"asset match: 场景 {sid} 语义校验 CONFLICT（保留匹配，待人工决策）")
        except Exception as exc:
            # 可选增强失败：记 warning，不影响核心匹配结果
            logger.warning(f"asset match: 语义校验增强跳过（不阻塞核心链）: {exc}")
    if provenance_out is not None:
        # 本调用的结果为准：先清空再写入，避免上一轮（如本地预匹配）的陈旧来源残留。
        provenance_out.clear()
        provenance_out.update(provenance)
    if semantic_verdicts_out is not None:
        semantic_verdicts_out.clear()
        semantic_verdicts_out.update(semantic_verdicts)
    return assignments
