"""匹配来源诚实化：顺序兜底必须标记为 sequential，不能被写成语义匹配。

背景（2026-10-16 实测 web-dfc44070）：assignments 实际是纯序号分配
（S01→素材[0]…S05→素材[4]），但 selection_reasons 统一写死「场景语义匹配」
→ 用户误以为语义已生效。这里锁死机制级来源。
"""
from pathlib import Path

from video_director import matcher
from video_director.models import AssetRef


def _scenes():
    return [{"id": "S01", "text": "咖啡特写"}, {"id": "S02", "text": "数据图表"}]


def _assets(descriptions):
    out = {}
    for i, d in enumerate(descriptions):
        out[f"a{i}"] = AssetRef(
            id=f"a{i}", type="video", file=f"/a{i}.mp4",
            description=d, keywords=[])
    return out


def test_provenance_records_llm():
    prov = {}

    def llm(_prompt):
        return ('{"assignments": [{"scene_id": "S01", "asset_id": "a0"},'
                ' {"scene_id": "S02", "asset_id": "a1"}]}')

    matcher.match_assets(_scenes(), _assets(["咖啡特写", "数据图表"]), llm,
                         provenance_out=prov)
    assert prov["S01"] == "llm"
    assert prov["S02"] == "llm"


def test_no_semantic_evidence_returns_unmatched_without_sequential_fallback():
    prov = {}
    results = []
    assignments = matcher.match_assets(
        _scenes(), _assets(["", ""]), None,
        provenance_out=prov, match_results_out=results,
    )
    assert assignments == {}
    assert prov == {}
    assert [row["status"] for row in results] == ["UNMATCHED", "UNMATCHED"]
    assert all(row["reason"] == "NO_POSITIVE_RETRIEVAL_CANDIDATE" for row in results)


def test_director_agent_no_longer_claims_every_match_is_semantic():
    src = (Path(__file__).resolve().parents[1] / "video_director"
           / "director_agent.py").read_text(encoding="utf-8")
    assert "场景语义匹配：结合场景文案、素材语义与素材可用性选择" not in src
    assert "match_provenance" in src
    assert "顺序兜底" in src


def test_llm_prompt_preserves_scalar_constraint_phrases():
    prompts = []

    def llm(prompt):
        prompts.append(prompt)
        return '{"assignments": [{"scene_id": "S01", "asset_id": "a0"}]}'

    assignments = matcher.llm_match(
        [{
            "id": "S01",
            "text": "人物停顿",
            "must_show": "人物停顿",
            "must_not_show": "酒瓶",
        }],
        _assets(["人物停顿"]),
        llm,
    )

    assert assignments == {"S01": "a0"}
    assert "必须呈现: 人物停顿" in prompts[0]
    assert "禁止呈现: 酒瓶" in prompts[0]
    assert "人、物、停、顿" not in prompts[0]
    assert "酒、瓶" not in prompts[0]



def test_llm_candidate_provenance_preserves_scalar_constraint_phrases():
    candidate_results = []

    def llm(_prompt):
        return '{"assignments": [{"scene_id": "S01", "asset_id": "a0"}]}'

    matcher.match_assets(
        [{
            "id": "S01",
            "text": "人物停顿",
            "must_show": "人物停顿",
            "must_not_show": "酒瓶",
        }],
        _assets(["人物停顿"]),
        llm,
        candidate_results_out=candidate_results,
    )

    llm_candidate = next(
        item for item in candidate_results[0]["candidates"]
        if item["provenance"]["source"] == "llm"
    )
    assert llm_candidate["provenance"]["constraints"]["must_show"] == ["人物停顿"]
    assert llm_candidate["provenance"]["constraints"]["must_not_show"] == ["酒瓶"]
