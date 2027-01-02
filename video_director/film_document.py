"""OpenFilm-inspired film.html document protocol and ID-addressed editor operations."""
from __future__ import annotations

import copy
import hashlib
import html
from html.parser import HTMLParser
import json
import math
import os
from pathlib import Path
import re
import time
import uuid
from typing import Any
from urllib.parse import quote, unquote, urlencode

from video_director import config
from video_director.project_lock import project_lock, validate_project_id

FILM_NAME = "film.html"
HISTORY_NAME = ".film-history.json"
MIGRATION_NAME = "film-migration.json"
CLIP_TAGS = {"iframe", "video", "img", "audio", "unmatched", "gap"}
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
SETTABLE_FIELDS = {"at", "src", "speed", "volume", "volume_envelope", "fade", "style", "class", "overrides", "muted", "title", "alt", "lang", "dir", "size", "data-film-keyframes", "data-film-grade"}
AI_SETTABLE_FIELDS = {"at", "speed", "volume", "volume_envelope", "fade", "style", "class", "muted", "title", "data-film-keyframes"}
TRACK_FLAGS = {"locked", "hidden", "muted", "sync-lock"}
MAX_OPERATIONS = 200


class FilmError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        self.code, self.status = code, status
        super().__init__(message)


def _number(value: Any, label: str, minimum: float | None = None, maximum: float | None = None) -> float:
    if isinstance(value, bool):
        raise FilmError("INVALID_NUMBER", f"{label} 必须是有限数字")
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise FilmError("INVALID_NUMBER", f"{label} 必须是有限数字") from None
    if not math.isfinite(result):
        raise FilmError("INVALID_NUMBER", f"{label} 必须是有限数字")
    if minimum is not None and result < minimum:
        raise FilmError("INVALID_NUMBER", f"{label} 不能小于 {minimum}")
    if maximum is not None and result > maximum:
        raise FilmError("INVALID_NUMBER", f"{label} 不能大于 {maximum}")
    return result


def _fmt(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".") or "0"


def _safe_id(value: str, prefix: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", str(value)).strip("-_")[:72] or prefix


def _source_range(src: str) -> tuple[float, float | None]:
    match = re.search(r"#t=([0-9]+(?:\.[0-9]+)?)(?:,([0-9]+(?:\.[0-9]+)?))?$", src)
    if not match:
        return 0.0, None
    start = float(match.group(1))
    end = float(match.group(2)) if match.group(2) is not None else None
    if end is not None and end <= start:
        raise FilmError("INVALID_SOURCE_RANGE", f"素材源区间无效：{src}")
    return start, end


def _with_source_range(src: str, start: float, end: float) -> str:
    return re.sub(r"#t=[^#]*$", "", src) + f"#t={_fmt(start)},{_fmt(end)}"


def _validate_src_syntax(src: Any) -> str:
    """Only accept local relative asset paths; encoded absolute paths are rejected too."""
    if not isinstance(src, str) or not src.strip() or len(src) > 4096:
        raise FilmError("INVALID_SRC", "src 必须是非空相对路径字符串")
    value = src.strip()
    path = unquote(value.split("#", 1)[0]).strip()
    if (not path or path.startswith(("/", "\\")) or "\\" in path
            or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", path)
            or path.startswith("//")):
        raise FilmError("INVALID_SRC", "影片素材 src 只能使用系统存储范围内的相对路径")
    _source_range(value)
    return value


def clip_duration(clip: dict) -> float | None:
    if clip.get("tag") == "gap":
        raw = (clip.get("attrs") or {}).get("data-gap-duration")
        return None if raw is None else _number(raw, "data-gap-duration", 0.001)
    if clip.get("tag") == "unmatched":
        # Keep a parsed zero-duration record measurable for read-only QC and
        # lossless fixture serialization; the QC builder classifies it invalid.
        raw = (clip.get("attrs") or {}).get("data-unmatched-duration")
        return None if raw is None else _number(raw, "data-unmatched-duration", 0.0)
    attrs = clip.get("attrs") or {}
    src_in, src_out = _source_range(str(attrs.get("src") or ""))
    if src_out is None:
        return None
    speed = _number(attrs.get("speed", 1), "speed", 0.25, 4) if clip.get("tag") in {"video", "audio"} else 1.0
    return (src_out - src_in) / speed


def clip_end(clip: dict) -> float | None:
    duration = clip_duration(clip)
    return None if duration is None else _number(clip["attrs"].get("at", 0), "at", 0) + duration


def create_unmatched_slot(
    requirement: str,
    duration: float,
    *,
    at: float = 0.0,
    reason: str = "NO_CANDIDATE",
    clip_id: str | None = None,
) -> dict:
    """Build a first-class unmatched timeline slot (a shot requirement without a usable asset).

    The slot carries an explicit duration and the unmet requirement; it must never
    fabricate a ``src`` or ``data-asset-id``. The representation is lossless across
    save/reopen and is distinct from an intentional gap.
    """
    if not isinstance(requirement, str) or not requirement.strip():
        raise FilmError("INVALID_UNMATCHED", "unmatched slot 需要非空的镜头需求", 400)
    if len(requirement) > 2000:
        raise FilmError("INVALID_UNMATCHED", "unmatched slot 镜头需求过长", 400)
    duration_f = _number(duration, "data-unmatched-duration", 0.0)
    if duration_f <= 0:
        raise FilmError("INVALID_UNMATCHED", "unmatched slot 时长必须大于 0", 400)
    at_f = _number(at, "at", 0.0)
    stable_id = f"unmatched-{uuid.uuid4().hex}" if clip_id is None else clip_id
    if not isinstance(stable_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", stable_id):
        raise FilmError("INVALID_UNMATCHED", "unmatched slot ID 必须是 1–80 位字母、数字、下划线或连字符", 400)
    return {
        "tag": "unmatched",
        "id": stable_id,
        "attrs": {
            "at": _fmt(at_f),
            "data-unmatched-duration": _fmt(duration_f),
            "data-unmatched-requirement": requirement.strip(),
            "data-unmatched-reason": str(reason or "UNSPECIFIED"),
        },
    }


def create_intentional_gap(
    duration: float,
    *,
    at: float = 0.0,
    clip_id: str | None = None,
) -> dict:
    """Build a source-less opaque-black interval distinct from an unresolved shot."""
    duration_f = _number(duration, "data-gap-duration", 0.001)
    at_f = _number(at, "at", 0.0)
    stable_id = f"gap-{uuid.uuid4().hex}" if clip_id is None else clip_id
    if not isinstance(stable_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", stable_id):
        raise FilmError("INVALID_GAP", "gap ID 必须是 1–80 位字母、数字、下划线或连字符", 400)
    return {
        "tag": "gap",
        "id": stable_id,
        "attrs": {"at": _fmt(at_f), "data-gap-duration": _fmt(duration_f)},
    }


def intentional_gaps(doc: dict) -> list[dict]:
    """Return intentional black intervals in document track/clip order."""
    return [
        clip for track in doc.get("tracks") or []
        for clip in track.get("clips") or []
        if clip.get("tag") == "gap"
    ]


def unmatched_slots(doc: dict) -> list[dict]:
    """Return every unmatched slot in the document, in track/clip order."""
    return [
        clip
        for track in doc.get("tracks") or []
        for clip in track.get("clips") or []
        if clip.get("tag") == "unmatched"
    ]


def export_blocked_by_unmatched(doc: dict) -> list[dict]:
    """Return the unmatched slots that block a default export.

    An empty list means the export is not blocked by unmatched slots. The product
    contract is to block a formal export by default until every unmatched slot is
    resolved or the user explicitly authorises a placeholder export.
    """
    return unmatched_slots(doc)


def unmatched_slot_issues(clip: dict) -> list[str]:
    """Validate a single unmatched slot's persisted data contract."""
    if clip.get("tag") != "unmatched":
        return []
    attrs = clip.get("attrs")
    if not isinstance(attrs, dict):
        return ["unmatched slot attrs 必须是对象"]
    issues: list[str] = []
    clip_id = clip.get("id")
    if not isinstance(clip_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", clip_id):
        issues.append("unmatched slot 缺少有效的稳定 ID")
    if "src" in attrs:
        issues.append("unmatched slot 不能包含 src（未匹配占位不引用真实素材）")
    if "data-asset-id" in attrs:
        issues.append("unmatched slot 不能包含 data-asset-id（不得虚构素材引用）")
    raw_at = attrs.get("at", 0)
    try:
        _number(raw_at, "at", 0.0)
    except FilmError:
        issues.append("unmatched slot at 必须是非负有限数字")
    raw_duration = attrs.get("data-unmatched-duration")
    try:
        duration = _number(raw_duration, "data-unmatched-duration", 0.0)
        if duration <= 0:
            raise FilmError("INVALID_UNMATCHED", "data-unmatched-duration 必须大于 0", 422)
    except FilmError:
        issues.append("unmatched slot data-unmatched-duration 必须是大于 0 的有限数字")
    requirement = attrs.get("data-unmatched-requirement")
    if not isinstance(requirement, str) or not requirement.strip():
        issues.append("unmatched slot 缺少 data-unmatched-requirement")
    elif len(requirement.strip()) > 2000:
        issues.append("unmatched slot data-unmatched-requirement 超过 2000 字符")
    return issues


def _film_document_duration(doc: dict) -> float:
    return max(
        (clip_end(clip) or 0.0 for track in doc.get("tracks", []) for clip in track.get("clips", [])),
        default=0.0,
    )


def _clip_overlap_is_valid(previous: dict, current: dict, overlap: float) -> bool:
    """Return whether two same-track clips declare a supported linear crossfade for their exact overlap."""
    if not math.isfinite(overlap) or overlap <= 0.001:
        return True
    try:
        previous_fade_out = _parse_fade((previous.get("attrs") or {}).get("fade"))[1]
        current_fade_in = _parse_fade((current.get("attrs") or {}).get("fade"))[0]
    except FilmError:
        return False
    previous_tag, current_tag = previous.get("tag"), current.get("tag")
    if previous_tag == current_tag == "audio":
        return (
            abs(previous_fade_out - overlap) <= 0.001
            and abs(current_fade_in - overlap) <= 0.001
        )
    visual_tags = {"video", "img", "iframe"}
    if previous_tag in visual_tags and current_tag in visual_tags:
        return (
            abs(previous_fade_out) <= 0.001
            and abs(current_fade_in - overlap) <= 0.001
        )
    return False


def _parse_fade(value: Any) -> tuple[float, float]:
    """Parse the optional clip-relative visual/audio fade durations (in,out) in seconds."""
    if value is None or value == "":
        return 0.0, 0.0
    if isinstance(value, (list, tuple)) and len(value) == 2:
        parts = value
    elif isinstance(value, str):
        parts = value.split(",")
    else:
        raise FilmError("INVALID_FADE", "fade 必须是淡入秒数,淡出秒数", 422)
    if len(parts) != 2:
        raise FilmError("INVALID_FADE", "fade 必须是淡入秒数,淡出秒数", 422)
    fade_in = _number(parts[0], "淡入时长", 0, 60)
    fade_out = _number(parts[1], "淡出时长", 0, 60)
    return fade_in, fade_out


def _store_fade(attrs: dict, value: str | None) -> None:
    if value is None:
        attrs.pop("fade", None)
    else:
        attrs["fade"] = value


def _compile_scene_transition(
    scene: dict,
    source_scenes: list,
    clips: list,
    tracks: list,
    transition: str,
    duration: float,
) -> bool:
    """把场景 transition_out (crossfade/fade) 编译为 Film 视觉重叠转场。

    做法同 test_visual_crossfade_overlap 的既有合法形态：下一场景首个视觉
    片段提前 duration 秒开始（at -= duration）并设置 fade="duration,0"。
    前一片段不动（视觉重叠要求前段 fade_out=0）。

    音画同步：跟随场景的 original 原声（tracks 里 data-role=original 且 at
    与场景 start 对齐）同步提前 duration 秒并淡入——否则重叠区间画面已切
    到下一场景而原声还是上一场景的。返回是否成功编译。
    """
    if transition not in {"crossfade", "fade", "dissolve"}:
        return False
    scene_id = str(scene.get("id") or "")
    # 找下一个场景（按 start 排序，transition_out 属于"本场景结束后"）
    ordered = sorted(source_scenes, key=lambda s: _number(s.get("start", 0), "scene start", 0))
    next_scene = None
    for idx, s in enumerate(ordered):
        if str(s.get("id") or "") == scene_id and idx + 1 < len(ordered):
            next_scene = ordered[idx + 1]
            break
    if next_scene is None:
        return False
    next_scene_id = str(next_scene.get("id") or "")
    next_scene_start = _number(next_scene.get("start", 0), "scene start", 0)
    # 在主画面片段列表（clips + 各 track）中找该场景的首个视觉片段
    all_visual = [
        clip for clip in clips
        if clip.get("tag") in {"video", "img", "iframe"}
        and str(clip["attrs"].get("data-source-scene-id") or "") == next_scene_id
    ]
    for track in tracks:
        all_visual.extend(
            clip for clip in track.get("clips", [])
            if clip.get("tag") in {"video", "img", "iframe"}
            and str(clip["attrs"].get("data-source-scene-id") or "") == next_scene_id
        )
    if not all_visual:
        return False
    target = min(all_visual, key=lambda c: _number(c["attrs"].get("at", 0), "clip at", 0))
    at = _number(target["attrs"].get("at", 0), "clip at", 0)
    # 提前开始并淡入；不得把片段挪到负时间
    new_at = at - duration
    if new_at < -0.001:
        return False
    target["attrs"]["at"] = _fmt(new_at)
    fade_in, fade_out = _parse_fade(target["attrs"].get("fade"))
    # 后段 fade_in 设为重叠时长（视觉重叠合法性要求）；已有淡出保留
    target["attrs"]["fade"] = f"{_fmt(duration)},{_fmt(fade_out)}"
    # 音画同步：跟随下一场景的原声已在 tracks 里（data-role=original，at 与
    # 场景对齐）。把它们同步提前 duration 秒并设置淡入——否则重叠区间画面
    # 已切到下一场景而原声还是上一场景的。音频重叠合法性要求本段淡入 ≤
    # 重叠时长即可（前段原声保持不变，重叠期双方叠加自然交叉淡化）。
    shifted_audio = 0
    for track in tracks:
        for clip in track.get("clips", []):
            if clip.get("tag") != "audio":
                continue
            attrs = clip["attrs"]
            if str(attrs.get("data-role") or "").lower() != "original":
                continue
            audio_at = _number(attrs.get("at", 0), "audio at", 0)
            # 跟随下一场景的原声：at 与场景原 start 对齐（容差 0.05s）
            if abs(audio_at - next_scene_start) > 0.05:
                continue
            attrs["at"] = _fmt(audio_at - duration)
            a_fade_in, a_fade_out = _parse_fade(attrs.get("fade"))
            attrs["fade"] = f"{_fmt(duration)},{_fmt(a_fade_out)}"
            shifted_audio += 1
    return True


def _split_fade(value: Any, duration: float, offset: float) -> tuple[str | None, str | None]:
    """Partition one linear fade pair across a cut without changing the retained outer fades."""
    fade_in, fade_out = _parse_fade(value)
    if fade_in <= 0 and fade_out <= 0:
        return None, None
    if not math.isfinite(duration) or not math.isfinite(offset) or offset <= 0 or offset >= duration:
        raise FilmError("FADE_EDIT_BOUNDARY", "淡化切点必须位于片段内部", 422)
    # A single in/out pair cannot represent a partial fade inherited at a new
    # segment start. Only cut in the fully visible middle interval.
    if offset < fade_in - 0.001 or offset > duration - fade_out + 0.001:
        raise FilmError(
            "FADE_EDIT_BOUNDARY",
            "切点落在淡入或淡出区间；为避免预览和导出效果变化，请先移除淡化或调整切点",
            422,
        )
    left_value = f"{_fmt(fade_in)},0" if fade_in > 0 else None
    right_value = f"0,{_fmt(fade_out)}" if fade_out > 0 else None
    return left_value, right_value


def _trim_fade(value: Any, duration: float, offset: float, edge: str) -> str | None:
    """Keep the original fade only when a trim can represent it exactly."""
    fade_in, fade_out = _parse_fade(value)
    if fade_in <= 0 and fade_out <= 0:
        return None
    # A trim extension moves the outer edge while preserving the original fade.
    if ((edge == "start" and offset < -0.001)
            or (edge == "end" and offset > duration + 0.001)):
        return f"{_fmt(fade_in)},{_fmt(fade_out)}"
    if not math.isfinite(duration) or not math.isfinite(offset) or offset <= 0 or offset >= duration:
        raise FilmError("FADE_EDIT_BOUNDARY", "淡化修剪点必须位于片段内部", 422)
    if edge == "start":
        if offset < fade_in - 0.001 or offset > duration - fade_out + 0.001:
            raise FilmError(
                "FADE_EDIT_BOUNDARY",
                "起点修剪切入了淡入或淡出区间；请先移除淡化或调整切点",
                422,
            )
        return f"0,{_fmt(fade_out)}" if fade_out > 0 else None
    if edge == "end":
        if offset < fade_in - 0.001:
            raise FilmError(
                "FADE_EDIT_BOUNDARY",
                "终点修剪截断了淡入区间；请先移除淡化或调整切点",
                422,
            )
        if offset < duration - 0.001 and offset > duration - fade_out + 0.001:
            raise FilmError(
                "FADE_EDIT_BOUNDARY",
                "终点修剪切入了淡出区间；请先移除淡化或调整切点",
                422,
            )
        return f"{_fmt(fade_in)},0" if fade_in > 0 else None
    raise FilmError("INVALID_TRIM_EDGE", "trim edge 只能是 start 或 end", 422)


def _normalize_fade(value: Any, clip: dict) -> str | None:
    fade_in, fade_out = _parse_fade(value)
    duration = clip_duration(clip)
    if duration is not None and fade_in + fade_out > duration + 0.001:
        raise FilmError(
            "INVALID_FADE",
            f"淡入和淡出合计 {fade_in + fade_out:.3f}s，超过片段时长 {duration:.3f}s",
            422,
        )
    if fade_in <= 0 and fade_out <= 0:
        return None
    return _fmt(fade_in) + "," + _fmt(fade_out)


def _volume_ease_value(ratio: float, easing: Any = "linear") -> float:
    """Evaluate a volume easing identically in Studio, trim/split math, and FFmpeg."""
    x = min(1.0, max(0.0, float(ratio)))

    def preset_value(value: float, preset: str) -> float:
        value = min(1.0, max(0.0, value))
        if preset == "ease_in":
            return value * value
        if preset == "ease_out":
            return 1.0 - (1.0 - value) * (1.0 - value)
        if preset == "ease_in_out":
            if value < 0.5:
                return 2.0 * value * value
            tail = -2.0 * value + 2.0
            return 1.0 - tail * tail / 2.0
        return value

    if isinstance(easing, str):
        if easing not in {"linear", "ease_in", "ease_out", "ease_in_out"}:
            raise FilmError("INVALID_VOLUME_ENVELOPE", f"未知音量缓动：{easing}", 422)
        return preset_value(x, easing)
    if not isinstance(easing, dict) or easing.get("type") != "window":
        raise FilmError("INVALID_VOLUME_ENVELOPE", "音量包络 easing 格式无效", 422)
    preset = easing.get("preset")
    start = float(easing.get("start", 0.0))
    end = float(easing.get("end", 1.0))
    if preset not in {"linear", "ease_in", "ease_out", "ease_in_out"} or not (
        math.isfinite(start) and math.isfinite(end) and 0.0 <= start < end <= 1.0
    ):
        raise FilmError("INVALID_VOLUME_ENVELOPE", "音量包络 window easing 越界或使用了未知曲线", 422)
    start_value = preset_value(start, preset)
    end_value = preset_value(end, preset)
    span = end_value - start_value
    if span <= 1e-12:
        raise FilmError("INVALID_VOLUME_ENVELOPE", "音量包络 window easing 的曲线区间无效", 422)
    return (preset_value(start + x * (end - start), preset) - start_value) / span


def _parse_volume_envelope(value: Any) -> list[dict[str, Any]]:
    """Each point's easing defines the curve from the preceding point into this point."""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise FilmError("INVALID_VOLUME_ENVELOPE", f"音量包络不是有效 JSON：{exc.msg}", 422) from None
    if not isinstance(value, list) or not 2 <= len(value) <= 128:
        raise FilmError("INVALID_VOLUME_ENVELOPE", "音量包络必须是 2–128 个时间点的数组", 422)
    points: list[dict[str, Any]] = []
    previous_time = -1.0
    for index, point in enumerate(value):
        if not isinstance(point, dict) or set(point) not in ({"t", "v"}, {"t", "v", "easing"}):
            raise FilmError("INVALID_VOLUME_ENVELOPE", f"音量包络第 {index + 1} 点必须只包含 t、v，可选 easing", 422)
        timestamp = _number(point.get("t"), f"音量包络时间点 {index + 1}", 0, 600)
        gain = _number(point.get("v"), f"音量包络值 {index + 1}", 0, 1)
        if timestamp <= previous_time:
            raise FilmError("INVALID_VOLUME_ENVELOPE", "音量包络时间点必须严格递增且不能重复", 422)
        easing = point.get("easing", "linear")
        if isinstance(easing, str):
            if easing not in {"linear", "ease_in", "ease_out", "ease_in_out"}:
                raise FilmError("INVALID_VOLUME_ENVELOPE", f"音量包络第 {index + 1} 点 easing 未知：{easing}", 422)
        elif isinstance(easing, dict):
            if set(easing) != {"type", "preset", "start", "end"} or easing.get("type") != "window":
                raise FilmError("INVALID_VOLUME_ENVELOPE", f"音量包络第 {index + 1} 点 window easing 字段无效", 422)
            preset = easing.get("preset")
            start = _number(easing.get("start"), f"音量包络第 {index + 1} 点 window.start", 0, 1)
            end = _number(easing.get("end"), f"音量包络第 {index + 1} 点 window.end", 0, 1)
            if preset not in {"linear", "ease_in", "ease_out", "ease_in_out"} or start >= end:
                raise FilmError("INVALID_VOLUME_ENVELOPE", f"音量包络第 {index + 1} 点 window easing 无效", 422)
            easing = {"type": "window", "preset": preset,
                      "start": float(_fmt(start)), "end": float(_fmt(end))}
        else:
            raise FilmError("INVALID_VOLUME_ENVELOPE", f"音量包络第 {index + 1} 点 easing 类型无效", 422)
        parsed = {"t": timestamp, "v": gain}
        if easing != "linear":
            parsed["easing"] = easing
        points.append(parsed)
        previous_time = timestamp
    return points


def _normalize_volume_envelope(value: Any) -> str:
    points = _parse_volume_envelope(value)
    if not points:
        raise FilmError("INVALID_VOLUME_ENVELOPE", "音量包络不能为空；清除时请将字段设为 null", 422)
    canonical = []
    for point in points:
        item = {"t": float(_fmt(point["t"])), "v": float(_fmt(point["v"]))}
        easing = point.get("easing", "linear")
        if easing != "linear":
            if isinstance(easing, dict):
                item["easing"] = {
                    "type": "window", "preset": easing["preset"],
                    "start": float(_fmt(easing["start"])), "end": float(_fmt(easing["end"])),
                }
            else:
                item["easing"] = easing
        canonical.append(item)
    return json.dumps(canonical, ensure_ascii=False, separators=(",", ":"))


def _volume_envelope_value(points: list[dict[str, Any]], timestamp: float) -> float:
    if not points:
        return 1.0
    if timestamp <= points[0]["t"]:
        return points[0]["v"]
    for left, right in zip(points, points[1:]):
        if timestamp <= right["t"]:
            amount = (timestamp - left["t"]) / (right["t"] - left["t"])
            amount = _volume_ease_value(amount, right.get("easing", "linear"))
            return left["v"] + (right["v"] - left["v"]) * min(1.0, max(0.0, amount))
    return points[-1]["v"]


def _slice_volume_envelope(attrs: dict, old_start: float, old_end: float) -> None:
    """Trim/split without turning a nonlinear gain curve into linear segments."""
    if "volume_envelope" not in attrs:
        return
    if not math.isfinite(old_start) or not math.isfinite(old_end) or old_start < 0 or old_end <= old_start:
        raise FilmError("INVALID_VOLUME_ENVELOPE", "不能将音量包络切片到无效的片段区间", 422)
    points = _parse_volume_envelope(attrs["volume_envelope"])
    if not points:
        attrs.pop("volume_envelope", None)
        return

    def segment_easing(a: float, b: float) -> Any:
        if b <= points[0]["t"] + 1e-9 or a >= points[-1]["t"] - 1e-9:
            return "linear"
        for left, right in zip(points, points[1:]):
            if a >= left["t"] - 1e-9 and b <= right["t"] + 1e-9:
                span = right["t"] - left["t"]
                if span <= 1e-12:
                    return "linear"
                original = right.get("easing", "linear")
                if original == "linear":
                    return "linear"
                if isinstance(original, dict):
                    preset, base_start, base_end = original["preset"], original["start"], original["end"]
                else:
                    preset, base_start, base_end = original, 0.0, 1.0
                sub_start = base_start + (base_end - base_start) * min(1.0, max(0.0, (a - left["t"]) / span))
                sub_end = base_start + (base_end - base_start) * min(1.0, max(0.0, (b - left["t"]) / span))
                if abs(sub_start - base_start) <= 1e-9 and abs(sub_end - base_end) <= 1e-9:
                    return original
                if preset == "linear":
                    return "linear"
                return {
                    "type": "window", "preset": preset,
                    "start": float(_fmt(sub_start)), "end": float(_fmt(sub_end)),
                }
        return "linear"

    boundaries = [old_start]
    boundaries.extend(point["t"] for point in points if old_start + 1e-9 < point["t"] < old_end - 1e-9)
    boundaries.append(old_end)
    rebased = [{"t": 0.0, "v": float(_fmt(_volume_envelope_value(points, old_start)))}]
    for start, end in zip(boundaries, boundaries[1:]):
        item = {
            "t": float(_fmt(end - old_start)),
            "v": float(_fmt(_volume_envelope_value(points, end))),
        }
        easing = segment_easing(start, end)
        if easing != "linear":
            item["easing"] = easing
        rebased.append(item)
    attrs["volume_envelope"] = _normalize_volume_envelope(rebased)


def _film_keyframe_ease(value: float, easing: Any) -> float:
    """Evaluate preset, cubic Bezier, and curve-preserving window keyframe easing."""
    x = min(1.0, max(0.0, float(value)))

    def preset_eval(progress: float, preset: str) -> float:
        t = min(1.0, max(0.0, progress))
        if preset == "ease_in":
            return t * t
        if preset == "ease_out":
            return 1.0 - (1.0 - t) * (1.0 - t)
        if preset == "ease_in_out":
            return 2.0 * t * t if t < 0.5 else 1.0 - ((-2.0 * t + 2.0) ** 2) / 2.0
        return t

    def bezier_eval(progress: float, curve: dict) -> float:
        target = min(1.0, max(0.0, float(progress)))
        x1, y1, x2, y2 = (float(curve[key]) for key in ("x1", "y1", "x2", "y2"))

        def cubic(t: float, first: float, second: float) -> float:
            inverse = 1.0 - t
            return 3.0 * inverse * inverse * t * first + 3.0 * inverse * t * t * second + t * t * t

        if target <= 0.0 or target >= 1.0:
            return target
        low, high = 0.0, 1.0
        # Fixed bisection count matches the browser runtime and avoids Newton overshoot.
        for _ in range(28):
            middle = (low + high) * 0.5
            if cubic(middle, x1, x2) < target:
                low = middle
            else:
                high = middle
        return min(1.0, max(0.0, cubic((low + high) * 0.5, y1, y2)))

    def base_eval(progress: float, spec: Any) -> float:
        if isinstance(spec, dict) and spec.get("type") == "bezier":
            return bezier_eval(progress, spec)
        return preset_eval(progress, str(spec or "linear"))

    if isinstance(easing, dict) and easing.get("type") == "bezier":
        return bezier_eval(x, easing)
    if isinstance(easing, dict) and easing.get("type") == "window":
        curve = easing.get("curve")
        spec: Any = curve if isinstance(curve, dict) else str(easing.get("preset") or "linear")
        start = min(1.0, max(0.0, float(easing.get("start", 0.0))))
        end = min(1.0, max(0.0, float(easing.get("end", 1.0))))
        left = base_eval(start, spec)
        right = base_eval(end, spec)
        if end <= start or abs(right - left) <= 1e-12:
            return x
        return min(1.0, max(0.0, (base_eval(start + (end - start) * x, spec) - left) / (right - left)))
    return preset_eval(x, str(easing or "linear"))


def _film_keyframe_value(points: list[dict], at: float) -> float:
    """Evaluate a validated channel at clip-local time."""
    if not points or at < float(points[0]["at"]):
        return 0.0
    if abs(at - float(points[0]["at"])) <= 1e-9:
        return float(points[0]["value"])
    for left, right in zip(points, points[1:]):
        left_at, right_at = float(left["at"]), float(right["at"])
        if at <= right_at + 1e-9:
            span = right_at - left_at
            if span <= 1e-12:
                return float(right["value"])
            ratio = _film_keyframe_ease((at - left_at) / span, right.get("easing", "linear"))
            return float(left["value"]) + (float(right["value"]) - float(left["value"])) * ratio
    return float(points[-1]["value"])


def _film_keyframe_window(easing: Any, start_ratio: float, end_ratio: float) -> Any:
    """Represent a subinterval of a preset or cubic Bezier curve without changing it."""
    if end_ratio <= start_ratio + 1e-12:
        return "linear"
    if start_ratio <= 1e-9 and end_ratio >= 1.0 - 1e-9:
        return copy.deepcopy(easing if easing is not None else "linear")
    if isinstance(easing, dict) and easing.get("type") == "window":
        base_start = float(easing.get("start", 0.0))
        base_end = float(easing.get("end", 1.0))
        base_spec: Any = copy.deepcopy(easing.get("curve")) if isinstance(easing.get("curve"), dict) else str(easing.get("preset") or "linear")
    elif isinstance(easing, dict) and easing.get("type") == "bezier":
        base_start, base_end, base_spec = 0.0, 1.0, copy.deepcopy(easing)
    else:
        base_start, base_end, base_spec = 0.0, 1.0, str(easing or "linear")
    if base_spec == "linear":
        return "linear"
    start = base_start + (base_end - base_start) * start_ratio
    end = base_start + (base_end - base_start) * end_ratio
    if start <= 1e-9 and end >= 1.0 - 1e-9:
        return copy.deepcopy(base_spec)
    if isinstance(base_spec, dict) and base_spec.get("type") == "bezier":
        return {"type": "window", "curve": base_spec, "start": round(start, 9), "end": round(end, 9)}
    return {"type": "window", "preset": base_spec, "start": round(start, 9), "end": round(end, 9)}


def _slice_film_keyframes(attrs: dict, old_start: float, old_end: float) -> None:
    """Clip-local keyframes are sliced and re-based with their interpolation curve preserved."""
    raw = attrs.get("data-film-keyframes")
    if raw is None:
        return
    if not math.isfinite(old_start) or not math.isfinite(old_end) or old_start < 0 or old_end <= old_start:
        raise FilmError("INVALID_FILM_KEYFRAMES", "不能将视觉关键帧切片到无效的片段区间", 422)
    try:
        channels = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError) as exc:
        raise FilmError("INVALID_FILM_KEYFRAMES", "视觉关键帧 JSON 无效，不能安全切片", 422) from exc
    if not isinstance(channels, list):
        raise FilmError("INVALID_FILM_KEYFRAMES", "视觉关键帧必须是 JSON 数组", 422)
    result: list[dict] = []
    eps = 1e-9
    for channel in channels:
        if not isinstance(channel, dict) or not isinstance(channel.get("keyframes"), list):
            raise FilmError("INVALID_FILM_KEYFRAMES", "视觉关键帧通道结构无效，不能安全切片", 422)
        points = sorted(channel["keyframes"], key=lambda point: float(point["at"]))
        if not points:
            continue
        first_at, last_at = float(points[0]["at"]), float(points[-1]["at"])
        boundaries: list[float] = []
        # Before the first keyframe Runtime uses the property's base transform. Do not
        # invent a local-time-zero keyframe there, because the base value is clip-specific.
        if old_start >= first_at - eps:
            boundaries.append(old_start)
        boundaries.extend(float(point["at"]) for point in points
                          if old_start + eps < float(point["at"]) < old_end - eps)
        exact_end = any(abs(float(point["at"]) - old_end) <= eps for point in points)
        if old_end >= first_at - eps and (old_end < last_at - eps or exact_end):
            boundaries.append(old_end)
        # Deduplicate boundary times while retaining deterministic sorted order.
        boundaries = sorted({round(value, 9) for value in boundaries})
        if not boundaries:
            continue
        out_points: list[dict] = []
        for at in boundaries:
            exact = next((point for point in points if abs(float(point["at"]) - at) <= eps), None)
            out_points.append({
                "at": round(max(0.0, at - old_start), 6),
                "value": round(_film_keyframe_value(points, at), 6),
                "easing": copy.deepcopy(exact.get("easing", "linear") if exact else "linear"),
            })
        # Each right-hand keyframe stores the easing of the segment ending there. If a
        # trim/split cuts inside an eased segment, a window preserves the exact curve.
        for index in range(1, len(out_points)):
            a, b = boundaries[index - 1], boundaries[index]
            right_original = next((point for point in points if float(point["at"]) >= b - eps), None)
            if right_original is None:
                out_points[index]["easing"] = "linear"
                continue
            left_original = next((point for point in reversed(points)
                                  if float(point["at"]) <= a + eps), None)
            if left_original is None:
                out_points[index]["easing"] = copy.deepcopy(right_original.get("easing", "linear"))
                continue
            span = float(right_original["at"]) - float(left_original["at"])
            if span <= eps:
                out_points[index]["easing"] = "linear"
            else:
                ratio_a = (a - float(left_original["at"])) / span
                ratio_b = (b - float(left_original["at"])) / span
                out_points[index]["easing"] = _film_keyframe_window(
                    right_original.get("easing", "linear"),
                    min(1.0, max(0.0, ratio_a)), min(1.0, max(0.0, ratio_b)))
        result.append({"property": channel["property"], "keyframes": out_points})
    if result:
        attrs["data-film-keyframes"] = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    else:
        attrs.pop("data-film-keyframes", None)


def revision_of(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


_FILM_GLOBAL_ATTRIBUTES = {
    "id", "class", "title", "style", "lang", "dir", "hidden", "role", "tabindex",
    "aria-label", "aria-hidden", "aria-labelledby", "aria-describedby", "aria-description",
    "aria-roledescription", "aria-details",
}
_FILM_TRACK_BASE_ATTRIBUTES = _FILM_GLOBAL_ATTRIBUTES | {
    "data-label", "data-kind", "data-render-z-index", "locked", "muted", "sync-lock",
}
_FILM_CLIP_ATTRIBUTES = _FILM_GLOBAL_ATTRIBUTES | {
    "data-unmatched-duration", "data-unmatched-requirement", "data-unmatched-reason",
    "data-gap-duration",
    "src", "at", "speed", "volume", "volume_envelope", "fade", "muted", "overrides",
    "alt", "size", "width", "height", "opacity", "src_in", "src_out", "poster",
    "controls", "autoplay", "loop", "preload", "playsinline", "crossorigin",
    "target", "rel", "sandbox",
    "data-asset-id", "data-clip-id", "data-clip-locked", "data-link", "data-film-keyframes",
    "data-film-grade",
    "data-film-mask-keyframes", "data-film-mask-space", "data-film-transform", "data-kind",
    "data-label", "data-motion-instance", "data-motion-recipe-id", "data-motion-recipe-version",
    "data-project-id", "data-render-z-index", "data-role", "data-source-asset-metadata",
    "data-source-beat-ids", "data-source-beat-layer", "data-source-beat-roles",
    "data-source-continuity-in", "data-source-continuity-out", "data-source-continuity-links",
    "data-source-entrance-state", "data-source-exit-state", "data-source-id",
    "data-source-origin-recipe-id", "data-source-origin-recipe-version",
    "data-source-origin-template-id", "data-source-origin-template-version", "data-source-reference-graph",
    "data-source-scene-id", "data-source-scene-intent", "data-source-scene-semantic-role",
    "data-source-scene-visual-intent", "data-source-selected-candidate-id", "data-source-selections",
    "data-source-semantic-anchors", "data-source-style-contract", "data-source-style-id",
    "data-source-track-hidden", "data-source-track-id", "data-source-track-name", "data-source-track-order",
    "data-source-variant-id", "data-source-variant-metadata", "data-source-variant-style",
    "data-source-variant-version", "data-source-watermark-contract", "data-source-watermark-id",
}
_FILM_GAP_ATTRIBUTES = {"id", "at", "data-gap-duration", "title", "data-clip-locked"} | {
    key for key in _FILM_CLIP_ATTRIBUTES if key.startswith("data-source-")
}
_FILM_TRACK_ATTRIBUTES = _FILM_TRACK_BASE_ATTRIBUTES | {
    key for key in _FILM_CLIP_ATTRIBUTES if key.startswith("data-source-")
}
_FILM_DOCUMENT_ATTRIBUTES = {
    "id", "class", "lang", "dir", "role", "tabindex",
    "aria-label", "aria-hidden", "aria-labelledby", "aria-describedby",
}
_FILM_HEAD_ATTRIBUTES = {
    "head": {"id", "class", "lang", "dir"},
    "meta": {"charset", "name", "content", "http-equiv", "property", "media", "itemprop"},
    "link": {"id", "class", "rel", "href", "type", "media", "as", "crossorigin",
             "integrity", "referrerpolicy", "sizes", "title"},
    "style": {"id", "class", "type", "media", "nonce"},
    "title": {"id", "class", "lang", "dir"},
}
_FILM_TRACK_STYLE_PROPERTIES = {"z-index", "pointer-events"}
_FILM_CLIP_STYLE_PROPERTIES = {
    "left", "top", "width", "height", "rotate", "transform-origin",
    "object-fit", "opacity", "clip-path", "z-index", "border-radius", "pointer-events",
}


def _film_style_issues(value: str, *, is_track: bool = False) -> list[str]:
    issues = []
    allowed = _FILM_TRACK_STYLE_PROPERTIES if is_track else _FILM_CLIP_STYLE_PROPERTIES
    for declaration in value.split(";"):
        declaration = declaration.strip()
        if not declaration:
            continue
        if ":" not in declaration:
            issues.append(f"style 声明无效：{declaration!r}")
            continue
        name, raw_value = declaration.split(":", 1)
        name, raw_value = name.strip().lower(), raw_value.strip()
        if name not in allowed:
            issues.append(f"style 不允许 CSS 属性 {name!r}")
            continue
        if not raw_value:
            issues.append(f"style 属性 {name!r} 缺少值")
            continue
        if name == "pointer-events":
            if raw_value not in {"none", "auto"}:
                issues.append("style 属性 'pointer-events' 只允许 none 或 auto")
        elif name in {"left", "top", "width", "height"}:
            if not re.fullmatch(r"-?\d+(?:\.\d+)?px", raw_value, re.I):
                issues.append(f"style 属性 {name!r} 必须使用 px 数值")
            elif name in {"width", "height"} and float(raw_value[:-2]) <= 0:
                issues.append(f"style 属性 {name!r} 必须大于零")
        elif name == "rotate":
            if not re.fullmatch(r"-?\d+(?:\.\d+)?deg", raw_value, re.I):
                issues.append("style 属性 'rotate' 必须使用 deg 数值")
        elif name == "transform-origin":
            # Keep this in sync with webui/static/js/film-runtime.js:safeStyle;
            # migrated anchors emit only the 0/50/100 percent grid.
            if not re.fullmatch(r"(?:0|50|100)%\s+(?:0|50|100)%", raw_value):
                issues.append("style 属性 'transform-origin' 只接受 0/50/100% 坐标")
        elif name == "border-radius":
            if not re.fullmatch(r"\d+(?:\.\d+)?(?:px|%)(?:\s+\d+(?:\.\d+)?(?:px|%)){0,3}", raw_value, re.I):
                issues.append("style 属性 'border-radius' 只接受 1–4 个 px/% 半径值")
        elif name == "object-fit":
            if raw_value not in {"cover", "contain", "fill", "none", "scale-down"}:
                issues.append(f"style 属性 'object-fit' 的值无效：{raw_value!r}")
        elif name == "opacity":
            try:
                number = float(raw_value)
            except ValueError:
                number = math.nan
            if not math.isfinite(number) or not 0 <= number <= 1:
                issues.append("style 属性 'opacity' 必须在 0–1 范围内")
        elif name == "z-index":
            limit = 1000000 if is_track else 100000
            if not re.fullmatch(r"-?\d{1,7}", raw_value) or abs(int(raw_value)) > limit:
                issues.append(f"style 属性 'z-index' 必须是 {-limit}–{limit} 范围内的整数")
        elif name == "clip-path":
            inset = r"inset\(\s*-?(?:\d+(?:\.\d+)?|\.\d+)%(?:\s+-?(?:\d+(?:\.\d+)?|\.\d+)%){0,3}\s*\)"
            ellipse = r"ellipse\(\s*\d+(?:\.\d+)?%\s+\d+(?:\.\d+)?%\s+at\s+\d+(?:\.\d+)?%\s+\d+(?:\.\d+)?%\s*\)"
            polygon = r"polygon\(\s*\d+(?:\.\d+)?%\s+\d+(?:\.\d+)?%(?:\s*,\s*\d+(?:\.\d+)?%\s+\d+(?:\.\d+)?%){2,}\s*\)"
            if raw_value != "none" and not any(
                re.fullmatch(pattern, raw_value, re.I) for pattern in (inset, ellipse, polygon)
            ):
                issues.append("style 属性 'clip-path' 的值不符合 Runtime 的 inset()/ellipse()/polygon() 契约")
    return issues


def _film_attribute_issues(tag: str, attrs: dict[str, str]) -> list[str]:
    allowed = _FILM_TRACK_ATTRIBUTES if tag == "section" else _FILM_CLIP_ATTRIBUTES
    issues = [f"{tag} 不允许未知属性 {key!r}" for key in attrs if key not in allowed]
    style = attrs.get("style")
    if style:
        issues.extend(_film_style_issues(style, is_track=tag == "section"))
    if tag in {"img", "iframe"} and any(key in attrs for key in {"speed", "volume", "volume_envelope", "muted"}):
        issues.append(f"{tag} 不支持 speed/volume/volume_envelope/muted")
    if tag not in {"video", "audio"} and any(key in attrs for key in {"speed", "volume", "volume_envelope"}):
        issues.append(f"{tag} 不支持 speed/volume/volume_envelope")
    return issues


def _film_override_diagnostics(clip: dict) -> tuple[list[str], list[str]]:
    """Validate executable selector overrides; retain and report inert legacy records."""
    attrs = clip.get("attrs") or {}
    raw = attrs.get("overrides")
    if raw is None or raw == "":
        return [], []
    issues: list[str] = []
    warnings: list[str] = []
    try:
        entries = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError) as exc:
        return [f"overrides 不是有效 JSON：{str(exc)[:180]}"], []
    if not isinstance(entries, list):
        return ["overrides 必须是 JSON 数组"], []
    if len(entries) > 500:
        issues.append("overrides 超过 500 项限制")
        return issues, warnings

    seen_selectors: set[str] = set()
    legacy_keys = {"selector", "n", "t", "s", "r", "style", "text", "lock"}
    for index, entry in enumerate(entries):
        label = f"overrides 第 {index + 1} 项"
        if not isinstance(entry, dict):
            issues.append(f"{label} 必须是对象")
            continue
        if "selector" not in entry:
            # Older document formats used non-selector records. Preserve their exact
            # JSON value, but don't pretend the current runtime executes them.
            warnings.append(f"{label} 是不含 selector 的遗留记录；已保留原值，当前 Runtime 不执行")
            continue

        selector = entry.get("selector")
        if not isinstance(selector, str) or not selector.strip() or len(selector) > 500:
            issues.append(f"{label} 的 selector 必须是 1–500 字符的字符串")
            continue
        selector = selector.strip()
        if any(ord(char) < 32 for char in selector):
            issues.append(f"{label} 的 selector 不能包含控制字符")
            continue
        if selector in seen_selectors:
            warnings.append(f"{label} 重复使用 selector {selector!r}；Runtime 按文档顺序依次应用")
        seen_selectors.add(selector)

        unknown_entry_keys = sorted(set(entry) - legacy_keys)
        if unknown_entry_keys:
            warnings.append(
                f"{label} 含当前 Runtime 不识别的字段：{', '.join(str(k) for k in unknown_entry_keys[:12])}；"
                "原值保留但不执行"
            )

        text_supplied = "text" in entry
        if text_supplied and (not isinstance(entry["text"], str) or len(entry["text"]) > 4000):
            issues.append(f"{label} 的 text 必须是字符串且不超过 4000 字符")

        style_value = entry.get("style", {})
        if style_value is None:
            style_value = {}
        if not isinstance(style_value, dict):
            issues.append(f"{label} 的 style 必须是对象")
            continue
        executable_style = {key: value for key, value in style_value.items() if key in _OVERRIDE_STYLE_MAP}
        unsupported_style = sorted(set(style_value) - set(_OVERRIDE_STYLE_MAP))
        if unsupported_style:
            warnings.append(
                f"{label} 含当前 Runtime 不支持的 style 属性：{', '.join(str(k) for k in unsupported_style[:12])}；"
                "原值保留但不执行"
            )
        if text_supplied or executable_style:
            try:
                _normalize_element_override(
                    selector,
                    entry.get("text"),
                    text_supplied,
                    executable_style,
                )
            except FilmError as exc:
                issues.append(f"{label} 无法安全执行：{exc}")
        elif not unsupported_style:
            warnings.append(f"{label} 没有可执行的 text/style 字段；原值保留")

    return list(dict.fromkeys(issues)), list(dict.fromkeys(warnings))


def _film_runtime_metadata_issues(clip: dict) -> list[str]:
    """Reject malformed executable metadata instead of letting Runtime silently drop it."""
    attrs = clip.get("attrs") or {}
    issues: list[str] = []
    duration = clip_duration(clip)
    if duration is None or not math.isfinite(float(duration)) or duration <= 0:
        duration = None

    link_value = attrs.get("data-link")
    if link_value is not None:
        if clip.get("tag") == "gap":
            issues.append("data-link 不能用于 gap 片段")
        elif not isinstance(link_value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", link_value):
            issues.append("data-link 必须是 1–128 位字母、数字、下划线或连字符")

    transform_text = attrs.get("data-film-transform")
    if transform_text is not None:
        try:
            transform = json.loads(transform_text)
            if not isinstance(transform, dict):
                raise FilmError("INVALID_FILM_TRANSFORM", "必须是 JSON 对象", 422)
            allowed = {
                "x", "y", "scale", "scale_x", "scale_y", "rotation", "opacity", "anchor",
                "stage_width", "stage_height", "base_width", "base_height",
            }
            unknown = sorted(set(transform) - allowed)
            if unknown:
                raise FilmError(
                    "INVALID_FILM_TRANSFORM",
                    "包含未知字段：" + ", ".join(str(name) for name in unknown[:12]),
                    422,
                )
            dimension_values = {}
            for key in ("stage_width", "stage_height"):
                value = _number(transform.get(key), "data-film-transform." + key, 1, 32768)
                if not value.is_integer():
                    raise FilmError("INVALID_FILM_TRANSFORM", key + " 必须是整数", 422)
                dimension_values[key] = int(value)
            for key in ("base_width", "base_height"):
                _number(transform.get(key), "data-film-transform." + key, 1, 32768)
            _film_transform_metadata(
                transform,
                dimension_values["stage_width"],
                dimension_values["stage_height"],
                transform["base_width"],
                transform["base_height"],
            )
        except (FilmError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            issues.append("data-film-transform 无效：" + str(exc)[:320])

    keyframes_text = attrs.get("data-film-keyframes")
    if keyframes_text is not None:
        try:
            channels = json.loads(keyframes_text)
            if not isinstance(channels, list):
                raise FilmError("INVALID_FILM_KEYFRAMES", "必须是 JSON 数组", 422)
            if duration is None:
                raise FilmError("INVALID_FILM_KEYFRAMES", "片段时长未知，无法验证关键帧", 422)
            allowed_properties = _FILM_KEYFRAME_PROPERTIES
            seen_properties: set[str] = set()
            for channel in channels:
                if not isinstance(channel, dict):
                    raise FilmError("INVALID_FILM_KEYFRAMES", "通道项必须是对象", 422)
                if set(channel) - {"property", "keyframes"}:
                    raise FilmError("INVALID_FILM_KEYFRAMES", "通道包含未知字段", 422)
                prop = str(channel.get("property") or "")
                if prop not in allowed_properties:
                    raise FilmError("INVALID_FILM_KEYFRAMES", "不支持属性 " + repr(prop), 422)
                if prop in seen_properties:
                    raise FilmError("INVALID_FILM_KEYFRAMES", "同一属性不能有重复通道：" + prop, 422)
                seen_properties.add(prop)
                points = channel.get("keyframes")
                if not isinstance(points, list) or not points:
                    raise FilmError("INVALID_FILM_KEYFRAMES", prop + " 必须包含非空 keyframes 数组", 422)
                last_at = -1.0
                for point in points:
                    if not isinstance(point, dict) or set(point) - {"at", "value", "easing"}:
                        raise FilmError("INVALID_FILM_KEYFRAMES", prop + " 的关键帧结构无效", 422)
                    at = _number(point.get("at"), prop + ".at", 0, duration)
                    keyframe_value = _number(point.get("value"), prop + ".value")
                    if prop == "opacity" and not 0.0 <= keyframe_value <= 1.0:
                        raise FilmError("INVALID_FILM_KEYFRAMES", "opacity.value 必须在 0–1 范围内", 422)
                    if at <= last_at:
                        raise FilmError("INVALID_FILM_KEYFRAMES", prop + " 的关键帧时间必须严格递增且不能重复", 422)
                    raw_easing = point.get("easing") or "linear"
                    if isinstance(raw_easing, str):
                        if raw_easing not in {"linear", "ease_in", "ease_out", "ease_in_out"}:
                            raise FilmError("INVALID_FILM_KEYFRAMES", prop + " 不支持缓动 " + raw_easing, 422)
                    elif isinstance(raw_easing, dict):
                        easing_type = raw_easing.get("type")
                        if easing_type == "bezier":
                            if set(raw_easing) != {"type", "x1", "y1", "x2", "y2"}:
                                raise FilmError("INVALID_FILM_KEYFRAMES", prop + " 的贝塞尔缓动结构无效", 422)
                            controls = {key: _number(raw_easing.get(key), prop + ".easing." + key, 0, 1)
                                       for key in ("x1", "y1", "x2", "y2")}
                            if controls["x1"] > controls["x2"]:
                                raise FilmError("INVALID_FILM_KEYFRAMES", prop + " 的贝塞尔控制点必须满足 x1 <= x2", 422)
                        elif easing_type == "window":
                            if set(raw_easing) == {"type", "curve", "start", "end"}:
                                curve = raw_easing.get("curve")
                                if not isinstance(curve, dict) or curve.get("type") != "bezier" or set(curve) != {"type", "x1", "y1", "x2", "y2"}:
                                    raise FilmError("INVALID_FILM_KEYFRAMES", prop + " 的贝塞尔曲线分段结构无效", 422)
                                controls = {key: _number(curve.get(key), prop + ".easing.curve." + key, 0, 1)
                                            for key in ("x1", "y1", "x2", "y2")}
                                if controls["x1"] > controls["x2"]:
                                    raise FilmError("INVALID_FILM_KEYFRAMES", prop + " 的贝塞尔控制点必须满足 x1 <= x2", 422)
                            elif set(raw_easing) == {"type", "preset", "start", "end"}:
                                if raw_easing.get("preset") not in {"linear", "ease_in", "ease_out", "ease_in_out"}:
                                    raise FilmError("INVALID_FILM_KEYFRAMES", prop + " 的分段缓动预设无效", 422)
                            else:
                                raise FilmError("INVALID_FILM_KEYFRAMES", prop + " 的分段缓动结构无效", 422)
                            window_start = _number(raw_easing.get("start"), prop + ".easing.start", 0, 1)
                            window_end = _number(raw_easing.get("end"), prop + ".easing.end", 0, 1)
                            if window_end <= window_start:
                                raise FilmError("INVALID_FILM_KEYFRAMES", prop + " 的分段缓动区间必须递增", 422)
                        else:
                            raise FilmError("INVALID_FILM_KEYFRAMES", prop + " 的缓动结构类型无效", 422)
                    else:
                        raise FilmError("INVALID_FILM_KEYFRAMES", prop + " 的缓动格式无效", 422)
                    last_at = at
            mapped, warnings = _film_keyframes(channels, duration)
            if warnings or len(mapped) != len(channels):
                raise FilmError("INVALID_FILM_KEYFRAMES", "；".join(warnings) or "关键帧没有完整映射", 422)
        except (FilmError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            issues.append("data-film-keyframes 无效：" + str(exc)[:320])

    grade_text = attrs.get("data-film-grade")
    if grade_text is not None:
        if clip.get("tag") not in {"video", "img"}:
            issues.append("data-film-grade 只支持 video/img 片段")
        else:
            try:
                _normalize_grade(grade_text)
            except FilmError as exc:
                issues.append(("data-film-grade 无效：" + str(exc))[:320])

    mask_text = attrs.get("data-film-mask-keyframes")
    if mask_text is not None:
        try:
            points = json.loads(mask_text)
            if not isinstance(points, list) or not points:
                raise FilmError("INVALID_FILM_MASK_KEYFRAMES", "必须是非空 JSON 数组", 422)
            if duration is None:
                raise FilmError("INVALID_FILM_MASK_KEYFRAMES", "片段时长未知，无法验证关键帧", 422)
            if len(points) > 128:
                raise FilmError("INVALID_FILM_MASK_KEYFRAMES", "关键帧最多 128 个", 422)
            previous_at = -1.0
            for point in points:
                if not isinstance(point, dict) or set(point) - {"at", "value", "easing"}:
                    raise FilmError("INVALID_FILM_MASK_KEYFRAMES", "关键帧结构无效", 422)
                at = _number(point.get("at"), "mask_path.at", 0, min(600, duration))
                if at <= previous_at:
                    raise FilmError("INVALID_FILM_MASK_KEYFRAMES", "关键帧时间必须严格递增且不能重复", 422)
                easing = str(point.get("easing") or "linear")
                if easing not in {"linear", "ease_in", "ease_out", "ease_in_out"}:
                    raise FilmError("INVALID_FILM_MASK_KEYFRAMES", "不支持缓动 " + easing, 422)
                previous_at = at
            mapped, warnings = _film_mask_keyframes(
                [{"property": "mask_path", "keyframes": points}], duration
            )
            if warnings or len(mapped) != len(points):
                raise FilmError("INVALID_FILM_MASK_KEYFRAMES", "；".join(warnings) or "蒙版关键帧没有完整映射", 422)
        except (FilmError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            issues.append("data-film-mask-keyframes 无效：" + str(exc)[:320])

    if "data-film-mask-space" in attrs and attrs["data-film-mask-space"] != "composition":
        issues.append("data-film-mask-space 只接受 'composition'")
    return issues


def _normalize_film_markers(value: Any, *, max_time: float | None = None) -> list[dict[str, Any]]:
    """Validate and canonically order persistent timeline markers."""
    if value is None:
        value = []
    if not isinstance(value, list):
        raise FilmError("INVALID_FILM_MARKERS", "film-markers 必须是数组", 422)
    if len(value) > 500:
        raise FilmError("TOO_MANY_FILM_MARKERS", "影片标记最多允许 500 个", 422)
    markers: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(value):
        if not isinstance(raw, dict):
            raise FilmError("INVALID_FILM_MARKER", f"第 {index + 1} 个影片标记必须是对象", 422)
        marker_id = raw.get("id")
        if not isinstance(marker_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", marker_id):
            raise FilmError("INVALID_FILM_MARKER_ID", "影片标记 ID 只允许 1–80 位 ASCII 字母、数字、下划线和连字符", 422)
        if marker_id in seen:
            raise FilmError("DUPLICATE_FILM_MARKER_ID", f"影片标记 ID 重复：{marker_id}", 422)
        seen.add(marker_id)
        at = raw.get("at")
        if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(float(at)) or float(at) < 0:
            raise FilmError("INVALID_FILM_MARKER_TIME", f"影片标记 {marker_id} 的 at 必须是非负有限秒数", 422)
        label = raw.get("label")
        if not isinstance(label, str) or not label.strip() or len(label.strip()) > 120:
            raise FilmError("INVALID_FILM_MARKER_LABEL", f"影片标记 {marker_id} 的名称必须是 1–120 个字符", 422)
        normalized_at = round(float(at), 3)
        if max_time is not None and normalized_at > round(float(max_time), 3):
            raise FilmError(
                "FILM_MARKER_OUT_OF_BOUNDS",
                f"影片标记 {marker_id} 位于 {normalized_at:.3f}s，超出最后一个片段的结束时间 {float(max_time):.3f}s。",
                422,
            )
        markers.append({"id": marker_id, "at": normalized_at, "label": label.strip()})
    return sorted(markers, key=lambda item: (item["at"], item["id"]))


class _FilmParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.in_body = False
        self.html_seen = False
        self.html_closed = False
        self.head_seen = False
        self.head_closed = False
        self.body_seen = False
        self.body_closed = False
        self.tracks = []
        self.current_track = None
        self.problems = []
        self.clip_stack = []
        self.body_comments = []
        self.outer_comments = []
        self.timeline_marker_metadata = []

    def handle_starttag(self, tag, attrs):
        line_number = self.getpos()[0]
        attr_map = {}
        for key, value in attrs:
            if key in attr_map:
                self.problems.append(f"第 {line_number} 行：重复属性 {key!r}")
            attr_map[key] = "" if value is None else value
        parent = self.stack[-1] if self.stack else ""
        if tag == "body":
            unknown = [key for key in attr_map if key not in _FILM_DOCUMENT_ATTRIBUTES]
            self.problems.extend(
                f"第 {line_number} 行：body 不允许未知属性 {key!r}" for key in unknown
            )
            if parent != "html":
                self.problems.append(f"第 {line_number} 行：body 必须是 html 的直接子元素")
            if self.body_seen:
                self.problems.append(f"第 {line_number} 行：存在多个 body 元素")
            self.body_seen, self.in_body = True, True
            self.stack.append(tag)
            return
        if not self.in_body:
            if tag == "html" and not self.body_seen and not parent:
                if self.html_seen:
                    self.problems.append(f"第 {line_number} 行：存在多个 html 根元素")
                self.html_seen = True
                self.html_closed = False
                unknown = [key for key in attr_map if key not in (_FILM_DOCUMENT_ATTRIBUTES | {"xmlns"})]
                self.problems.extend(
                    f"第 {line_number} 行：html 不允许未知属性 {key!r}" for key in unknown
                )
                self.stack.append(tag)
                return
            if tag == "head" and not self.body_seen:
                if self.head_seen:
                    self.problems.append(f"第 {line_number} 行：存在多个 head 元素")
                self.head_seen = True
                self.head_closed = False
                if parent != "html" or "head" in self.stack:
                    self.problems.append(f"第 {line_number} 行：head 必须是 html 的直接子元素且不能嵌套")
                self.problems.extend(
                    f"第 {line_number} 行：head 不允许未知属性 {key!r}"
                    for key in attr_map if key not in _FILM_HEAD_ATTRIBUTES["head"]
                )
                self.stack.append(tag)
                return
            if tag in {"meta", "link", "style", "title"} and not self.body_seen and "head" in self.stack:
                if parent != "head":
                    self.problems.append(f"第 {line_number} 行：{tag} 必须是 head 的直接子元素")
                self.problems.extend(
                    f"第 {line_number} 行：{tag} 不允许未知属性 {key!r}"
                    for key in attr_map if key not in _FILM_HEAD_ATTRIBUTES[tag]
                )
                if tag == "meta" and str(attr_map.get("name") or "").strip().lower() == "film-markers":
                    self.timeline_marker_metadata.append((line_number, attr_map.get("content", "")))
                if tag not in VOID_TAGS:
                    self.stack.append(tag)
                return
            self.problems.append(
                f"第 {line_number} 行：元素 <{tag}> 不允许出现在 head/html 结构之外；"
                "轨道与媒体片段必须位于 body 的 section 内"
            )
            if tag not in VOID_TAGS:
                self.stack.append(tag)
            return
        if tag == "section" and self.in_body:
            self.problems.extend(
                f"第 {line_number} 行：{issue}" for issue in _film_attribute_issues("section", attr_map)
            )
            if parent != "body":
                self.problems.append(f"第 {line_number} 行：section 必须是 body 的直接子元素")
            if self.current_track is not None:
                self.problems.append("轨道不能嵌套")
            tid = attr_map.get("id") or f"track-{len(self.tracks) + 1:03d}"
            attr_map["id"] = tid
            self.current_track = {"id": tid, "attrs": attr_map, "clips": [], "comments": []}
            self.tracks.append(self.current_track)
            self.stack.append(tag)
            return
        if tag in CLIP_TAGS and self.in_body:
            self.problems.extend(
                f"第 {line_number} 行：{issue}" for issue in _film_attribute_issues(tag, attr_map)
            )
            if parent != "section" or self.current_track is None:
                self.problems.append(f"第 {line_number} 行：{tag} 必须是 section 的直接子元素")
                self.stack.append(tag)
                return
            if self.clip_stack:
                self.problems.append(f"片段元素不得嵌套：{tag}")
            src = str(attr_map.get("src") or "").strip()
            if tag == "gap":
                # An intentional gap is a source-less opaque-black interval,
                # not a missing shot. Keep its schema deliberately narrow.
                unknown_gap_attrs = [key for key in attr_map if key not in _FILM_GAP_ATTRIBUTES]
                self.problems.extend(
                    f"gap 不允许媒体或展示属性 {key!r}" for key in unknown_gap_attrs
                )
                raw_id = attr_map.get("id")
                if not isinstance(raw_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", raw_id):
                    self.problems.append("gap 必须显式提供 1–80 位稳定 ID")
                try:
                    _number(attr_map.get("data-gap-duration"), "data-gap-duration", 0.001)
                except FilmError as exc:
                    self.problems.append(str(exc))
            elif tag == "unmatched":
                # An unmatched slot is a source-less shot requirement. Its ID
                # must be explicit and stable; it cannot borrow ordinary-media
                # defaults or carry a fabricated asset reference.
                if "src" in attr_map:
                    self.problems.append("unmatched 不能包含 src（未匹配占位不引用真实素材）")
                if "data-asset-id" in attr_map:
                    self.problems.append("unmatched 不能包含 data-asset-id（不得虚构素材引用）")
                raw_id = attr_map.get("id")
                if not isinstance(raw_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", raw_id):
                    self.problems.append("unmatched 必须显式提供 1–80 位稳定 ID")
                try:
                    # Zero duration is a semantic QC blocker rather than a
                    # parser failure: the validation/report path must be able
                    # to inspect persisted malformed slots without rewriting them.
                    _number(attr_map.get("data-unmatched-duration"), "data-unmatched-duration", 0.0)
                except FilmError as exc:
                    self.problems.append(str(exc))
                requirement = str(attr_map.get("data-unmatched-requirement") or "").strip()
                if not requirement:
                    self.problems.append("unmatched 缺少 data-unmatched-requirement")
                elif len(requirement) > 2000:
                    self.problems.append("unmatched data-unmatched-requirement 超过 2000 字符")
            else:
                if not src:
                    self.problems.append(f"{tag} 缺少 src")
                else:
                    try:
                        _validate_src_syntax(src)
                    except FilmError as exc:
                        self.problems.append(str(exc))
                if src:
                    src_in, src_out = _source_range(src)
                    if src_out is None:
                        self.problems.append(f"第 {line_number} 行：{tag} 必须使用 #t=in,out 指定明确的源区间")
                    elif tag in {"img", "iframe"} and abs(src_in) > 0.001:
                        self.problems.append(f"第 {line_number} 行：{tag} 必须使用 #t=0,length 指定片段时长")
            at = attr_map.get("at", "0")
            try:
                _number(at, "at", 0)
            except FilmError as exc:
                self.problems.append(str(exc))
            cid = attr_map.get("id")
            if not cid:
                key = f"{self.current_track['id']}|{src}|{at}|{tag}"
                if tag in {"unmatched", "gap"}:
                    # Keep parsing far enough to aggregate structural diagnostics;
                    # parse_film() still rejects a missing explicit source-less ID.
                    cid = f"{tag}-invalid-" + hashlib.sha1(
                        f"{line_number}:{key}".encode("utf-8")
                    ).hexdigest()[:12]
                else:
                    cid = "clip-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
                attr_map["id"] = cid
            self.current_track["clips"].append({"id": cid, "tag": tag, "attrs": attr_map})
            if tag not in VOID_TAGS:
                self.clip_stack.append({"tag": tag, "text": ""})
                self.stack.append(tag)
            return
        if self.in_body and tag != "html":
            self.problems.append(f"第 {line_number} 行：body 中不允许 {tag}；只接受 section 与媒体片段")
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        line_number = self.getpos()[0]
        if tag == "html":
            if "html" not in self.stack:
                self.problems.append(f"第 {line_number} 行：存在未匹配的 html 结束标签")
            else:
                self.html_closed = True
        if tag == "head":
            if "head" not in self.stack:
                self.problems.append(f"第 {line_number} 行：存在未匹配的 head 结束标签")
            else:
                self.head_closed = True
        if tag == "body":
            self.in_body, self.body_closed = False, True
        if tag in CLIP_TAGS and self.clip_stack:
            if self.clip_stack[-1]["tag"] != tag:
                self.problems.append(f"片段结束标签不匹配：{tag}")
            else:
                if self.clip_stack[-1]["text"].strip():
                    self.problems.append(f"{tag} 必须为空元素")
                self.clip_stack.pop()
        if tag == "section":
            self.current_track = None
        if tag in self.stack:
            idx = len(self.stack) - 1 - self.stack[::-1].index(tag)
            del self.stack[idx:]

    def handle_comment(self, data):
        line_number = self.getpos()[0]
        if "--" in data or data.endswith("-"):
            self.problems.append(f"第 {line_number} 行：HTML 注释内容包含非法的连字符序列")
            return
        comment = "<!--" + data + "-->"
        if self.clip_stack:
            self.problems.append(f"第 {line_number} 行：媒体片段内部不允许注释；请将注释放在片段之间")
            return
        if self.in_body:
            if self.current_track is not None:
                clips = self.current_track.get("clips") or []
                self.current_track.setdefault("comments", []).append({
                    "after_clip_id": clips[-1]["id"] if clips else None,
                    "html": comment,
                })
            else:
                tracks = self.tracks or []
                self.body_comments.append({
                    "after_track_id": tracks[-1]["id"] if tracks else None,
                    "html": comment,
                })
            return
        # head_html is retained verbatim, so comments inside <head> already
        # survive round-trips. Other wrapper comments are kept outside the
        # regenerated document nodes rather than silently discarded.
        if "head" not in self.stack:
            self.outer_comments.append(comment)

    def handle_data(self, data):
        if self.clip_stack:
            self.clip_stack[-1]["text"] += data
            if data.strip():
                self.problems.append(f"{self.clip_stack[-1]['tag']} 必须为空元素")
        elif self.in_body and data.strip():
            line_number = self.getpos()[0]
            self.problems.append(
                f"第 {line_number} 行：body 中不允许裸文本节点；请将文字放入显式的 HTML 场景或字幕片段，"
                "避免编辑 film.html 时丢失内容"
            )
        elif not self.in_body and "head" not in self.stack and data.strip():
            line_number = self.getpos()[0]
            self.problems.append(
                f"第 {line_number} 行：head/body 之外不允许裸文本节点；保存时无法安全保留该内容"
            )


class _FilmHeadSourceLocator(HTMLParser):
    """Locate the real head element; comments and script/style text are not markup."""
    def __init__(self, source: str):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.line_offsets = [0]
        for match in re.finditer("\n", source):
            self.line_offsets.append(match.end())
        self.stack: list[str] = []
        self.head_start: int | None = None
        self.head_end: int | None = None
        self.script_line: int | None = None
        self.feed(source)
        self.close()

    def _position(self) -> int:
        line, column = self.getpos()
        return self.line_offsets[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if tag == "head" and self.head_start is None:
            self.head_start = self._position()
        if tag == "script" and "head" in self.stack and self.head_end is None:
            self.script_line = self.getpos()[0]
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        position = self._position()
        if tag == "head" and self.head_start is not None and self.head_end is None:
            closing_end = self.source.find(">", position)
            if closing_end >= 0:
                self.head_end = closing_end + 1
        if tag in self.stack:
            index = len(self.stack) - 1 - self.stack[::-1].index(tag)
            del self.stack[index:]



class _UnmatchedValidationSanitizer(HTMLParser):
    """Build an in-memory validation copy that removes malformed UNMATCHED attributes."""

    _SAFE_UNMATCHED_ATTRIBUTES = {
        "id", "at", "data-unmatched-duration",
        "data-unmatched-requirement", "data-unmatched-reason",
    }

    def __init__(self, source: str):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.line_offsets = [0]
        for match in re.finditer("\n", source):
            self.line_offsets.append(match.end())
        self.replacements: list[tuple[int, int, str]] = []
        self.diagnostics: list[dict[str, Any]] = []

    def handle_starttag(self, tag, attrs):
        if tag != "unmatched":
            return
        line, column = self.getpos()
        start = self.line_offsets[line - 1] + column
        raw_tag = self.get_starttag_text() or ""
        end = start + len(raw_tag)
        invalid_fields: list[str] = []
        null_fields: list[str] = []
        sanitized: dict[str, str] = {}
        seen: set[str] = set()

        for key, value in attrs:
            if key in seen:
                invalid_fields.append(f"attrs.{key}:duplicate")
                continue
            seen.add(key)
            if key == "src":
                invalid_fields.append("attrs.src:forbidden")
                continue
            if key == "data-asset-id":
                invalid_fields.append("attrs.data-asset-id:forbidden")
                continue
            if key not in _FILM_CLIP_ATTRIBUTES:
                invalid_fields.append(f"attrs.{key}:unknown")
                continue
            if key not in self._SAFE_UNMATCHED_ATTRIBUTES:
                invalid_fields.append(f"attrs.{key}:unsupported")
                continue
            sanitized[key] = "" if value is None else str(value)
            if value is None:
                invalid_fields.append(f"attrs.{key}:missing_value")

        raw_id = sanitized.get("id", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", raw_id or ""):
            invalid_fields.append("clip.id")
            synthetic_id = "unmatched-invalid-" + hashlib.sha1(
                f"{line}:{column}".encode("ascii")
            ).hexdigest()[:12]
            sanitized["id"] = synthetic_id

        if "at" in sanitized:
            try:
                _number(sanitized["at"], "at", 0)
            except FilmError:
                invalid_fields.append("attrs.at")
                null_fields.append("at")
                # Place the temporary parser value after any ordinary media
                # interval; the public diagnostic restores at=None.
                sanitized["at"] = "5"

        duration = sanitized.get("data-unmatched-duration")
        try:
            parsed_duration = _number(duration, "data-unmatched-duration", 0)
            if parsed_duration <= 0:
                raise FilmError("INVALID_UNMATCHED", "duration must be greater than zero", 422)
        except FilmError:
            invalid_fields.append("attrs.data-unmatched-duration")
            null_fields.append("duration")
            sanitized["data-unmatched-duration"] = "1"

        requirement = sanitized.get("data-unmatched-requirement", "")
        if not requirement.strip():
            invalid_fields.append("attrs.data-unmatched-requirement")
            null_fields.append("requirement")
            sanitized["data-unmatched-requirement"] = "MISSING_UNMATCHED_REQUIREMENT"
        elif len(requirement.strip()) > 2000:
            invalid_fields.append("attrs.data-unmatched-requirement:max_length")
            null_fields.append("requirement")
            sanitized["data-unmatched-requirement"] = "UNMATCHED_REQUIREMENT_TOO_LONG"

        invalid_fields = list(dict.fromkeys(invalid_fields))
        if not invalid_fields:
            return

        self.diagnostics.append({
            "clip_id": sanitized["id"],
            "invalid_fields": invalid_fields,
            "null_fields": list(dict.fromkeys(null_fields)),
        })
        attrs_text = "".join(
            f' {key}="{html.escape(value, quote=True)}"'
            for key, value in sanitized.items()
        )
        self_closing = raw_tag.rstrip().endswith("/>")
        replacement = "<unmatched" + attrs_text + ("/>" if self_closing else ">")
        self.replacements.append((start, end, replacement))

    def sanitized_source(self) -> str:
        result = self.source
        for start, end, replacement in sorted(self.replacements, reverse=True):
            result = result[:start] + replacement + result[end:]
        return result


def parse_film_for_validation(text: str) -> tuple[dict, list[dict[str, Any]]]:
    """Validation-only tolerant parse; normal read/edit/render APIs remain strict."""
    strict_error = None
    try:
        return parse_film(text), []
    except FilmError as exc:
        # Some parser validation paths surface a specific INVALID_NUMBER or
        # metadata code before the final INVALID_FILM aggregation. The narrow
        # sanitizer is still safe to try: it changes only UNMATCHED start tags,
        # and the entire sanitized document must then pass the strict parser.
        strict_error = exc

    sanitizer = _UnmatchedValidationSanitizer(text)
    sanitizer.feed(text)
    sanitizer.close()
    if not sanitizer.diagnostics:
        raise strict_error

    try:
        document = parse_film(sanitizer.sanitized_source())
    except FilmError:
        raise strict_error

    return document, sanitizer.diagnostics


def parse_film(text: str) -> dict:
    if not isinstance(text, str) or not text.strip():
        raise FilmError("INVALID_FILM", "film.html 为空", 422)
    head_locator = _FilmHeadSourceLocator(text)
    if head_locator.head_start is None or head_locator.head_end is None:
        raise FilmError("INVALID_FILM", "film.html 缺少完整 head 元素", 422)
    head = text[head_locator.head_start:head_locator.head_end]
    # HTMLParser treats <title> contents as raw text, so catch malformed head-only
    # tags there before the parser loses their structural meaning.
    for container in re.finditer(r"<(title|style)\b[^>]*>(.*?)</\1\s*>", head, re.I | re.S):
        nested = re.search(r"<(meta|link|style|title)\b", container.group(2), re.I)
        if nested:
            head_open = re.search(r"<head\b[^>]*>", text, re.I)
            offset = (head_open.end() if head_open else 0) + container.start(2) + nested.start()
            line_number = text.count("\n", 0, offset) + 1
            raise FilmError(
                "INVALID_FILM",
                f"第 {line_number} 行：{nested.group(1)} 必须是 head 的直接子元素",
                422,
            )
    if head_locator.script_line is not None:
        line_number = head_locator.script_line
        raise FilmError("INVALID_FILM", f"第 {line_number} 行：film.html 的 head 禁止 script；动态画面应放在 scenes/*.html", 422)
    parser = _FilmParser()
    parser.feed(text)
    parser.close()
    problems = list(dict.fromkeys(parser.problems))
    if not parser.html_seen or not parser.html_closed:
        problems.append("html 根元素不完整")
    if not parser.head_seen or not parser.head_closed:
        problems.append("head 标签不完整")
    if not parser.body_seen or not parser.body_closed:
        problems.append("body 标签不完整")
    if parser.current_track is not None:
        problems.append("轨道 section 标签不完整：存在未闭合的轨道")
    if parser.clip_stack:
        open_clips = ", ".join(str(item.get("tag") or "unknown") for item in parser.clip_stack[:8])
        problems.append("媒体片段结束标签不完整：存在未闭合片段 " + open_clips)
    if parser.stack:
        open_elements = ", ".join(str(tag) for tag in parser.stack[-8:])
        problems.append("HTML 元素未闭合或 wrapper 层级不完整：" + open_elements)
    track_ids = [t["id"] for t in parser.tracks]
    clip_ids = [c["id"] for t in parser.tracks for c in t["clips"]]
    if len(track_ids) != len(set(track_ids)):
        problems.append("轨道 id 必须唯一")
    if len(clip_ids) != len(set(clip_ids)):
        problems.append("片段 id 必须全片唯一")
    if not parser.tracks:
        problems.append("film.html 至少需要一个 section 轨道")
    runtime_warnings: list[str] = []
    for track in parser.tracks:
        ordered = sorted(track["clips"], key=lambda c: _number(c["attrs"].get("at", 0), "at", 0))
        # At most two clips may overlap on a track, and only when their fade
        # envelopes explicitly describe the same transition interval.
        active_clips: list[dict[str, Any]] = []
        for clip in ordered:
            override_issues, override_warnings = _film_override_diagnostics(clip)
            problems.extend(
                f"片段 {clip['id']} 的 overrides 无效：{issue}" for issue in override_issues
            )
            runtime_warnings.extend(
                f"片段 {clip['id']} 的 overrides 提示：{warning}" for warning in override_warnings
            )
            if "volume_envelope" in clip["attrs"]:
                try:
                    _parse_volume_envelope(clip["attrs"]["volume_envelope"])
                except FilmError as exc:
                    problems.append(f"片段 {clip['id']} 的音量包络无效：{exc}")
            for metadata_issue in _film_runtime_metadata_issues(clip):
                problems.append(f"片段 {clip['id']} 的运行时元数据无效：{metadata_issue}")
            if "fade" in clip["attrs"]:
                try:
                    fade_in, fade_out = _parse_fade(clip["attrs"]["fade"])
                    fade_duration = clip_duration(clip)
                    if fade_duration is not None and fade_in + fade_out > fade_duration + 0.001:
                        problems.append(
                            f"片段 {clip['id']} 的淡入淡出合计超过片段时长"
                        )
                except FilmError as exc:
                    problems.append(f"片段 {clip['id']} 的 fade 无效：{exc}")
            end = clip_end(clip)
            at = _number(clip["attrs"].get("at", 0), "at", 0)
            active_clips = [
                active for active in active_clips
                if clip_end(active) is None or clip_end(active) > at + 0.001
            ]
            overlap_allowed = False
            if len(active_clips) >= 2:
                problems.append(
                    f"轨道 {track['id']} 片段重叠："
                    + "、".join(str(active["id"]) for active in active_clips[-2:])
                    + f" 与 {clip['id']}（不允许三个片段同时重叠）"
                )
            elif len(active_clips) == 1:
                previous = active_clips[0]
                previous_end = clip_end(previous)
                if previous_end is None:
                    overlap = None
                else:
                    overlap = previous_end - at
                if overlap is not None and overlap > 0.001:
                    if not _clip_overlap_is_valid(previous, clip, overlap):
                        problems.append(
                            f"轨道 {track['id']} 片段重叠：{previous['id']} 与 {clip['id']}"
                        )
            active_clips.append(clip)
    if problems:
        raise FilmError("INVALID_FILM", "film.html 校验失败：\n- " + "\n- ".join(problems), 422)
    markers: list[dict[str, Any]] = []
    if len(parser.timeline_marker_metadata) > 1:
        raise FilmError("DUPLICATE_FILM_MARKERS_META", "film.html 只能包含一个 film-markers 元数据标签", 422)
    if parser.timeline_marker_metadata:
        marker_line, marker_content = parser.timeline_marker_metadata[0]
        try:
            markers = _normalize_film_markers(
                json.loads(marker_content), max_time=_film_document_duration({"tracks": parser.tracks})
            )
        except json.JSONDecodeError as exc:
            raise FilmError("INVALID_FILM_MARKERS", f"第 {marker_line} 行：film-markers 不是合法 JSON", 422) from exc
    viewport = re.search(r'<meta\b[^>]*\bname\s*=\s*["\']?viewport["\']?[^>]*\bcontent\s*=\s*["\']width\s*=\s*(\d+)\s*,?\s*height\s*=\s*(\d+)', head, re.I)
    stage = {"width": int(viewport.group(1)), "height": int(viewport.group(2))} if viewport else {"width": 1920, "height": 1080}
    fps_tag = re.search(r'<meta\b(?=[^>]*\bname\s*=\s*["\']?film-fps["\']?)[^>]*>', head, re.I)
    fps = config.DEFAULT_FPS
    if fps_tag:
        fps_attr = re.search(r'\bcontent\s*=\s*("[^"]*"|\'[^\']*\'|[^\s>]+)', fps_tag.group(0), re.I)
        raw_fps = None
        if fps_attr:
            raw_fps = fps_attr.group(1).strip()
            if len(raw_fps) >= 2 and raw_fps[0] == raw_fps[-1] and raw_fps[0] in {"'", '"'}:
                raw_fps = raw_fps[1:-1]
        if raw_fps is None or not re.fullmatch(r"\d+", raw_fps):
            raise FilmError("INVALID_FPS", "film.html 的 film-fps 元数据必须是 1–60 的整数。", 422)
        fps = int(raw_fps)
        if not 1 <= fps <= 60:
            raise FilmError("INVALID_FPS", f"film.html 的 film-fps={fps} 超出 1–60 范围。", 422)
    for track in parser.tracks:
        for clip in track["clips"]:
            transform_text = clip["attrs"].get("data-film-transform")
            if not transform_text:
                continue
            transform = json.loads(transform_text)
            if (
                int(transform["stage_width"]) != stage["width"]
                or int(transform["stage_height"]) != stage["height"]
            ):
                raise FilmError(
                    "FILM_TRANSFORM_STAGE_MISMATCH",
                    f"片段 {clip['id']} 的 data-film-transform 舞台尺寸 "
                    f"{transform['stage_width']}×{transform['stage_height']} 与 film.html viewport "
                    f"{stage['width']}×{stage['height']} 不一致；请同步修正，不会静默缩放。",
                    422,
                )
    return {
        "stage": stage, "fps": fps, "head_html": head, "tracks": parser.tracks,
        "markers": markers,
        "body_comments": parser.body_comments, "outer_comments": parser.outer_comments,
        "warnings": runtime_warnings,
    }


def _serialize_attrs(attrs: dict[str, Any]) -> str:
    parts = []
    for key, value in attrs.items():
        if value is None or value is False:
            continue
        parts.append(f' {key}=""' if value is True else f' {key}="{html.escape(str(value), quote=True)}"')
    return "".join(parts)


def _film_document_roundtrip_matches(expected: dict, actual: dict) -> bool:
    """Compare semantic FilmDocument state while allowing managed head metadata.

    serialize_film canonically writes viewport, film-fps and film-markers meta
    tags. Those tags are represented separately by stage/fps/markers in the
    parsed document, so their textual presence is not a semantic document diff.
    All other head markup and every parsed track/clip/comment field remain exact.
    """
    def comparable(document: dict) -> dict:
        result = copy.deepcopy(document)
        head = str(result.get("head_html") or "")
        for name in ("viewport", "film-fps", "film-markers"):
            pattern = (
                rf"""<meta\b(?=[^>]*\bname\s*=\s*"""
                rf"""(?:"{re.escape(name)}"|'{re.escape(name)}'|{re.escape(name)}(?=\s|/?>)))[^>]*>"""
            )
            head = re.sub(pattern, "", head, flags=re.I)
        result["head_html"] = head
        return result

    return comparable(expected) == comparable(actual)

def serialize_film(doc: dict) -> str:
    stage = doc.get("stage") or {"width": 1920, "height": 1080}
    head = doc.get("head_html") or '<head><meta charset="utf-8"></head>'
    fps = doc.get("fps", config.DEFAULT_FPS)
    if isinstance(fps, bool) or not isinstance(fps, int) or not 1 <= fps <= 60:
        raise FilmError("INVALID_FPS", "film.html 帧率必须是 1–60 的整数。", 422)
    viewport = f'<meta name="viewport" content="width={int(stage["width"])},height={int(stage["height"])}">'
    if re.search(r"""<meta\b[^>]*\bname\s*=\s*['"]?viewport""", head, re.I):
        head = re.sub(r"""<meta\b[^>]*\bname\s*=\s*['"]?viewport['"]?[^>]*>""", viewport, head, count=1, flags=re.I)
    else:
        head = head.replace("</head>", viewport + "</head>", 1)
    fps_meta = f'<meta name="film-fps" content="{fps}">'
    fps_pattern = r"""<meta\b(?=[^>]*\bname\s*=\s*['"]?film-fps['"]?)[^>]*>"""
    if re.search(fps_pattern, head, re.I):
        head = re.sub(fps_pattern, fps_meta, head, count=1, flags=re.I)
    else:
        head = head.replace("</head>", fps_meta + "</head>", 1)
    marker_pattern = r"""<meta\b(?=[^>]*\bname\s*=\s*(?:"film-markers"|'film-markers'|film-markers(?=\s|/?>)))[^>]*>"""
    head = re.sub(marker_pattern, "", head, flags=re.I)
    markers = _normalize_film_markers(doc.get("markers", []), max_time=_film_document_duration(doc))
    if markers:
        marker_content = html.escape(
            json.dumps(markers, ensure_ascii=False, separators=(",", ":")), quote=True
        )
        marker_meta = f'<meta name="film-markers" content="{marker_content}">'
        head, marker_insertions = re.subn(
            r"</head\s*>", lambda match: marker_meta + match.group(0),
            head, count=1, flags=re.I
        )
        if marker_insertions != 1:
            raise FilmError("INVALID_FILM", "film.html 缺少完整 head，不能持久化影片标记", 422)

    def comment_html(item: Any):
        if isinstance(item, str):
            return item if item.startswith("<!--") and item.endswith("-->") else ""
        if not isinstance(item, dict):
            return ""
        value = item.get("html")
        return value if isinstance(value, str) and value.startswith("<!--") and value.endswith("-->") else ""

    def serialize_track(track: dict) -> str:
        attrs = dict(track.get("attrs") or {})
        attrs["id"] = track["id"]
        row = [f"<section{_serialize_attrs(attrs)}>"]
        comments = [item for item in track.get("comments") or [] if comment_html(item)]
        emitted = set()
        clips = sorted(
            track.get("clips") or [],
            key=lambda clip: _number(clip["attrs"].get("at", 0), "at", 0),
        )

        def append_comments(anchor):
            for index, item in enumerate(comments):
                if index not in emitted and item.get("after_clip_id") == anchor:
                    row.append(comment_html(item))
                    emitted.add(index)

        append_comments(None)
        for clip in clips:
            clip_attrs = dict(clip.get("attrs") or {})
            clip_attrs["id"] = clip["id"]
            row.append(
                f"<img{_serialize_attrs(clip_attrs)}>"
                if clip["tag"] == "img"
                else f"<{clip['tag']}{_serialize_attrs(clip_attrs)}></{clip['tag']}>"
            )
            append_comments(clip["id"])
        # Keep comments whose anchor clip was explicitly removed; do not silently
        # destroy human notes as a side effect of an edit.
        for index, item in enumerate(comments):
            if index not in emitted:
                row.append(comment_html(item))
        row.append("</section>")
        return "\n".join(row)

    rows = []
    body_comments = [item for item in doc.get("body_comments") or [] if comment_html(item)]
    emitted_body_comments = set()

    def append_body_comments(anchor):
        for index, item in enumerate(body_comments):
            if index not in emitted_body_comments and item.get("after_track_id") == anchor:
                rows.append(comment_html(item))
                emitted_body_comments.add(index)

    tracks = list(doc.get("tracks") or [])
    append_body_comments(None)
    for track in tracks:
        rows.append(serialize_track(track))
        append_body_comments(track["id"])
    for index, item in enumerate(body_comments):
        if index not in emitted_body_comments:
            rows.append(comment_html(item))

    outer_comments = [comment_html(item) for item in doc.get("outer_comments") or [] if comment_html(item)]
    outer = ("\n".join(outer_comments) + "\n") if outer_comments else ""
    return "<!doctype html>\n<html>\n" + outer + head + "\n<body>\n" + "\n".join(rows) + "\n</body>\n</html>\n"


def _find_clip(doc: dict, clip_id: str) -> tuple[dict, dict]:
    if not clip_id:
        raise FilmError("CLIP_ID_REQUIRED", "操作缺少 clip id")
    for track in doc["tracks"]:
        for clip in track["clips"]:
            if clip["id"] == clip_id:
                return track, clip
    raise FilmError("CLIP_NOT_FOUND", f"片段不存在或已被删除：{clip_id}", 409)


def _find_track(doc: dict, track_id: str) -> dict:
    for track in doc["tracks"]:
        if track["id"] == track_id:
            return track
    raise FilmError("TRACK_NOT_FOUND", f"轨道不存在：{track_id}", 409)

def validate_film(text: str) -> list[str]:
    """Return validation diagnostics; an empty list means the film is structurally valid."""
    try:
        parse_film(text)
    except FilmError as exc:
        return [str(exc)]
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        return [f"film.html 无法验证：{exc}"]
    return []


def _ensure_unlocked(track: dict, clip: dict | None = None):
    if "locked" in (track.get("attrs") or {}):
        raise FilmError("TRACK_LOCKED", f"轨道 {track['id']} 已锁定，不能编辑", 409)
    if clip is not None and "data-clip-locked" in (clip.get("attrs") or {}):
        raise FilmError("CLIP_LOCKED", f"片段 {clip['id']} 已锁定，不能编辑", 409)


def _validate_doc(doc: dict):
    fps = doc.get("fps", config.DEFAULT_FPS)
    if isinstance(fps, bool) or not isinstance(fps, int) or not 1 <= fps <= 60:
        raise FilmError("INVALID_FPS", "影片帧率必须是 1–60 的整数。", 422)
    _normalize_film_markers(doc.get("markers", []))
    track_ids = [t["id"] for t in doc["tracks"]]
    clip_ids = [c["id"] for t in doc["tracks"] for c in t["clips"]]
    if len(track_ids) != len(set(track_ids)) or len(clip_ids) != len(set(clip_ids)):
        raise FilmError("DUPLICATE_ID", "轨道 ID 与片段 ID 必须唯一")
    if not doc["tracks"]:
        raise FilmError("NO_TRACKS", "影片至少需要一条轨道")
    for track in doc["tracks"]:
        active_clips: list[dict[str, Any]] = []
        ordered_clips = sorted(
            track["clips"], key=lambda c: _number(c["attrs"].get("at", 0), "at", 0)
        )
        for clip in ordered_clips:
            attrs = clip["attrs"]
            if clip.get("tag") == "gap":
                clip_id = clip.get("id")
                if not isinstance(clip_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", clip_id):
                    raise FilmError("INVALID_GAP", "gap 必须具有稳定且合法的 ID", 422)
                unknown_gap_attrs = [key for key in attrs if key not in _FILM_GAP_ATTRIBUTES]
                if unknown_gap_attrs:
                    raise FilmError(
                        "INVALID_GAP",
                        "gap 不允许媒体、素材或展示属性：" + "、".join(sorted(unknown_gap_attrs)),
                        422,
                    )
                if attrs.get("id") is not None and attrs.get("id") != clip_id:
                    raise FilmError("INVALID_GAP", "gap 节点 ID 与文档片段 ID 不一致", 422)
                _number(attrs.get("data-gap-duration"), "data-gap-duration", 0.001)
            for metadata_issue in _film_runtime_metadata_issues(clip):
                raise FilmError(
                    "INVALID_FILM_METADATA",
                    f"片段 {clip['id']} 的运行时元数据无效：{metadata_issue}",
                    422,
                )
            _number(attrs.get("at", 0), "at", 0)
            if clip["tag"] in {"video", "audio"}:
                if "speed" in attrs:
                    _number(attrs["speed"], "speed", 0.25, 4)
                if "volume" in attrs:
                    _number(attrs["volume"], "volume", 0, 2)
            active_clips = [
                active for active in active_clips
                if clip_end(active) is None or clip_end(active) > _number(attrs.get("at", 0), "at", 0) + 0.001
            ]
            at = _number(attrs.get("at", 0), "at", 0)
            if len(active_clips) >= 2:
                raise FilmError(
                    "TRACK_OVERLAP",
                    f"轨道 {track['id']} 片段 {active_clips[-2]['id']}、"
                    f"{active_clips[-1]['id']} 与 {clip['id']} 重叠；不允许三个片段同时重叠",
                    422,
                )
            if len(active_clips) == 1:
                previous = active_clips[0]
                previous_end = clip_end(previous)
                overlap = None if previous_end is None else previous_end - at
                if overlap is not None and overlap > 0.001:
                    if not _clip_overlap_is_valid(previous, clip, overlap):
                        raise FilmError(
                            "TRACK_OVERLAP",
                            f"轨道 {track['id']} 片段 {clip['id']} 与前一片段重叠且没有匹配的交叉淡化",
                            422,
                        )
            active_clips.append(clip)
    _normalize_film_markers(doc.get("markers", []), max_time=_film_document_duration(doc))


def _apply_ripple_delete(
    doc: dict, clip_id: str, requested_split_ids: Any = None,
    split_link_halves: dict[tuple[str, str], list[tuple[str, str, str]]] | None = None,
    *,
    split_event_key: tuple[str, str] | None = None,
    affected_links: set[str] | None = None,
) -> dict:
    """Delete the selected clip's timeline interval and ripple every unlocked track."""
    target_track, target_clip = _find_clip(doc, clip_id)
    _ensure_unlocked(target_track, target_clip)
    cut_start = _number(target_clip.get("attrs", {}).get("at", 0), "at", 0)
    cut_end = clip_end(target_clip)
    if cut_end is None or not math.isfinite(cut_end) or cut_end <= cut_start:
        raise FilmError("RIPPLE_DURATION_UNKNOWN", "波纹删除要求目标片段有明确且为正的时长", 422)
    duration = cut_end - cut_start
    eps = 1e-7

    if requested_split_ids is None:
        requested_split_ids = {}
    if not isinstance(requested_split_ids, dict):
        raise FilmError("INVALID_SPLIT_IDS", "split_ids 必须是对象映射", 422)
    requested_split_ids = {str(key): str(value) for key, value in requested_split_ids.items()}
    known_ids = {clip["id"] for track in doc["tracks"] for clip in track.get("clips", [])}
    used_ids = set(known_ids)
    split_ids: dict[str, str] = {}
    removed_ids: list[str] = []
    shifted_ids: list[str] = []

    # Reject the whole transaction before mutation when ripple would touch any
    # locked track or locked clip, including clips that would be shifted/split.
    for track in doc["tracks"]:
        track_locked = "locked" in (track.get("attrs") or {})
        for clip in track.get("clips") or []:
            attrs = clip.get("attrs") or {}
            at = _number(attrs.get("at", 0), "at", 0)
            end = clip_end(clip)
            affected = (
                clip["id"] == clip_id
                or (end is None and at >= cut_start - eps)
                or (end is not None and (at >= cut_end - eps or end > cut_start + eps))
            )
            if affected and (track_locked or "data-clip-locked" in attrs):
                code = "TRACK_LOCKED" if track_locked else "CLIP_LOCKED"
                target = track["id"] if track_locked else clip["id"]
                if track_locked:
                    message = f"锁定轨道 {target} 将受到波纹删除影响；整笔操作已拒绝 [TRACK_LOCKED]"
                else:
                    message = f"波纹删除会影响已锁定对象 {target}；整笔操作已拒绝 [CLIP_LOCKED]"
                raise FilmError(code, message, 409)

    for track in doc["tracks"]:
        rewritten: list[dict] = []
        for clip in track.get("clips") or []:
            cid = clip["id"]
            attrs = clip.get("attrs") or {}
            at = _number(attrs.get("at", 0), "at", 0)
            end = clip_end(clip)

            if cid == clip_id:
                if affected_links is not None and attrs.get("data-link"):
                    affected_links.add(str(attrs["data-link"]))
                removed_ids.append(cid)
                continue

            if end is None:
                if at >= cut_end - eps:
                    clip["attrs"]["at"] = _fmt(max(0.0, at - duration))
                    shifted_ids.append(cid)
                    rewritten.append(clip)
                    continue
                raise FilmError(
                    "RIPPLE_DURATION_UNKNOWN",
                    f"片段 {cid} 的时长未知，无法判断它与波纹删除区间的关系",
                    422,
                )

            if end <= cut_start + eps:
                rewritten.append(clip)
                continue

            if at >= cut_end - eps:
                clip["attrs"]["at"] = _fmt(max(0.0, at - duration))
                shifted_ids.append(cid)
                rewritten.append(clip)
                continue

            if clip.get("tag") == "gap":
                left_duration = max(0.0, min(end, cut_start) - at)
                right_duration = max(0.0, end - max(at, cut_end))
                if left_duration > eps:
                    left = copy.deepcopy(clip)
                    left["attrs"]["data-gap-duration"] = _fmt(left_duration)
                    rewritten.append(left)
                if right_duration > eps:
                    right = copy.deepcopy(clip)
                    right["attrs"]["data-gap-duration"] = _fmt(right_duration)
                    right["attrs"]["at"] = _fmt(cut_start)
                    if left_duration > eps:
                        new_id = requested_split_ids.get(cid, "")
                        if not new_id:
                            token = hashlib.sha1(
                                f"{cid}|{cut_start:.9f}|{cut_end:.9f}|{time.time_ns()}".encode("utf-8")
                            ).hexdigest()[:10]
                            new_id = f"{cid}-ripple-{token}"
                        if not re.fullmatch(r"[A-Za-z0-9_-]{1,72}", new_id) or new_id in used_ids:
                            raise FilmError("DUPLICATE_CLIP_ID", f"波纹删除生成了无效或重复 ID：{new_id}", 409)
                        used_ids.add(new_id)
                        split_ids[cid] = new_id
                        right["id"] = new_id
                        right["attrs"]["id"] = new_id
                    rewritten.append(right)
                continue

            source_in, source_out = _source_range(str(attrs.get("src") or ""))
            if source_out is None:
                raise FilmError("RIPPLE_DURATION_UNKNOWN", f"片段 {cid} 缺少明确的源出点", 422)
            speed = (
                _number(attrs.get("speed", 1), "speed", 0.25, 4)
                if clip["tag"] in {"video", "audio"} else 1.0
            )
            left_duration = max(0.0, min(end, cut_start) - at)
            right_duration = max(0.0, end - max(at, cut_end))
            original_link = attrs.get("data-link")

            if left_duration <= eps and right_duration <= eps:
                if affected_links is not None and original_link:
                    affected_links.add(str(original_link))
                removed_ids.append(cid)
                continue

            original_duration = end - at
            left_fade = None
            right_fade = None
            if left_duration > eps:
                left_fade, _ = _split_fade(attrs.get("fade"), original_duration, cut_start - at)
            if right_duration > eps:
                _, right_fade = _split_fade(attrs.get("fade"), original_duration, cut_end - at)

            if left_duration > eps:
                left = copy.deepcopy(clip)
                left_source_out = min(source_out, source_in + left_duration * speed)
                if left_source_out <= source_in + eps:
                    raise FilmError("RIPPLE_RANGE_INVALID", f"片段 {cid} 的左侧源区间无效", 422)
                left["attrs"]["src"] = _with_source_range(str(left["attrs"]["src"]), source_in, left_source_out)
                _slice_volume_envelope(left["attrs"], 0.0, left_duration)
                _slice_film_keyframes(left["attrs"], 0.0, left_duration)
                _store_fade(left["attrs"], left_fade)
                rewritten.append(left)

            if right_duration > eps:
                right = copy.deepcopy(clip)
                right_source_in = max(source_in, min(source_out, source_in + (cut_end - at) * speed))
                if right_source_in >= source_out - eps:
                    raise FilmError("RIPPLE_RANGE_INVALID", f"片段 {cid} 的右侧源区间无效", 422)
                right["attrs"]["src"] = _with_source_range(str(right["attrs"]["src"]), right_source_in, source_out)
                right["attrs"]["at"] = _fmt(cut_start)
                _slice_volume_envelope(right["attrs"], cut_end - at, clip_duration(clip))
                _slice_film_keyframes(right["attrs"], cut_end - at, original_duration)
                _store_fade(right["attrs"], right_fade)
                if left_duration > eps:
                    new_id = requested_split_ids.get(cid, "")
                    if not new_id:
                        token = hashlib.sha1(
                            f"{cid}|{cut_start:.9f}|{cut_end:.9f}|{time.time_ns()}".encode("utf-8")
                        ).hexdigest()[:10]
                        new_id = _safe_id(f"{cid}-ripple-{token}", "clip")
                    if not re.fullmatch(r"[A-Za-z0-9_-]{1,72}", new_id) or new_id in used_ids:
                        raise FilmError("DUPLICATE_CLIP_ID", f"波纹删除生成了无效或重复 ID：{new_id}", 409)
                    used_ids.add(new_id)
                    split_ids[cid] = new_id
                    right["id"] = new_id
                    right["attrs"]["id"] = new_id
                    if original_link:
                        if affected_links is not None:
                            affected_links.add(str(original_link))
                        if split_link_halves is not None and split_event_key is not None:
                            _record_split_link_half(
                                split_link_halves, split_event_key, cid, new_id, original_link,
                            )
                else:
                    # If only the right part survives, preserve its stable original ID.
                    right["id"] = cid
                    right["attrs"]["id"] = cid
                rewritten.append(right)

        track["clips"] = rewritten

    if set(requested_split_ids) - set(split_ids):
        raise FilmError("INVALID_SPLIT_IDS", "split_ids 包含本次操作没有拆分的片段", 422)
    return {
        "split_ids": split_ids,
        "removed_clip_ids": removed_ids,
        "shifted_clip_ids": shifted_ids,
        "start": _fmt(cut_start),
        "end": _fmt(cut_end),
    }


def _slide_trim(doc: dict, clip_id: str, delta: Any) -> dict:
    """Move one clip within a same-source three-clip run while keeping outer timeline bounds fixed."""
    track, middle = _find_clip(doc, clip_id)
    _ensure_unlocked(track, middle)
    if middle["tag"] not in {"video", "audio"}:
        raise FilmError("SLIDE_MEDIA_UNSUPPORTED", "滑移式修剪只支持视频/音频片段", 422)

    ordered = sorted(track["clips"], key=lambda item: _number(item["attrs"].get("at", 0), "at", 0))
    index = next((i for i, item in enumerate(ordered) if item["id"] == clip_id), -1)
    if index <= 0 or index >= len(ordered) - 1:
        raise FilmError("SLIDE_NEIGHBOURS_REQUIRED", "滑移式修剪要求所选片段左右都有相邻片段", 422)
    left, right = ordered[index - 1], ordered[index + 1]
    _ensure_unlocked(track, left)
    _ensure_unlocked(track, right)
    if left["tag"] != middle["tag"] or right["tag"] != middle["tag"]:
        raise FilmError("SLIDE_MEDIA_MISMATCH", "滑移式修剪要求三段使用相同的视频/音频类型", 422)
    left_duration, middle_duration, right_duration = map(clip_duration, (left, middle, right))
    left_end, middle_end = clip_end(left), clip_end(middle)
    middle_at = _number(middle["attrs"].get("at", 0), "at", 0)
    right_at = _number(right["attrs"].get("at", 0), "at", 0)
    if any(value is None for value in (left_duration, middle_duration, right_duration, left_end, middle_end)):
        raise FilmError("SOURCE_RANGE_REQUIRED", "滑移式修剪要求三段均有明确源时间区间", 422)
    if abs(left_end - middle_at) > 0.001 or abs(middle_end - right_at) > 0.001:
        raise FilmError("SLIDE_NOT_ADJACENT", "滑移式修剪要求三段在时间线上连续相邻", 422)

    attrs = [item["attrs"] for item in (left, middle, right)]
    if any(item.get("fade") for item in attrs):
        raise FilmError("SLIDE_FADE_BOUNDARY", "含淡入淡出属性的片段暂不支持滑移式修剪；请先移除淡化", 422)
    srcs = [str(item.get("src") or "") for item in attrs]
    ranges = [_source_range(src) for src in srcs]
    if any(out is None for _, out in ranges):
        raise FilmError("SOURCE_RANGE_REQUIRED", "滑移式修剪要求三段均有明确源入点和源出点", 422)
    bases = [re.sub(r"#t=[^#]*$", "", src) for src in srcs]
    if len(set(bases)) != 1 or abs(ranges[0][1] - ranges[1][0]) > 0.001 or abs(ranges[1][1] - ranges[2][0]) > 0.001:
        raise FilmError("SLIDE_SOURCE_DISCONTINUITY", "为避免素材越界，滑移式修剪当前只支持同源连续的三段素材", 422)

    speeds = [
        _number(item.get("speed", 1), "speed", 0.25, 4) if clip["tag"] in {"video", "audio"} else 1.0
        for item, clip in zip(attrs, (left, middle, right))
    ]
    if max(speeds) - min(speeds) > 1e-7:
        raise FilmError("SLIDE_SPEED_MISMATCH", "滑移式修剪要求三段播放速度一致", 422)
    speed = speeds[0]
    amount = _number(delta, "slide delta")
    if abs(amount) < 0.001:
        raise FilmError("INVALID_SLIDE_DELTA", "滑移式修剪位移必须至少为 0.001 秒", 422)
    negative_limit = min(left_duration, middle_duration)
    positive_limit = min(middle_duration, right_duration)
    if amount <= -negative_limit + 0.001 or amount >= positive_limit - 0.001:
        raise FilmError("SLIDE_EMPTY_CLIP", "滑移式修剪会令相邻片段剩余时长不足 0.001 秒", 422)

    left_in, left_out = ranges[0]
    middle_in, middle_out = ranges[1]
    right_in, right_out = ranges[2]
    new_left_out = left_out + amount * speed
    new_right_in = right_in + amount * speed
    if new_left_out <= left_in + 0.001 or new_left_out >= middle_out - 0.001:
        raise FilmError("SLIDE_LEFT_SOURCE_RANGE", "滑移后左邻片段源区间无效或超出中间片段可用素材", 422)
    if new_right_in < middle_in or new_right_in >= right_out - 0.001:
        raise FilmError("SLIDE_RIGHT_SOURCE_RANGE", "滑移后右邻片段源区间无效或超出中间片段可用素材", 422)

    attrs[0]["src"] = _with_source_range(srcs[0], left_in, new_left_out)
    attrs[1]["at"] = _fmt(middle_at + amount)
    attrs[2]["src"] = _with_source_range(srcs[2], new_right_in, right_out)
    attrs[2]["at"] = _fmt(right_at + amount)

    if attrs[0].get("volume_envelope"):
        _slice_volume_envelope(attrs[0], 0.0, left_duration + amount)
    if attrs[2].get("volume_envelope"):
        if amount > 0:
            _slice_volume_envelope(attrs[2], amount, right_duration)
        else:
            extension = -amount
            right_copy = {"volume_envelope": attrs[2]["volume_envelope"]}
            _slice_volume_envelope(right_copy, 0.0, right_duration)
            points = _parse_volume_envelope(right_copy["volume_envelope"])
            extended = [{"t": 0.0, "v": points[0]["v"]}]
            extended.extend({"t": point["t"] + extension, "v": point["v"]} for point in points)
            attrs[2]["volume_envelope"] = _normalize_volume_envelope(extended)
    _slice_film_keyframes(attrs[0], 0.0, left_duration + amount)
    _slice_film_keyframes(attrs[2], 0.0, right_duration - amount)
    return {"clip": clip_id, "left_clip": left["id"], "right_clip": right["id"], "delta": _fmt(amount)}


def _roll_trim(doc: dict, left_id: str, right_id: str, delta: Any) -> dict:
    """Move an existing split cut without changing the two clips' combined duration."""
    left_track, left = _find_clip(doc, left_id)
    right_track, right = _find_clip(doc, right_id)
    if left_track["id"] != right_track["id"]:
        raise FilmError("ROLL_TRACK_MISMATCH", "滚动修剪要求两个片段在同一轨道", 422)
    _ensure_unlocked(left_track, left)
    _ensure_unlocked(right_track, right)
    if left_id == right_id or left["tag"] != right["tag"]:
        raise FilmError("ROLL_INCOMPATIBLE_CLIPS", "滚动修剪要求两个不同且类型一致的片段", 422)
    left_duration, right_duration = clip_duration(left), clip_duration(right)
    left_end = clip_end(left)
    right_at = _number(right.get("attrs", {}).get("at", 0), "at", 0)
    if left_duration is None or right_duration is None or left_end is None:
        raise FilmError("SOURCE_RANGE_REQUIRED", "滚动修剪要求两个片段都有明确源区间", 422)
    if abs(left_end - right_at) > 0.001:
        raise FilmError("ROLL_NOT_ADJACENT", "滚动修剪要求两个片段在时间线上相邻", 422)

    left_attrs, right_attrs = left.get("attrs") or {}, right.get("attrs") or {}
    if left_attrs.get("fade") or right_attrs.get("fade"):
        raise FilmError("ROLL_FADE_BOUNDARY", "含淡入淡出属性的切口暂不支持滚动修剪；请先移除淡化", 422)
    left_src, right_src = str(left_attrs.get("src") or ""), str(right_attrs.get("src") or "")
    left_in, left_out = _source_range(left_src)
    right_in, right_out = _source_range(right_src)
    if left_out is None or right_out is None:
        raise FilmError("SOURCE_RANGE_REQUIRED", "滚动修剪要求左右片段具有明确源区间", 422)
    left_base = re.sub(r"#t=[^#]*$", "", left_src)
    right_base = re.sub(r"#t=[^#]*$", "", right_src)
    if left_base != right_base or abs(left_out - right_in) > 0.001:
        raise FilmError("ROLL_SOURCE_DISCONTINUITY", "为避免素材出界，滚动修剪当前只支持同源连续切口", 422)

    amount = _number(delta, "roll delta")
    if amount <= -left_duration + 0.001 or amount >= right_duration - 0.001:
        raise FilmError("ROLL_EMPTY_CLIP", "滚动修剪会令左段或右段时长不足 0.001 秒", 422)
    left_speed = _number(left_attrs.get("speed", 1), "left speed", 0.25, 4) if left["tag"] in {"video", "audio"} else 1.0
    right_speed = _number(right_attrs.get("speed", 1), "right speed", 0.25, 4) if right["tag"] in {"video", "audio"} else 1.0
    if abs(left_speed - right_speed) > 1e-7:
        raise FilmError("ROLL_SPEED_MISMATCH", "为保持同源连续，滚动修剪要求左右片段速度一致", 422)
    new_left_out = left_in + (left_duration + amount) * left_speed
    new_right_in = right_in + amount * right_speed
    if new_left_out <= left_in + 0.001 or new_right_in < 0 or new_right_in >= right_out - 0.001:
        raise FilmError("ROLL_SOURCE_RANGE_INVALID", "滚动修剪后的源区间无效", 422)
    left_attrs["src"] = _with_source_range(left_src, left_in, new_left_out)
    right_attrs["src"] = _with_source_range(right_src, new_right_in, right_out)
    right_attrs["at"] = _fmt(right_at + amount)

    if left_attrs.get("volume_envelope"):
        _slice_volume_envelope(left_attrs, 0.0, left_duration + amount)
    if right_attrs.get("volume_envelope"):
        if amount > 0:
            _slice_volume_envelope(right_attrs, amount, right_duration)
        elif amount < 0:
            extension = -amount
            right_copy = {"volume_envelope": right_attrs["volume_envelope"]}
            _slice_volume_envelope(right_copy, 0.0, right_duration)
            points = _parse_volume_envelope(right_copy["volume_envelope"])
            extended = [{"t": 0.0, "v": points[0]["v"]}]
            extended.extend({"t": point["t"] + extension, "v": point["v"]} for point in points)
            right_attrs["volume_envelope"] = _normalize_volume_envelope(extended)
    _slice_film_keyframes(left_attrs, 0.0, left_duration + amount)
    _slice_film_keyframes(right_attrs, 0.0, right_duration - amount)
    return {"clip": left_id, "other_clip": right_id, "delta": _fmt(amount)}


def _insert_ripple(
    doc: dict, track_id: str, raw_clip: Any, at_value: Any,
    split_link_halves: dict[tuple[str, str], list[tuple[str, str, str]]] | None = None,
    *,
    split_event_key: tuple[str, str] | None = None,
    affected_links: set[str] | None = None,
) -> dict:
    """Insert a clip and ripple the target track plus explicitly sync-locked tracks."""
    target = _find_track(doc, track_id)
    _ensure_unlocked(target)
    if not isinstance(raw_clip, dict) or raw_clip.get("tag") not in CLIP_TAGS or not isinstance(raw_clip.get("attrs"), dict):
        raise FilmError("INVALID_INSERT", "insert_ripple 需要带 tag、id 和 attrs 的 clip 对象", 422)
    clip_id = str(raw_clip.get("id") or "").strip()
    if not clip_id or any(clip_id == clip["id"] for track in doc["tracks"] for clip in track["clips"]):
        raise FilmError("DUPLICATE_CLIP_ID", "插入素材必须使用影片中未占用的片段 ID", 422)
    attrs = copy.deepcopy(raw_clip["attrs"])
    _reject_client_data_link(attrs, "insert_ripple")
    attrs["id"] = clip_id
    attrs["src"] = _validate_src_syntax(attrs.get("src"))
    at = _number(at_value, "insert at", 0)
    attrs["at"] = _fmt(at)
    source_in, source_out = _source_range(attrs["src"])
    if source_out is None:
        raise FilmError("INSERT_DURATION_UNKNOWN", "插入素材 src 必须使用 #t=in,out 指定源区间；当前时长未知", 422)
    if raw_clip["tag"] in {"img", "iframe"} and abs(source_in) > 0.001:
        raise FilmError("INVALID_SOURCE_RANGE", f"{raw_clip['tag']} 必须使用 #t=0,length 指定插入片段时长", 422)
    if "volume_envelope" in attrs:
        attrs["volume_envelope"] = _normalize_volume_envelope(attrs["volume_envelope"])
    new_clip = {"id": clip_id, "tag": raw_clip["tag"], "attrs": attrs}
    duration = clip_duration(new_clip)
    if duration is None or not math.isfinite(duration) or duration <= 0.001:
        raise FilmError("INSERT_DURATION_UNKNOWN", "插入编辑要求新素材具有明确且大于 0.001 秒的时间线时长", 422)
    if "fade" in attrs:
        attrs["fade"] = _normalize_fade(attrs["fade"], new_clip)

    affected = [track for track in doc["tracks"]
                if track["id"] == target["id"] or "sync-lock" in (track.get("attrs") or {})]
    eps = 1e-7
    # Reject the whole transaction before touching any of the candidate tracks.
    for track in affected:
        _ensure_unlocked(track)
        for existing in track.get("clips") or []:
            if "data-clip-locked" not in (existing.get("attrs") or {}):
                continue
            existing_at = _number(existing.get("attrs", {}).get("at", 0), "at", 0)
            existing_end = clip_end(existing)
            will_change = (
                existing_at >= at - eps if existing_end is None
                else existing_end > at + eps
            )
            if will_change:
                raise FilmError(
                    "CLIP_LOCKED",
                    f"插入编辑会移动或切分已锁定片段 {existing['id']}；整笔操作已拒绝",
                    409,
                )

    used_ids = {clip["id"] for track in doc["tracks"] for clip in track["clips"]}
    used_ids.add(clip_id)
    split_ids: dict[str, str] = {}
    shifted_ids: list[str] = []
    for track in affected:
        rewritten = []
        for clip in list(track.get("clips") or []):
            clip_attrs = clip.get("attrs") or {}
            start = _number(clip_attrs.get("at", 0), "at", 0)
            end = clip_end(clip)
            if end is None:
                if start >= at - eps:
                    clip_attrs["at"] = _fmt(start + duration)
                    shifted_ids.append(clip["id"])
                    rewritten.append(clip)
                    continue
                raise FilmError("INSERT_DURATION_UNKNOWN",
                                f"轨道 {track['id']} 的片段 {clip['id']} 时长未知，不能判断是否穿过插入点", 422)
            if end <= at + eps:
                rewritten.append(clip)
                continue
            if start >= at - eps:
                clip_attrs["at"] = _fmt(start + duration)
                shifted_ids.append(clip["id"])
                rewritten.append(clip)
                continue

            offset, old_duration = at - start, end - start
            if offset <= 0.001 or old_duration - offset <= 0.001:
                raise FilmError("INSERT_SPLIT_TOO_CLOSE", f"插入点过于接近片段 {clip['id']} 的边缘，无法安全切分", 422)
            left_fade, right_fade = _split_fade(clip_attrs.get("fade"), old_duration, offset)
            original_link = clip_attrs.get("data-link")
            original_src = str(clip_attrs.get("src") or "")
            source_in, source_out = _source_range(original_src)
            if source_out is None:
                raise FilmError("SOURCE_RANGE_REQUIRED", f"片段 {clip['id']} 缺少明确源区间，不能在插入点切分", 422)
            speed = _number(clip_attrs.get("speed", 1), "speed", 0.25, 4) if clip["tag"] in {"video", "audio"} else 1.0
            mid = source_in + offset * speed
            if mid <= source_in + 0.001 or mid >= source_out - 0.001:
                raise FilmError("INSERT_SOURCE_SPLIT_INVALID", f"片段 {clip['id']} 的源区间无法在插入点安全切分", 422)

            right = copy.deepcopy(clip)
            right_id = _safe_id(f"{clip['id']}-insert-{revision_of(f'{at:.6f}:{clip_id}')[:6]}", "clip")
            base_right_id, suffix = right_id, 2
            while right_id in used_ids:
                right_id = _safe_id(f"{base_right_id}-{suffix}", "clip")
                suffix += 1
            used_ids.add(right_id)
            right["id"] = right_id
            right_attrs = right["attrs"]
            right_attrs["id"] = right_id
            right_attrs["src"] = _with_source_range(original_src, mid, source_out)
            right_attrs["at"] = _fmt(at + duration)
            clip_attrs["src"] = _with_source_range(original_src, source_in, mid)
            if "volume_envelope" in clip_attrs:
                _slice_volume_envelope(clip_attrs, 0.0, offset)
                _slice_volume_envelope(right_attrs, offset, old_duration)
            _slice_film_keyframes(clip_attrs, 0.0, offset)
            _slice_film_keyframes(right_attrs, offset, old_duration)
            _store_fade(clip_attrs, left_fade)
            _store_fade(right_attrs, right_fade)
            split_ids[clip["id"]] = right_id
            if original_link:
                if affected_links is not None:
                    affected_links.add(str(original_link))
                if split_link_halves is not None and split_event_key is not None:
                    _record_split_link_half(
                        split_link_halves, split_event_key, clip["id"], right_id, original_link,
                    )
            rewritten.extend((clip, right))
            shifted_ids.append(right_id)
        track["clips"] = rewritten
    target["clips"].append(new_clip)
    return {"track_id": target["id"], "at": _fmt(at), "duration": _fmt(duration), "clip": new_clip,
            "split_ids": split_ids, "shifted_ids": shifted_ids, "affected_tracks": [t["id"] for t in affected]}


def _join_through_edit(
    doc: dict, left_id: str, right_id: str, affected_links: set[str] | None = None,
) -> dict:
    """Heal a split cut only when source, timing, and clip-level semantics are compatible."""
    left_track, left = _find_clip(doc, left_id)
    right_track, right = _find_clip(doc, right_id)
    if left_track["id"] != right_track["id"]:
        raise FilmError("JOIN_TRACK_MISMATCH", "愈合切口要求两个片段位于同一轨道", 422)
    _ensure_unlocked(left_track, left)
    _ensure_unlocked(right_track, right)
    if left_id == right_id or left["tag"] != right["tag"]:
        raise FilmError("JOIN_INCOMPATIBLE_CLIPS", "愈合切口要求两个不同且类型相同的片段", 422)
    left_duration, right_duration = clip_duration(left), clip_duration(right)
    left_end = clip_end(left)
    right_at = _number(right.get("attrs", {}).get("at", 0), "at", 0)
    if left_duration is None or right_duration is None or left_end is None:
        raise FilmError("SOURCE_RANGE_REQUIRED", "愈合切口要求两个片段都有明确源区间", 422)
    if abs(left_end - right_at) > 0.001:
        raise FilmError("JOIN_NOT_ADJACENT", "两个片段在时间线上不相邻，不能愈合切口", 422)
    left_attrs, right_attrs = left.get("attrs") or {}, right.get("attrs") or {}
    left_src, right_src = str(left_attrs.get("src") or ""), str(right_attrs.get("src") or "")
    if re.sub(r"#t=[^#]*$", "", left_src) != re.sub(r"#t=[^#]*$", "", right_src):
        raise FilmError("JOIN_SOURCE_MISMATCH", "两个片段引用不同素材，不能愈合切口", 422)
    left_in, left_out = _source_range(left_src)
    right_in, right_out = _source_range(right_src)
    if left_out is None or right_out is None or abs(left_out - right_in) > 0.001:
        raise FilmError("JOIN_SOURCE_DISCONTINUITY", "两个片段的源时间区间不连续，不能愈合切口", 422)
    if left.get("tag") in {"video", "audio"}:
        left_speed = _number(left_attrs.get("speed", 1), "speed", 0.25, 4)
        right_speed = _number(right_attrs.get("speed", 1), "speed", 0.25, 4)
        if abs(left_speed - right_speed) > 1e-7:
            raise FilmError("JOIN_SPEED_MISMATCH", "两个片段速度不同，不能无损愈合", 422)
    if left_attrs.get("fade") or right_attrs.get("fade"):
        raise FilmError("JOIN_FADE_BOUNDARY", "含淡入淡出边界的片段不能自动愈合；请先移除淡化再操作", 422)

    # Linking is group state: joining clips with different link membership would
    # either silently drop or silently merge a group, so reject it fail-closed.
    left_link = left_attrs.get("data-link")
    right_link = right_attrs.get("data-link")
    if left_link != right_link:
        raise FilmError("JOIN_ATTRIBUTE_MISMATCH", "片段属性 data-link 不一致，不能无损保持链接关系", 422)

    # Every non-temporal attribute must match, except the clip-relative volume
    # envelope, which is merged explicitly below.
    ignored = {"id", "src", "at", "volume_envelope"}
    for key in (set(left_attrs) | set(right_attrs)) - ignored:
        if left_attrs.get(key) != right_attrs.get(key):
            raise FilmError("JOIN_ATTRIBUTE_MISMATCH", f"片段属性 {key} 不一致，不能无损愈合", 422)

    left_envelope = _parse_volume_envelope(left_attrs["volume_envelope"]) if left_attrs.get("volume_envelope") else []
    right_envelope = _parse_volume_envelope(right_attrs["volume_envelope"]) if right_attrs.get("volume_envelope") else []
    if left_envelope or right_envelope:
        if not left_envelope:
            left_envelope = [{"t": 0.0, "v": 1.0}, {"t": left_duration, "v": 1.0}]
        else:
            left_copy = {"volume_envelope": json.dumps(left_envelope, separators=(",", ":"))}
            _slice_volume_envelope(left_copy, 0.0, left_duration)
            left_envelope = _parse_volume_envelope(left_copy["volume_envelope"])
        if not right_envelope:
            right_envelope = [{"t": 0.0, "v": 1.0}, {"t": right_duration, "v": 1.0}]
        else:
            right_copy = {"volume_envelope": json.dumps(right_envelope, separators=(",", ":"))}
            _slice_volume_envelope(right_copy, 0.0, right_duration)
            right_envelope = _parse_volume_envelope(right_copy["volume_envelope"])
        if abs(left_envelope[-1]["v"] - right_envelope[0]["v"]) > 0.005:
            raise FilmError("JOIN_ENVELOPE_DISCONTINUITY", "两个片段音量包络在切口处不连续，不能无损愈合", 422)
        merged = list(left_envelope)
        merged.extend({"t": point["t"] + left_duration, "v": point["v"]} for point in right_envelope[1:])
        left_attrs["volume_envelope"] = _normalize_volume_envelope(merged)

    left_attrs["src"] = _with_source_range(left_src, left_in, right_out)
    if affected_links is not None and left_link:
        affected_links.add(str(left_link))
    left_track["clips"].remove(right)
    return {"clip": left_id, "joined_clip": right_id, "duration": _fmt(left_duration + right_duration)}


_OVERRIDE_STYLE_MAP = {
    "color": "color", "backgroundColor": "background-color", "fontSize": "font-size",
    "fontWeight": "font-weight", "textAlign": "text-align", "lineHeight": "line-height",
    "letterSpacing": "letter-spacing", "left": "left", "top": "top", "width": "width",
    "height": "height", "position": "position", "opacity": "opacity", "transform": "transform",
    "borderRadius": "border-radius", "rotate": "rotate",
}


def _normalize_element_override(selector: Any, text_value: Any = None,
                                text_supplied: bool = False,
                                style_value: Any = None) -> dict:
    if not isinstance(selector, str) or not selector.strip() or len(selector) > 500:
        raise FilmError("INVALID_ELEMENT_SELECTOR", "画布元素必须提供 1–500 字符的 CSS selector", 422)
    selector = selector.strip()
    if any(ord(char) < 32 for char in selector):
        raise FilmError("INVALID_ELEMENT_SELECTOR", "CSS selector 不能包含控制字符", 422)
    if text_supplied and (not isinstance(text_value, str) or len(text_value) > 4000):
        raise FilmError("INVALID_ELEMENT_TEXT", "画布元素文本必须是字符串且不超过 4000 字符", 422)
    if style_value is None:
        style_value = {}
    if not isinstance(style_value, dict) or len(style_value) > len(_OVERRIDE_STYLE_MAP):
        raise FilmError("INVALID_ELEMENT_STYLE", "画布元素 style 必须是受支持属性组成的对象", 422)
    style = {}
    for key, raw_value in style_value.items():
        if key not in _OVERRIDE_STYLE_MAP:
            raise FilmError("ELEMENT_STYLE_NOT_ALLOWED", f"不允许修改画布 CSS 属性：{key}", 422)
        if not isinstance(raw_value, str) or len(raw_value) > 120:
            raise FilmError("INVALID_ELEMENT_STYLE", f"画布 CSS 属性 {key} 必须是字符串且不超过 120 字符", 422)
        value = raw_value.strip()
        if not value or re.search(r"[{};]", value) or re.search(r"url\s*\(|expression\s*\(|javascript:|@import", value, re.I):
            raise FilmError("UNSAFE_ELEMENT_STYLE", f"画布 CSS 属性 {key} 包含不允许的值", 422)
        if key in {"left", "top", "width", "height", "fontSize", "letterSpacing", "lineHeight", "borderRadius"}:
            length_match = re.fullmatch(
                r"(-?(?:\d+(?:\.\d+)?|\.\d+))(px|%|em|rem|vh|vw)?", value
            )
            if not length_match:
                raise FilmError("INVALID_ELEMENT_STYLE", f"画布 CSS 属性 {key} 需要有效长度值", 422)
            magnitude = float(length_match.group(1))
            if not math.isfinite(magnitude):
                raise FilmError("INVALID_ELEMENT_STYLE", f"画布 CSS 属性 {key} 必须是有限数字", 422)
            if key in {"width", "height"} and not 0 < magnitude <= 10000:
                raise FilmError("INVALID_ELEMENT_STYLE", f"画布 CSS 属性 {key} 必须在 0 到 10000 之间", 422)
            if key == "fontSize" and not 0 < magnitude <= 1000:
                raise FilmError("INVALID_ELEMENT_STYLE", "画布字号必须在 0 到 1000 之间", 422)
            if key in {"left", "top"} and abs(magnitude) > 100000:
                raise FilmError("INVALID_ELEMENT_STYLE", f"画布 CSS 属性 {key} 超出可编辑范围", 422)
            if key == "letterSpacing" and abs(magnitude) > 1000:
                raise FilmError("INVALID_ELEMENT_STYLE", "字间距超出可编辑范围", 422)
            if key == "lineHeight" and magnitude <= 0:
                raise FilmError("INVALID_ELEMENT_STYLE", "行高必须大于 0", 422)
        elif key == "opacity":
            number = _number(value, "opacity", 0, 1)
            value = _fmt(number)
        elif key == "position" and value not in {"static", "relative", "absolute", "fixed", "sticky"}:
            raise FilmError("INVALID_ELEMENT_STYLE", "position 不是受支持的定位值", 422)
        elif key == "fontWeight" and not re.fullmatch(r"(?:normal|bold|bolder|lighter|[1-9]00)", value):
            raise FilmError("INVALID_ELEMENT_STYLE", "fontWeight 不是受支持的字重值", 422)
        elif key == "textAlign" and value not in {"left", "right", "center", "justify", "start", "end"}:
            raise FilmError("INVALID_ELEMENT_STYLE", "textAlign 不是受支持的对齐值", 422)
        elif key == "rotate" and not re.fullmatch(r"-?(?:\d+(?:\.\d+)?|\.\d+)(?:deg|rad|turn)", value):
            raise FilmError("INVALID_ELEMENT_STYLE", "rotate 必须使用 deg、rad 或 turn 单位", 422)
        elif key == "transform" and not re.fullmatch(
                r"(?:none|translate(?:X|Y)?\([-+\d.%a-zA-Z, ]+\)|scale(?:X|Y)?\([\d., -]+\)|rotate\([-+\d.]+deg\))",
                value):
            raise FilmError("INVALID_ELEMENT_STYLE", "transform 不是受支持的安全变换值", 422)
        elif key in {"color", "backgroundColor"} and not re.fullmatch(
                r"(?:#[0-9a-fA-F]{3,8}|rgba?\([\d.,%\s]+\)|hsla?\([\d.,%\s]+\)|[a-zA-Z]{1,24})",
                value):
            raise FilmError("INVALID_ELEMENT_STYLE", f"{key} 不是受支持的颜色值", 422)
        style[key] = value
    if not text_supplied and not style:
        raise FilmError("EMPTY_ELEMENT_EDIT", "画布元素修改必须包含文本或至少一个样式属性", 422)
    result = {"selector": selector}
    if text_supplied:
        result["text"] = text_value
    if style:
        result["style"] = style
    return result


def _apply_element_set(doc: dict, op: dict) -> dict:
    track, clip = _find_clip(doc, str(op.get("clip") or ""))
    _ensure_unlocked(track, clip)
    if clip.get("tag") != "iframe":
        raise FilmError("ELEMENT_EDIT_REQUIRES_HTML", "画布元素修改只支持 HTML 镜头 iframe 片段", 422)
    text_supplied = "text" in op
    override = _normalize_element_override(
        op.get("selector"), op.get("text"), text_supplied, op.get("style")
    )
    attrs = clip["attrs"]
    raw = attrs.get("overrides")
    try:
        current = json.loads(raw) if isinstance(raw, str) and raw.strip() else raw
    except json.JSONDecodeError as exc:
        raise FilmError("INVALID_OVERRIDES", "当前 overrides 不是有效 JSON；未写入画布修改", 422) from exc
    if current is None or current == "":
        current = []
    if not isinstance(current, list):
        raise FilmError("INVALID_OVERRIDES", "当前 overrides 必须是数组；未写入画布修改", 422)
    entries = [dict(item) if isinstance(item, dict) else item for item in current]
    match = next((item for item in entries
                  if isinstance(item, dict) and item.get("selector") == override["selector"]), None)
    if match is None:
        if len(current) >= 500:
            raise FilmError("OVERRIDE_LIMIT", "单个镜头最多保存 500 项 overrides", 422)
        entries.append(override)
    else:
        if "text" in override:
            match["text"] = override["text"]
        match["style"] = {**(match.get("style") if isinstance(match.get("style"), dict) else {}),
                          **override.get("style", {})}
    # Keep other legacy override records intact. The browser runtime only applies
    # the selector-based subset it understands, so this edit cannot flatten them.
    attrs["overrides"] = json.dumps(entries, ensure_ascii=False, separators=(",", ":"))
    normalized = {"op": "element_set", "clip": clip["id"], **override}
    return normalized


def _shift_volume_envelope_for_extension(attrs: dict, extension: float) -> None:
    """Keep clip-relative gain points attached to their original source frames."""
    if "volume_envelope" not in attrs:
        return
    points = _parse_volume_envelope(attrs["volume_envelope"])
    if not points:
        attrs.pop("volume_envelope", None)
        return
    for point in points:
        point["t"] = float(_fmt(float(point["t"]) + extension))
    attrs["volume_envelope"] = _normalize_volume_envelope(points)


def _shift_film_keyframes_for_extension(attrs: dict, extension: float) -> None:
    """Move clip-relative keyframes later when a left trim reveals earlier source frames."""
    raw = attrs.get("data-film-keyframes")
    if raw is None:
        return
    try:
        channels = json.loads(raw) if isinstance(raw, str) else copy.deepcopy(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        raise FilmError("INVALID_FILM_KEYFRAMES", "视觉关键帧 JSON 无效，不能随源区间扩展移动", 422) from exc
    if not isinstance(channels, list):
        raise FilmError("INVALID_FILM_KEYFRAMES", "视觉关键帧必须是 JSON 数组", 422)
    for channel in channels:
        if not isinstance(channel, dict) or not isinstance(channel.get("keyframes"), list):
            raise FilmError("INVALID_FILM_KEYFRAMES", "视觉关键帧通道结构无效，不能随源区间扩展移动", 422)
        for point in channel["keyframes"]:
            if not isinstance(point, dict) or "at" not in point:
                raise FilmError("INVALID_FILM_KEYFRAMES", "视觉关键帧缺少 at 时间，不能随源区间扩展移动", 422)
            try:
                point["at"] = float(_fmt(float(point["at"]) + extension))
            except (TypeError, ValueError):
                raise FilmError("INVALID_FILM_KEYFRAMES", "视觉关键帧时间无效，不能随源区间扩展移动", 422) from None
    attrs["data-film-keyframes"] = json.dumps(channels, ensure_ascii=False, separators=(",", ":"))


def _link_clip_targets(
    doc: dict, op: dict, *, minimum: int,
) -> list[tuple[dict, dict]]:
    raw = op.get("clips")
    if not isinstance(raw, list) or len(raw) < minimum:
        raise FilmError("INVALID_LINK_TARGETS", f"link/unlink 需要至少 {minimum} 个片段 ID", 422)
    ids: list[str] = []
    seen: set[str] = set()
    for value in raw:
        if not isinstance(value, str) or not value:
            raise FilmError("INVALID_LINK_TARGETS", "link/unlink 的片段 ID 必须是非空字符串", 422)
        if value in seen:
            raise FilmError("DUPLICATE_LINK_TARGET", f"link/unlink 包含重复片段 ID：{value}", 422)
        seen.add(value)
        ids.append(value)
    picked = [_find_clip(doc, clip_id) for clip_id in ids]
    for track, clip in picked:
        _ensure_unlocked(track, clip)
    return picked


def _reject_client_data_link(attrs: dict, operation: str) -> None:
    """Require all link-group membership changes to go through the link operation."""
    if "data-link" in attrs:
        raise FilmError(
            "LINK_ID_ASSIGNMENT_REQUIRES_LINK_OPERATION",
            f"{operation} 不允许直接指定 data-link；请使用独立的 link 操作管理链接组",
            422,
        )


_LINK_ID_MAX_LENGTH = 128


def _fit_link_id(base: str, suffix: str = "") -> str:
    """Keep generated data-link IDs valid and within the 128-character contract."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", str(base)) or "link"
    max_base = _LINK_ID_MAX_LENGTH - len(suffix)
    trimmed = cleaned[:max_base] if max_base > 0 else ""
    return trimmed + suffix


def _used_link_ids(doc: dict) -> set[str]:
    return {
        str((clip.get("attrs") or {}).get("data-link"))
        for track in doc["tracks"] for clip in track.get("clips") or []
        if (clip.get("attrs") or {}).get("data-link")
    }


def _fresh_link_id(doc: dict, base: str) -> str:
    used = _used_link_ids(doc)
    candidate = _fit_link_id(base)
    if candidate not in used:
        return candidate
    suffix = 2
    while True:
        candidate = _fit_link_id(base, f"-{suffix}")
        if candidate not in used:
            return candidate
        suffix += 1


def _allocate_split_link_id(taken: set[str], base: str) -> str:
    candidate = _fit_link_id(base, "-b")
    suffix = 2
    while candidate in taken:
        candidate = _fit_link_id(base, f"-b-{suffix}")
        suffix += 1
    taken.add(candidate)
    return candidate


def _record_split_link_half(
    events: dict[tuple[str, str], list[tuple[str, str, str]]] | None,
    event_key: tuple[str, str],
    source_clip_id: str,
    right_clip_id: str,
    original_link: Any,
) -> None:
    if events is None or not original_link:
        return
    events.setdefault(event_key, []).append((source_clip_id, right_clip_id, str(original_link)))


def _relink_split_right_halves(
    doc: dict,
    split_events: dict[tuple[str, str], list[tuple[str, str, str]]] | None,
) -> None:
    """Relink right halves per split event using the source group's current membership."""
    if not split_events:
        return
    by_id: dict[str, tuple[dict, dict]] = {}
    for track in doc["tracks"]:
        for clip in track.get("clips") or []:
            by_id[clip["id"]] = (track, clip)
    taken = _used_link_ids(doc)
    for entries in split_events.values():
        subgroups: dict[str | None, list[tuple[dict, dict]]] = {}
        for source_id, right_id, parent_at_split in entries:
            found = by_id.get(right_id)
            if found is None:
                continue
            current_link = (found[1].get("attrs") or {}).get("data-link")
            if current_link is None or str(current_link) != parent_at_split:
                continue
            source_found = by_id.get(source_id)
            if source_found is None:
                parent_link = parent_at_split
            else:
                source_link = (source_found[1].get("attrs") or {}).get("data-link")
                parent_link = None if source_link is None else str(source_link)
            subgroups.setdefault(parent_link, []).append(found)
        for parent_link, live in subgroups.items():
            unique_live: list[tuple[dict, dict]] = []
            seen: set[str] = set()
            for track, clip in live:
                if clip["id"] in seen:
                    continue
                seen.add(clip["id"])
                unique_live.append((track, clip))
            if not unique_live:
                continue
            for track, clip in unique_live:
                _ensure_unlocked(track, clip)
            if parent_link is None:
                for _track, clip in unique_live:
                    clip["attrs"].pop("data-link", None)
                continue
            if len(unique_live) >= 2:
                new_link = _allocate_split_link_id(taken, parent_link)
                for _track, clip in unique_live:
                    clip["attrs"]["data-link"] = new_link
            else:
                _track, clip = unique_live[0]
                clip["attrs"].pop("data-link", None)


def _prune_orphan_links(doc: dict, affected_links: set[str] | None = None) -> list[str]:
    """Remove data-link from singleton groups touched by this transaction; fail closed on locked targets."""
    groups: dict[str, list[tuple[dict, dict]]] = {}
    for track in doc["tracks"]:
        for clip in track.get("clips") or []:
            link = (clip.get("attrs") or {}).get("data-link")
            if link is None:
                continue
            link_key = str(link)
            if affected_links is not None and link_key not in affected_links:
                continue
            groups.setdefault(link_key, []).append((track, clip))
    cleared: list[str] = []
    for members in groups.values():
        if len(members) >= 2:
            continue
        track, clip = members[0]
        _ensure_unlocked(track, clip)
        clip["attrs"].pop("data-link", None)
        cleared.append(clip["id"])
    return cleared


def apply_ops(
    doc: dict, ops: list[dict], *, allow_source_extension: bool = False,
) -> tuple[dict, list[dict]]:
    if not isinstance(ops, list) or not ops or len(ops) > MAX_OPERATIONS:
        raise FilmError("INVALID_OPERATIONS", f"ops 必须是 1–{MAX_OPERATIONS} 项的数组")
    out = copy.deepcopy(doc)
    normalized = []
    split_link_halves: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
    affected_links: set[str] = set()
    out.setdefault("markers", [])
    for index, op in enumerate(ops):
        if not isinstance(op, dict):
            raise FilmError("INVALID_OPERATION", f"第 {index + 1} 项操作不是对象")
        kind = op.get("op")
        if kind == "marker_add":
            marker = _normalize_film_markers([{
                "id": op.get("id"), "at": op.get("at"), "label": op.get("label")
            }])[0]
            if any(existing["id"] == marker["id"] for existing in out["markers"]):
                raise FilmError("DUPLICATE_FILM_MARKER_ID", f"影片标记 ID 已存在：{marker['id']}", 409)
            out["markers"] = _normalize_film_markers([*out["markers"], marker])
            normalized.append({"op": "marker_add", **marker})
        elif kind == "marker_set":
            marker_id = str(op.get("id") or "")
            marker_index = next((i for i, item in enumerate(out["markers"]) if item["id"] == marker_id), None)
            if marker_index is None:
                raise FilmError("FILM_MARKER_NOT_FOUND", f"影片标记不存在或已被删除：{marker_id}", 409)
            if "at" not in op and "label" not in op:
                raise FilmError("INVALID_FILM_MARKER_EDIT", "marker_set 必须至少修改 at 或 label", 422)
            changed = dict(out["markers"][marker_index])
            if "at" in op:
                changed["at"] = op["at"]
            if "label" in op:
                changed["label"] = op["label"]
            replacement = _normalize_film_markers([changed])[0]
            out["markers"][marker_index] = replacement
            out["markers"] = _normalize_film_markers(out["markers"])
            normalized.append({"op": "marker_set", **replacement})
        elif kind == "marker_remove":
            marker_id = str(op.get("id") or "")
            marker_index = next((i for i, item in enumerate(out["markers"]) if item["id"] == marker_id), None)
            if marker_index is None:
                raise FilmError("FILM_MARKER_NOT_FOUND", f"影片标记不存在或已被删除：{marker_id}", 409)
            out["markers"].pop(marker_index)
            normalized.append({"op": "marker_remove", "id": marker_id})
        elif kind == "clip_lock":
            track, clip = _find_clip(out, str(op.get("clip") or ""))
            _ensure_unlocked(track)
            locked = op.get("locked")
            if not isinstance(locked, bool):
                raise FilmError("INVALID_CLIP_LOCK", "clip_lock.locked 必须是布尔值", 422)
            if locked:
                clip["attrs"]["data-clip-locked"] = ""
            else:
                clip["attrs"].pop("data-clip-locked", None)
            normalized.append({"op": "clip_lock", "clip": clip["id"], "locked": locked})
        elif kind == "link":
            picked = _link_clip_targets(out, op, minimum=2)
            selected_ids = {clip["id"] for _track, clip in picked}
            existing_links = sorted({
                str(clip["attrs"]["data-link"])
                for _track, clip in picked
                if clip["attrs"].get("data-link")
            })
            affected: list[tuple[dict, dict]] = []
            for track in out["tracks"]:
                for clip in track.get("clips") or []:
                    link = (clip.get("attrs") or {}).get("data-link")
                    if clip["id"] in selected_ids or (link and str(link) in existing_links):
                        affected.append((track, clip))
            for track, clip in affected:
                _ensure_unlocked(track, clip)
            if existing_links:
                link = existing_links[0]
            else:
                link = _fresh_link_id(out, affected[0][1]["id"])
            for _track, clip in affected:
                clip["attrs"]["data-link"] = link
            affected_links.update(existing_links)
            affected_links.add(link)
            ids = [clip["id"] for _track, clip in affected]
            normalized.append({"op": "link", "clips": ids, "link": link})
        elif kind == "unlink":
            picked = _link_clip_targets(out, op, minimum=1)
            ids = [clip["id"] for _track, clip in picked]
            for _track, clip in picked:
                previous_link = (clip.get("attrs") or {}).get("data-link")
                if previous_link:
                    affected_links.add(str(previous_link))
                clip["attrs"].pop("data-link", None)
            normalized.append({"op": "unlink", "clips": ids})
        elif kind == "element_set":
            normalized.append(_apply_element_set(out, op))
        elif kind == "set":
            track, clip = _find_clip(out, str(op.get("clip") or ""))
            _ensure_unlocked(track, clip)
            field = str(op.get("field") or "")
            if clip.get("tag") == "gap" and field not in {"at", "title"}:
                raise FilmError("FIELD_NOT_SUPPORTED", "gap 只允许修改时间位置或标题", 422)
            if field not in SETTABLE_FIELDS:
                raise FilmError("FIELD_NOT_ALLOWED", f"Studio 不允许修改字段：{field}")
            value, attrs = op.get("value"), clip["attrs"]
            if field == "at":
                value = _fmt(_number(value, "at", 0))
            elif field == "src":
                value = _validate_src_syntax(value)
                src_in, src_out = _source_range(value)
                if src_out is None:
                    raise FilmError("INVALID_SOURCE_RANGE", "所有片段 src 必须使用 #t=in,out 指定明确源区间")
                if clip["tag"] in {"img", "iframe"} and abs(src_in) > 0.001:
                    raise FilmError("INVALID_SOURCE_RANGE", f"{clip['tag']} 必须使用 #t=0,length 指定片段时长")
            elif field == "speed":
                if clip["tag"] not in {"video", "audio"}:
                    raise FilmError("FIELD_NOT_SUPPORTED", f"{clip['tag']} 不支持 speed")
                value = _fmt(_number(value, "speed", 0.25, 4))
            elif field == "volume":
                if clip["tag"] not in {"video", "audio"}:
                    raise FilmError("FIELD_NOT_SUPPORTED", f"{clip['tag']} 不支持 volume")
                value = _fmt(_number(value, "volume", 0, 2))
            elif field == "volume_envelope":
                if clip["tag"] not in {"video", "audio"}:
                    raise FilmError("FIELD_NOT_SUPPORTED", f"{clip['tag']} 不支持音量包络")
                if value is not None:
                    value = _normalize_volume_envelope(value)
            elif field == "fade":
                if clip["tag"] not in {"video", "audio", "img", "iframe"}:
                    raise FilmError("FIELD_NOT_SUPPORTED", f"{clip['tag']} 不支持淡入淡出")
                if value is not None:
                    value = _normalize_fade(value, clip)
            elif field == "muted":
                if clip["tag"] not in {"video", "audio"} or not isinstance(value, bool):
                    raise FilmError("INVALID_BOOLEAN", "muted 只接受视频/音频片段的布尔值")
                value = "" if value else None
            elif field == "data-film-keyframes":
                if clip["tag"] == "audio" and value is not None:
                    raise FilmError("FIELD_NOT_SUPPORTED", "音频片段不支持视觉属性关键帧；请使用 volume_envelope")
                if value is not None and not isinstance(value, str):
                    if isinstance(value, (list, dict)):
                        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                    else:
                        raise FilmError("INVALID_FIELD", "data-film-keyframes 必须是 JSON 字符串、数组、对象或 null")
                if isinstance(value, str) and len(value) > 20000:
                    raise FilmError("FIELD_TOO_LARGE", "data-film-keyframes 太长")
            elif field == "data-film-grade":
                if clip["tag"] not in {"video", "img"}:
                    raise FilmError("FIELD_NOT_SUPPORTED", "只有 video/img 片段支持 Grade")
                if value is not None and not isinstance(value, (str, dict)):
                    raise FilmError(
                        "INVALID_FILM_GRADE",
                        "data-film-grade 必须是对象、JSON 字符串或 null", 422)
                value = _normalize_grade(value) if value is not None else None
            elif field in {"class", "title", "alt", "lang", "dir", "size", "style", "overrides"}:
                if value is not None and not isinstance(value, str):
                    if field == "overrides" and isinstance(value, (list, dict)):
                        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                    else:
                        raise FilmError("INVALID_FIELD", f"{field} 必须是字符串或 null")
                if isinstance(value, str) and len(value) > 20000:
                    raise FilmError("FIELD_TOO_LARGE", f"{field} 太长")
            if value is None or value is False:
                attrs.pop(field, None)
            elif field == "fade" and value == "":
                attrs.pop(field, None)
            else:
                attrs[field] = value
            normalized.append({"op": "set", "clip": clip["id"], "field": field, "value": value})
        elif kind == "move":
            old_track, clip = _find_clip(out, str(op.get("clip") or ""))
            _ensure_unlocked(old_track, clip)
            track_id = str(op.get("track_id") or old_track["id"])
            new_track = _find_track(out, track_id)
            _ensure_unlocked(new_track)
            at = _number(op.get("at"), "at", 0)
            old_track["clips"].remove(clip)
            clip["attrs"]["at"] = _fmt(at)
            new_track["clips"].append(clip)
            normalized.append({"op": "move", "clip": clip["id"], "track_id": track_id, "at": _fmt(at)})
        elif kind == "slide":
            result = _slide_trim(out, str(op.get("clip") or ""), op.get("delta"))
            normalized.append({"op": "slide", "clip": result["clip"], "delta": result["delta"]})
        elif kind == "slip":
            track, clip = _find_clip(out, str(op.get("clip") or ""))
            _ensure_unlocked(track, clip)
            if clip["tag"] not in {"video", "audio"}:
                raise FilmError("FIELD_NOT_SUPPORTED", f"{clip['tag']} 不支持源区间滑移", 422)
            source_in, source_out = _source_range(str(clip["attrs"].get("src") or ""))
            if source_out is None:
                raise FilmError("SOURCE_RANGE_REQUIRED", f"片段 {clip['id']} 缺少明确源区间，不能滑移", 422)
            delta_source = _number(op.get("delta_source"), "源区间滑移量")
            next_in, next_out = source_in + delta_source, source_out + delta_source
            if next_in < 0 or next_out <= next_in:
                raise FilmError("INVALID_SLIP_RANGE", "滑移后源入点不能小于零，且源区间必须保持为正", 422)
            clip["attrs"]["src"] = _with_source_range(str(clip["attrs"]["src"]), next_in, next_out)
            normalized.append({"op": "slip", "clip": clip["id"], "delta_source": _fmt(delta_source)})
        elif kind == "join":
            left_id = str(op.get("clip") or "")
            right_id = str(op.get("other_clip") or "")
            result = _join_through_edit(out, left_id, right_id, affected_links)
            normalized.append({"op": "join", "clip": result["clip"], "other_clip": result["joined_clip"]})
        elif kind == "roll":
            result = _roll_trim(out, str(op.get("clip") or ""), str(op.get("other_clip") or ""), op.get("delta"))
            normalized.append({"op": "roll", "clip": result["clip"], "other_clip": result["other_clip"], "delta": result["delta"]})
        elif kind == "ripple_delete":
            if op.get("scope", "all") != "all":
                raise FilmError("INVALID_RIPPLE_SCOPE", "当前只支持明确的全轨道波纹删除 scope='all'", 422)
            clip_id = str(op.get("clip") or "")
            result = _apply_ripple_delete(
                out, clip_id, op.get("split_ids"), split_link_halves,
                split_event_key=("ripple_delete", str(index)),
                affected_links=affected_links,
            )
            normalized.append({
                "op": "ripple_delete", "clip": clip_id, "scope": "all",
                "split_ids": result["split_ids"],
            })
        elif kind == "replace_unmatched":
            if op.get("_validated_asset") is not True:
                raise FilmError("UNMATCHED_REPLACEMENT_REQUIRES_USER_ACTION", "replacement must be resolved by the explicit Studio asset-selection path", 403)
            target_id = str(op.get("clip") or "")
            track, target = _find_clip(out, target_id)
            _ensure_unlocked(track, target)
            target_link = (target.get("attrs") or {}).get("data-link")
            if target_link:
                affected_links.add(str(target_link))
            if target.get("tag") != "unmatched":
                raise FilmError("UNMATCHED_REPLACEMENT_TARGET_INVALID", "replacement target must be an unmatched slot", 422)
            target_issues = unmatched_slot_issues(target)
            if target_issues:
                raise FilmError("UNMATCHED_SLOT_INVALID", "; ".join(target_issues), 422)
            replacement = op.get("replacement")
            if not isinstance(replacement, dict) or replacement.get("tag") not in {"video", "img"} or not isinstance(replacement.get("attrs"), dict):
                raise FilmError("UNMATCHED_REPLACEMENT_ASSET_INVALID", "replacement must be a validated video or image clip", 422)
            asset_id = str(op.get("asset_id") or "").strip()
            if not asset_id:
                raise FilmError("ASSET_ID_REQUIRED", "replacement requires a real asset ID", 400)
            attrs = copy.deepcopy(replacement["attrs"])
            _reject_client_data_link(attrs, "replace_unmatched")
            if str(attrs.get("data-asset-id") or "").strip() != asset_id:
                raise FilmError("UNMATCHED_REPLACEMENT_ASSET_ID_MISMATCH", "replacement asset ID does not match its validated asset reference", 422)
            if any(key in attrs for key in ("data-unmatched-duration", "data-unmatched-requirement", "data-unmatched-reason")):
                raise FilmError("UNMATCHED_REPLACEMENT_ASSET_INVALID", "resolved media cannot retain unmatched-only attributes", 422)
            attrs["src"] = _validate_src_syntax(attrs.get("src"))
            source_start, source_end = _source_range(attrs["src"])
            if source_end is None:
                raise FilmError("UNMATCHED_REPLACEMENT_SOURCE_RANGE_INVALID", "replacement requires an explicit source range", 422)
            source_in = _number(op.get("source_in", source_start), "source_in", 0)
            if abs(source_start - source_in) > 0.001:
                raise FilmError("UNMATCHED_REPLACEMENT_SOURCE_RANGE_INVALID", "replacement source range does not match the selected source-in point", 422)
            target_at = _number((target.get("attrs") or {}).get("at", 0), "at", 0)
            replacement_at = _number(attrs.get("at"), "replacement at", 0)
            if abs(replacement_at - target_at) > 0.001:
                raise FilmError("UNMATCHED_REPLACEMENT_POSITION_MISMATCH", "replacement must preserve the unmatched timeline position", 422)
            target_duration = clip_duration(target)
            replacement_clip = {"id": target_id, "tag": replacement["tag"], "attrs": attrs}
            replacement_duration = clip_duration(replacement_clip)
            if target_duration is None or target_duration <= 0 or replacement_duration is None or abs(replacement_duration - target_duration) > 0.001:
                raise FilmError("UNMATCHED_REPLACEMENT_DURATION_MISMATCH", "replacement must exactly cover the unmatched timeline duration", 422)
            if replacement["tag"] == "img" and abs(source_in) > 0.001:
                raise FilmError("UNMATCHED_REPLACEMENT_SOURCE_RANGE_INVALID", "image replacement source range must start at zero", 422)
            attrs["id"] = target_id
            if target_link:
                attrs["data-link"] = str(target_link)
            else:
                attrs.pop("data-link", None)
            replacement_clip["attrs"] = attrs
            target_index = track["clips"].index(target)
            track["clips"][target_index] = replacement_clip
            normalized.append({
                "op": "replace_unmatched", "clip": target_id, "asset_id": asset_id,
                "tag": replacement["tag"], "at": _fmt(target_at),
                "duration": _fmt(target_duration), "source_in": _fmt(source_in),
                "requirement": str((target.get("attrs") or {}).get("data-unmatched-requirement") or ""),
                "reason": str((target.get("attrs") or {}).get("data-unmatched-reason") or "UNSPECIFIED"),
            })
        elif kind == "replace_media":
            if op.get("_validated_asset") is not True:
                raise FilmError(
                    "REPLACE_MEDIA_REQUIRES_USER_ACTION",
                    "replacement must be resolved by the explicit Studio asset-selection path",
                    403,
                )
            target_id = str(op.get("clip") or "")
            track, target = _find_clip(out, target_id)
            _ensure_unlocked(track, target)
            target_tag = target.get("tag")
            if target_tag not in {"video", "audio", "img", "iframe"}:
                raise FilmError(
                    "REPLACE_MEDIA_TARGET_INVALID",
                    "replace_media target must be a matched video, audio, image or iframe clip",
                    422,
                )
            replacement = op.get("replacement")
            if (not isinstance(replacement, dict) or replacement.get("tag") != target_tag
                    or not isinstance(replacement.get("attrs"), dict)):
                raise FilmError(
                    "REPLACE_MEDIA_ASSET_INVALID",
                    "replacement must carry a validated media update for the target clip",
                    422,
                )
            replacement_attrs = replacement["attrs"]
            _reject_client_data_link(replacement_attrs, "replace_media")
            if set(replacement_attrs) - {"src", "data-asset-id"}:
                raise FilmError(
                    "REPLACE_MEDIA_ASSET_INVALID",
                    "replacement may update only src and data-asset-id",
                    422,
                )
            asset_id = str(op.get("asset_id") or "").strip()
            if not asset_id:
                raise FilmError("ASSET_ID_REQUIRED", "replacement requires a real asset ID", 400)
            if str(replacement_attrs.get("data-asset-id") or "").strip() != asset_id:
                raise FilmError(
                    "REPLACE_MEDIA_ASSET_ID_MISMATCH",
                    "replacement asset ID does not match its validated asset reference",
                    422,
                )
            src = _validate_src_syntax(replacement_attrs.get("src"))
            src_in, src_out = _source_range(src)
            if src_out is None or src_out <= src_in:
                raise FilmError(
                    "REPLACE_MEDIA_SOURCE_RANGE_INVALID",
                    "replacement source range must be explicit and positive",
                    422,
                )
            target_attrs = target.get("attrs")
            if not isinstance(target_attrs, dict):
                raise FilmError("REPLACE_MEDIA_TARGET_INVALID", "target clip attributes are malformed", 422)
            target_duration = clip_duration(target)
            if target_duration is None or not math.isfinite(float(target_duration)) or target_duration <= 0:
                raise FilmError(
                    "REPLACE_MEDIA_TARGET_INVALID",
                    f"target clip {target_id} has no positive timeline duration",
                    422,
                )
            if target_tag in {"img", "iframe"} and abs(src_in) > 0.001:
                raise FilmError(
                    "REPLACE_MEDIA_SOURCE_RANGE_INVALID",
                    f"{target_tag} replacement source range must start at zero",
                    422,
                )
            speed = (
                _number(target_attrs.get("speed", 1), "speed", 0.25, 4)
                if target_tag in {"video", "audio"} else 1.0
            )
            replacement_duration = (src_out - src_in) / speed
            if abs(replacement_duration - target_duration) > 0.001:
                raise FilmError(
                    "REPLACE_MEDIA_DURATION_MISMATCH",
                    "replacement must preserve the target clip timeline duration",
                    422,
                )
            target_attrs["src"] = src
            target_attrs["data-asset-id"] = asset_id
            normalized.append({
                "op": "replace_media", "clip": target_id, "asset_id": asset_id,
                "tag": target_tag, "at": _fmt(_number(target_attrs.get("at", 0), "at", 0)),
                "duration": _fmt(target_duration), "source_in": _fmt(src_in),
            })
        elif kind == "remove":
            track, clip = _find_clip(out, str(op.get("clip") or ""))
            _ensure_unlocked(track, clip)
            previous_link = (clip.get("attrs") or {}).get("data-link")
            if previous_link:
                affected_links.add(str(previous_link))
            track["clips"].remove(clip)
            normalized.append({"op": "remove", "clip": clip["id"]})
            # 自动清理删空的非唯一轨道（如「新增画面」素材轨），避免空轨道残留。
            # undo 是全文快照式，撤销 remove 会连带恢复被清理的轨道。
            if not track["clips"] and len(out["tracks"]) > 1:
                out["tracks"].remove(track)
                normalized.append({"op": "track_remove", "track_id": track["id"], "reason": "auto_empty"})
        elif kind == "insert_ripple":
            result = _insert_ripple(
                out, str(op.get("track_id") or ""), op.get("clip"), op.get("at"), split_link_halves,
                split_event_key=("insert_ripple", str(index)),
                affected_links=affected_links,
            )
            normalized.append({"op": "insert_ripple", "track_id": result["track_id"], "at": result["at"],
                               "clip": result["clip"], "split_ids": result["split_ids"],
                               "shifted_ids": result["shifted_ids"], "affected_tracks": result["affected_tracks"]})
        elif kind == "insert":
            track = _find_track(out, str(op.get("track_id") or ""))
            _ensure_unlocked(track)
            src = op.get("clip")
            if not isinstance(src, dict) or src.get("tag") not in CLIP_TAGS or not isinstance(src.get("attrs"), dict):
                raise FilmError("INVALID_INSERT", "insert 需要带 tag、id 和 attrs 的 clip 对象")
            clip = {"id": str(src.get("id") or ""), "tag": src["tag"], "attrs": copy.deepcopy(src["attrs"])}
            _reject_client_data_link(clip["attrs"], "insert")
            if not clip["id"] or any(clip["id"] == c["id"] for t in out["tracks"] for c in t["clips"]):
                raise FilmError("DUPLICATE_CLIP_ID", "新片段必须有未使用的稳定 ID")
            clip["attrs"]["id"] = clip["id"]
            clip["attrs"]["src"] = _validate_src_syntax(clip["attrs"].get("src"))
            src_in, src_out = _source_range(clip["attrs"]["src"])
            if src_out is None:
                raise FilmError("INVALID_SOURCE_RANGE", "所有片段 src 必须使用 #t=in,out 指定明确源区间")
            if clip["tag"] in {"img", "iframe"} and abs(src_in) > 0.001:
                raise FilmError("INVALID_SOURCE_RANGE", f"{clip['tag']} 必须使用 #t=0,length 指定片段时长")
            _number(clip["attrs"].get("at", 0), "at", 0)
            track["clips"].append(clip)
            normalized.append({"op": "insert", "track_id": track["id"], "clip": clip})
        elif kind == "split":
            track, clip = _find_clip(out, str(op.get("clip") or ""))
            _ensure_unlocked(track, clip)
            if clip.get("tag") == "gap":
                attrs = clip["attrs"]
                start = _number(attrs.get("at", 0), "at", 0)
                duration = clip_duration(clip)
                at = _number(op.get("at"), "split at", 0)
                if duration is None or duration <= 0:
                    raise FilmError("INVALID_GAP_DURATION", "gap requires a positive explicit duration", 422)
                if at <= start + 0.001 or at >= start + duration - 0.001:
                    raise FilmError("SPLIT_OUTSIDE_CLIP", f"切点 {at:.3f}s 不在 gap 内部")
                right_id = _safe_id(
                    str(op.get("new_id") or f"{clip['id']}-split-{revision_of(str(at))[:6]}"),
                    "gap-right",
                )
                if any(right_id == item["id"] for lane in out["tracks"] for item in lane["clips"]):
                    raise FilmError("DUPLICATE_CLIP_ID", f"切分后 ID 已存在：{right_id}")
                right = copy.deepcopy(clip)
                attrs["data-gap-duration"] = _fmt(at - start)
                right["id"], right["attrs"]["id"] = right_id, right_id
                right["attrs"]["at"] = _fmt(at)
                right["attrs"]["data-gap-duration"] = _fmt(start + duration - at)
                track["clips"].insert(track["clips"].index(clip) + 1, right)
                normalized.append({"op": "split", "clip": clip["id"], "at": _fmt(at), "new_id": right_id})
                continue
            if clip.get("tag") == "unmatched":
                raise FilmError(
                    "UNMATCHED_SPLIT_UNSUPPORTED",
                    "UNMATCHED slots cannot be split in v1; keep one stable requirement identity",
                    422,
                )
            attrs = clip["attrs"]
            at = _number(op.get("at"), "split at", 0)
            start, duration = _number(attrs.get("at", 0), "at", 0), clip_duration(clip)
            if duration is None:
                raise FilmError("SOURCE_RANGE_REQUIRED", f"片段 {clip['id']} 必须有 #t=in,out 源区间才能切分")
            if at <= start + 0.001 or at >= start + duration - 0.001:
                raise FilmError("SPLIT_OUTSIDE_CLIP", f"切点 {at:.3f}s 不在片段内部")
            src_in, src_out = _source_range(attrs["src"])
            speed = _number(attrs.get("speed", 1), "speed", 0.25, 4) if clip["tag"] in {"video", "audio"} else 1.0
            mid = src_in + (at - start) * speed
            right_id = _safe_id(str(op.get("new_id") or f"{clip['id']}-split-{revision_of(str(at))[:6]}"), "clip-right")
            if any(right_id == c["id"] for t in out["tracks"] for c in t["clips"]):
                raise FilmError("DUPLICATE_CLIP_ID", f"切分后 ID 已存在：{right_id}")
            original_id = clip["id"]
            original_link = attrs.get("data-link")
            original_envelope = attrs.get("volume_envelope")
            original_keyframes = attrs.get("data-film-keyframes")
            original_fade = attrs.get("fade")
            split_offset = at - start
            left_fade, right_fade = _split_fade(original_fade, duration, split_offset)
            clip["attrs"]["src"] = _with_source_range(attrs["src"], src_in, mid)
            if original_envelope is not None:
                _slice_volume_envelope(clip["attrs"], 0.0, split_offset)
            if original_keyframes is not None:
                clip["attrs"]["data-film-keyframes"] = original_keyframes
                _slice_film_keyframes(clip["attrs"], 0.0, split_offset)
            _store_fade(clip["attrs"], left_fade)
            right = copy.deepcopy(clip)
            right["id"], right["attrs"]["id"] = right_id, right_id
            right["attrs"]["src"] = _with_source_range(attrs["src"], mid, src_out)
            right["attrs"]["at"] = _fmt(at)
            if original_envelope is not None:
                right["attrs"]["volume_envelope"] = original_envelope
                _slice_volume_envelope(right["attrs"], split_offset, duration)
            if original_keyframes is not None:
                right["attrs"]["data-film-keyframes"] = original_keyframes
                _slice_film_keyframes(right["attrs"], split_offset, duration)
            _store_fade(right["attrs"], right_fade)
            track["clips"].insert(track["clips"].index(clip) + 1, right)
            if original_link:
                affected_links.add(str(original_link))
                _record_split_link_half(
                    split_link_halves, ("split", _fmt(at)), original_id, right_id, original_link,
                )
            normalized.append({"op": "split", "clip": original_id, "at": _fmt(at), "new_id": right_id})
        elif kind == "trim":
            track, clip = _find_clip(out, str(op.get("clip") or ""))
            _ensure_unlocked(track, clip)
            attrs = clip["attrs"]
            if clip.get("tag") == "gap":
                edge = str(op.get("edge") or "")
                start = _number(attrs.get("at", 0), "at", 0)
                duration = clip_duration(clip)
                if duration is None or duration <= 0:
                    raise FilmError("INVALID_GAP_DURATION", "gap requires a positive explicit duration", 422)
                old_end = start + duration
                if edge == "start":
                    new_start = _number(op.get("at"), "trim start", start + 0.001, old_end - 0.001)
                    attrs["at"] = _fmt(new_start)
                    attrs["data-gap-duration"] = _fmt(old_end - new_start)
                    normalized.append({"op": "trim", "clip": clip["id"], "edge": "start", "at": _fmt(new_start)})
                elif edge == "end":
                    new_end = _number(op.get("end"), "trim end", start + 0.001, old_end - 0.001)
                    attrs["data-gap-duration"] = _fmt(new_end - start)
                    normalized.append({"op": "trim", "clip": clip["id"], "edge": "end", "end": _fmt(new_end)})
                else:
                    raise FilmError("INVALID_TRIM_EDGE", "trim edge must be start or end", 422)
                continue
            if clip.get("tag") == "unmatched":
                edge = str(op.get("edge") or "")
                start = _number(attrs.get("at", 0), "at", 0)
                duration = clip_duration(clip)
                if duration is None or duration <= 0:
                    raise FilmError("INVALID_UNMATCHED_DURATION", "UNMATCHED slots require a positive explicit duration", 422)
                old_end = start + duration
                if edge == "start":
                    new_start = _number(op.get("at"), "trim start", start + 0.001, old_end - 0.001)
                    attrs["at"] = _fmt(new_start)
                    attrs["data-unmatched-duration"] = _fmt(old_end - new_start)
                    normalized.append({"op": "trim", "clip": clip["id"], "edge": "start", "at": _fmt(new_start)})
                elif edge == "end":
                    new_end = _number(op.get("end"), "trim end", start + 0.001, old_end - 0.001)
                    attrs["data-unmatched-duration"] = _fmt(new_end - start)
                    normalized.append({"op": "trim", "clip": clip["id"], "edge": "end", "end": _fmt(new_end)})
                else:
                    raise FilmError("INVALID_TRIM_EDGE", "trim edge must be start or end", 422)
                continue
            edge = str(op.get("edge") or "")
            start = _number(attrs.get("at", 0), "at", 0)
            duration = clip_duration(clip)
            if duration is None:
                raise FilmError("SOURCE_RANGE_REQUIRED", f"片段 {clip['id']} 必须有 #t=in,out 源区间才能修剪")
            old_end = start + duration
            src_in, src_out = _source_range(attrs["src"])
            speed = _number(attrs.get("speed", 1), "speed", 0.25, 4) if clip["tag"] in {"video", "audio"} else 1.0
            if edge == "start":
                minimum_start = start + 0.001
                if allow_source_extension and clip["tag"] in {"video", "audio"}:
                    minimum_start = max(0.0, start - src_in / speed)
                elif allow_source_extension and clip["tag"] == "img":
                    minimum_start = 0.0
                new_start = _number(op.get("at"), "trim start", minimum_start, old_end - 0.001)
                delta = new_start - start
                trimmed_fade = _trim_fade(attrs.get("fade"), duration, delta, "start")
                if clip["tag"] in {"img", "iframe"}:
                    new_src_in, new_src_out = src_in, src_out - delta
                else:
                    new_src_in, new_src_out = src_in + delta * speed, src_out
                if new_src_out is None or new_src_in >= new_src_out - 0.001:
                    raise FilmError("TRIM_EMPTY_CLIP", "修剪后片段时长不能为零")
                attrs["src"] = _with_source_range(attrs["src"], new_src_in, new_src_out)
                attrs["at"] = _fmt(new_start)
                if allow_source_extension and delta < -0.001:
                    extension = -delta
                    _shift_volume_envelope_for_extension(attrs, extension)
                    _shift_film_keyframes_for_extension(attrs, extension)
                else:
                    _slice_volume_envelope(attrs, delta, duration)
                    _slice_film_keyframes(attrs, delta, duration)
                _store_fade(attrs, trimmed_fade)
                normalized.append({"op": "trim", "clip": clip["id"], "edge": "start", "at": _fmt(new_start)})
            elif edge == "end":
                can_extend_source = allow_source_extension and clip["tag"] in {"video", "audio", "img"}
                new_end = (
                    _number(op.get("end"), "trim end", start + 0.001)
                    if can_extend_source
                    else _number(op.get("end"), "trim end", start + 0.001, old_end - 0.001)
                )
                trimmed_fade = _trim_fade(attrs.get("fade"), duration, new_end - start, "end")
                new_src_out = src_in + (new_end - start) * speed
                if new_src_out <= src_in + 0.001:
                    raise FilmError("TRIM_EMPTY_CLIP", "修剪后片段时长不能为零")
                attrs["src"] = _with_source_range(
                    attrs["src"], src_in, new_src_out if can_extend_source else min(src_out, new_src_out)
                )
                _slice_volume_envelope(attrs, 0.0, new_end - start)
                _slice_film_keyframes(attrs, 0.0, new_end - start)
                _store_fade(attrs, trimmed_fade)
                normalized.append({"op": "trim", "clip": clip["id"], "edge": "end", "end": _fmt(new_end)})
            else:
                raise FilmError("INVALID_TRIM_EDGE", "trim edge 只能是 start 或 end")
        elif kind == "track_remove":
            track = _find_track(out, str(op.get("track_id") or ""))
            _ensure_unlocked(track)
            if track["clips"]:
                raise FilmError("TRACK_NOT_EMPTY", "只能删除空轨道；请先移动或删除其中的片段")
            if len(out["tracks"]) <= 1:
                raise FilmError("LAST_TRACK", "影片必须保留至少一条轨道")
            out["tracks"].remove(track)
            normalized.append({"op": "track_remove", "track_id": track["id"]})
        elif kind == "track_add":
            track_id = str(op.get("track_id") or "").strip()
            label = str(op.get("label") or "新轨道").strip()[:120]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", track_id):
                raise FilmError("INVALID_TRACK_ID", "新轨道 ID 只允许 ASCII 字母、数字、下划线和连字符")
            if any(track_id == t["id"] for t in out["tracks"]):
                raise FilmError("DUPLICATE_TRACK_ID", "新轨道必须有未使用的 ID")
            raw_index = op.get("index", 0)
            index = int(_number(raw_index, "track index", 0, len(out["tracks"])))
            if index != raw_index:
                raise FilmError("INVALID_TRACK_INDEX", "轨道位置必须是整数")
            attrs = {"id": track_id, "data-label": label or "新轨道"}
            if str(op.get("kind") or ""):
                attrs["data-kind"] = str(op.get("kind"))[:24]
            out["tracks"].insert(index, {
                "id": track_id, "attrs": attrs, "clips": [], "comments": [],
            })
            track_operation = {"op": "track_add", "track_id": track_id, "label": attrs["data-label"], "index": index}
            if attrs.get("data-kind"):
                track_operation["kind"] = attrs["data-kind"]
            normalized.append(track_operation)
        elif kind == "track":
            track = _find_track(out, str(op.get("track_id") or ""))
            field, value = str(op.get("field") or ""), op.get("value")
            if field not in TRACK_FLAGS or not isinstance(value, bool):
                raise FilmError("INVALID_TRACK_FLAG", "轨道属性只允许 locked/hidden/muted/sync-lock 布尔值")
            if value:
                track["attrs"][field] = ""
            else:
                track["attrs"].pop(field, None)
            normalized.append({"op": "track", "track_id": track["id"], "field": field, "value": value})
        else:
            raise FilmError("UNKNOWN_OPERATION", f"不支持的操作：{kind}")
    _relink_split_right_halves(out, split_link_halves)
    _prune_orphan_links(out, affected_links)
    # FilmDocument order is canonical timeline order. serialize_film() emits
    # clips sorted by their timeline start; keep the in-memory result in that same
    # order so insert/overwrite operations round-trip without a false revision
    # serialization mismatch.
    for track in out["tracks"]:
        track["clips"].sort(
            key=lambda clip: _number(clip["attrs"].get("at", 0), "at", 0)
        )
    _validate_doc(out)
    return out, normalized



def build_overwrite_operations(doc: dict, track_id: str, raw_clip: dict, at_value: Any) -> list[dict]:
    """Prepare one atomic overwrite on a single target track without shifting other tracks."""
    target_track_id = str(track_id or "").strip()
    track = _find_track(doc, target_track_id)
    _ensure_unlocked(track)
    start_at = _number(at_value, "overwrite at", 0)

    if (not isinstance(raw_clip, dict) or raw_clip.get("tag") not in CLIP_TAGS
            or not isinstance(raw_clip.get("attrs"), dict)):
        raise FilmError("INVALID_INSERT", "overwrite 需要带 tag、id 和 attrs 的 clip 对象")
    clip_id = str(raw_clip.get("id") or "").strip()
    used_ids = {str(item.get("id") or "") for item_track in doc["tracks"] for item in item_track["clips"]}
    if not clip_id or clip_id in used_ids:
        raise FilmError("DUPLICATE_CLIP_ID", "覆盖素材必须使用未使用的稳定片段 ID")

    attrs = copy.deepcopy(raw_clip["attrs"])
    attrs["id"] = clip_id
    attrs["at"] = _fmt(start_at)
    attrs["src"] = _validate_src_syntax(attrs.get("src"))
    src_in, src_out = _source_range(attrs["src"])
    if src_out is None:
        raise FilmError("INVALID_SOURCE_RANGE", "覆盖素材必须使用 #t=in,out 指定明确源区间")
    if raw_clip["tag"] in {"img", "iframe"} and abs(src_in) > 0.001:
        raise FilmError("INVALID_SOURCE_RANGE", f"{raw_clip['tag']} 必须使用 #t=0,length 指定片段时长")
    inserted = {"id": clip_id, "tag": raw_clip["tag"], "attrs": attrs}
    duration = clip_duration(inserted)
    if duration is None or not math.isfinite(float(duration)) or float(duration) <= 0.001:
        raise FilmError("INVALID_SOURCE_RANGE", "覆盖素材时长必须大于一毫秒且可确定")
    overwrite_end = start_at + float(duration)
    operations: list[dict] = []

    seed_text = f"{target_track_id}|{clip_id}|{_fmt(start_at)}|{_fmt(overwrite_end)}"
    seed = hashlib.sha1(seed_text.encode("utf-8")).hexdigest()[:10]
    used_ids.add(clip_id)

    def allocate_split_id(source_id: str, suffix: str) -> str:
        stem = _safe_id(f"ow-{seed}-{str(source_id)[:28]}-{suffix}", "overwrite")
        candidate, counter = stem, 2
        while candidate in used_ids:
            candidate = _safe_id(f"{stem}-{counter}", "overwrite")
            counter += 1
        used_ids.add(candidate)
        return candidate

    epsilon = 0.001
    for existing in list(track.get("clips") or []):
        existing_id = str(existing.get("id") or "")
        existing_attrs = existing.get("attrs") or {}
        existing_start = _number(existing_attrs.get("at", 0), "clip at", 0)
        if existing_start >= overwrite_end - epsilon:
            continue
        existing_end = clip_end(existing)
        if existing_end is None:
            if existing_start < overwrite_end:
                raise FilmError(
                    "OVERWRITE_UNKNOWN_DURATION",
                    f"无法确定片段 {existing_id} 的结束时间；请先修复源区间后再覆盖。",
                    422,
                )
            continue
        existing_end = float(existing_end)
        if existing_end <= start_at + epsilon:
            continue

        _ensure_unlocked(track, existing)
        if existing_start < start_at:
            if existing_start >= start_at - epsilon or existing_end <= start_at + epsilon:
                raise FilmError("OVERWRITE_BOUNDARY_TOO_CLOSE", f"覆盖起点太靠近片段 {existing_id} 的剪切边缘", 422)
            if existing_end > overwrite_end + epsilon:
                middle_id = allocate_split_id(existing_id, "middle")
                right_id = allocate_split_id(existing_id, "right")
                operations.append({"op": "split", "clip": existing_id, "at": start_at, "new_id": middle_id})
                operations.append({"op": "split", "clip": middle_id, "at": overwrite_end, "new_id": right_id})
                operations.append({"op": "remove", "clip": middle_id})
            else:
                operations.append({"op": "trim", "clip": existing_id, "edge": "end", "end": start_at})
        elif existing_end <= overwrite_end + epsilon:
            operations.append({"op": "remove", "clip": existing_id})
        else:
            if overwrite_end <= existing_start + epsilon or overwrite_end >= existing_end - epsilon:
                raise FilmError("OVERWRITE_BOUNDARY_TOO_CLOSE", f"覆盖终点太靠近片段 {existing_id} 的剪切边缘", 422)
            operations.append({"op": "trim", "clip": existing_id, "edge": "start", "at": overwrite_end})

    operations.append({
        "op": "insert", "track_id": target_track_id,
        "clip": {"id": inserted["id"], "tag": inserted["tag"], "attrs": inserted["attrs"]},
    })
    if len(operations) > MAX_OPERATIONS:
        raise FilmError(
            "TOO_MANY_OVERWRITE_OPERATIONS",
            f"此次覆盖将产生 {len(operations)} 项操作，超过单事务限制 {MAX_OPERATIONS}",
            422,
        )
    # Preflight the whole sequence; the caller will commit it as one revision/undo step.
    apply_ops(doc, operations)
    return operations

def _project_root(project_id: str) -> Path:
    pid = validate_project_id(project_id)
    composer_root = config.composer_storage_root().resolve()
    root = (composer_root / pid).resolve()
    try:
        root.relative_to(composer_root)
    except ValueError:
        raise FilmError("PROJECT_PATH_OUTSIDE_STORAGE", "项目目录解析后超出 composer 存储根目录", 403) from None
    return root


def _allowed_media_roots(project_id: str) -> list[Path]:
    """Read access is restricted to this project and the two shared media libraries."""
    composer_root = config.composer_storage_root().resolve()
    project_root = _project_root(project_id)
    return [
        project_root,
        (composer_root / "assets").resolve(),
        (composer_root / "audio_library").resolve(),
    ]


def _assert_media_path_allowed(project_id: str, media_path: Path) -> Path:
    resolved = media_path.resolve()
    for root in _allowed_media_roots(project_id):
        try:
            resolved.relative_to(root)
            return resolved
        except ValueError:
            continue
    raise FilmError(
        "MEDIA_PATH_OUTSIDE_ALLOWED_ROOTS",
        "素材路径必须位于当前项目、共享素材库或音频库中，不能跨项目读取",
        403,
    )


def _film_path(project_id: str) -> Path:
    return _project_root(project_id) / FILM_NAME


def _film_path_is_regular(path: Path) -> bool:
    """Return false only for a genuinely absent film path; reject links and special files."""
    import stat

    try:
        metadata = Path(path).lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise FilmError(
            "PROJECT_AUTHORITY_UNKNOWN",
            f"无法确认 film.html 文件状态：{exc}",
            503,
        ) from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise FilmError(
            "FILM_PATH_UNSAFE",
            "film.html 必须是普通文件，不能是符号链接或特殊文件。",
            409,
        )
    return True


def assert_legacy_composition_access(project_id: str, operation: str = "编辑或渲染") -> None:
    """Fail closed unless the absence of film.html is positively established.

    Existence is the switch, not parse success: even a damaged or unreadable
    film.html must never cause old CompositionIR writes or exports to resume.
    """
    pid = validate_project_id(project_id)
    path = _film_path(pid)
    try:
        path.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise FilmError(
            "PROJECT_AUTHORITY_UNKNOWN",
            f"无法确认项目 {pid} 的 film.html 权威状态；旧 CompositionIR 的{operation}已拒绝：{exc}",
            503,
        ) from exc

    verb = str(operation or "编辑或渲染").strip() or "编辑或渲染"
    raise FilmError(
        "FILM_DOCUMENT_AUTHORITATIVE",
        f"项目 {pid} 已以 film.html 作为影片事实源；旧 CompositionIR 的{verb}已拒绝，"
        "请从 OpenFilm 影片工作台操作。旧编辑链尚未实现与 film.html 的双向同步。",
        409,
    )


def _history_path(project_id: str) -> Path:
    return _project_root(project_id) / HISTORY_NAME


def _replace_with_retry(tmp: Path, path: Path) -> None:
    last_error = None
    for attempt in range(8):
        try:
            os.replace(tmp, path)
            last_error = None
            break
        except OSError as exc:
            last_error = exc
            if os.name != "nt" or attempt == 7:
                raise
            time.sleep(0.02 * (2 ** attempt))
    if last_error is not None:
        raise last_error


def _write_atomic(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{time.time_ns()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _write_atomic_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{time.time_ns()}.tmp")
    try:
        with tmp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def read_project_film(project_id: str) -> dict:
    path = _film_path(project_id)
    if not _film_path_is_regular(path):
        return {"exists": False, "project_id": project_id, "text": "", "rev": revision_of(""), "doc": None}
    # 用 read_bytes().decode 而非 read_text：read_text 在 Windows 默认 universal
    # newlines 会把 \r\n 转成 \n，导致 revision 与外部 agent 用原始字节算的
    # revision 不一致（CRLF film.html 的 rev 漂移，破坏编辑锁/冲突检测）。
    text = path.read_bytes().decode("utf-8")
    return {"exists": True, "project_id": project_id, "text": text, "rev": revision_of(text), "doc": parse_film(text)}


def read_project_film_for_validation(project_id: str) -> dict:
    """Read-only validation path; normal project access remains strictly parsed."""
    path = _film_path(project_id)
    if not _film_path_is_regular(path):
        return {
            "exists": False,
            "project_id": project_id,
            "text": "",
            "rev": revision_of(""),
            "doc": None,
            "unmatched_parser_issues": [],
        }
    text = path.read_bytes().decode("utf-8")
    document, unmatched_parser_issues = parse_film_for_validation(text)
    return {
        "exists": True,
        "project_id": project_id,
        "text": text,
        "rev": revision_of(text),
        "doc": document,
        "unmatched_parser_issues": unmatched_parser_issues,
    }


def _history_read(project_id: str) -> dict:
    path = _history_path(project_id)
    if not path.is_file():
        return {"past": [], "future": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("past"), list) and isinstance(data.get("future"), list):
            return data
    except (OSError, UnicodeError, json.JSONDecodeError):
        pass
    raise FilmError("HISTORY_CORRUPT", "影片编辑历史文件损坏；为防止覆盖，不继续写入", 500)


def _history_write(project_id: str, state: dict):
    _write_atomic(_history_path(project_id), json.dumps(state, ensure_ascii=False, separators=(",", ":")))


def _transaction_path(project_id: str) -> Path:
    return _project_root(project_id) / ".film-transaction.json"


def _recover_film_transaction(project_id: str) -> None:
    """Idempotently finish a film/history pair after an interrupted process."""
    journal = _transaction_path(project_id)
    if journal.is_symlink():
        raise FilmError("FILM_TRANSACTION_UNSAFE", "影片事务日志是符号链接，拒绝恢复", 500)
    if not journal.exists():
        return
    if not journal.is_file():
        raise FilmError("FILM_TRANSACTION_UNSAFE", "影片事务日志不是普通文件，拒绝恢复", 500)
    try:
        payload = json.loads(journal.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FilmError("FILM_TRANSACTION_CORRUPT", f"影片事务日志损坏，拒绝覆盖：{exc}", 500) from exc
    if (not isinstance(payload, dict) or payload.get("version") != 1
            or payload.get("project_id") != validate_project_id(project_id)
            or not isinstance(payload.get("film_text"), str)
            or not isinstance(payload.get("history"), dict)
            or not isinstance(payload["history"].get("past"), list)
            or not isinstance(payload["history"].get("future"), list)
            or not isinstance(payload.get("before_rev"), str)
            or not isinstance(payload.get("after_rev"), str)):
        raise FilmError("FILM_TRANSACTION_CORRUPT", "影片事务日志结构无效，拒绝覆盖", 500)
    film_text = payload["film_text"]
    if revision_of(film_text) != payload["after_rev"]:
        raise FilmError("FILM_TRANSACTION_CORRUPT", "影片事务日志 revision 不匹配，拒绝恢复", 500)
    parse_film(film_text)
    path = _film_path(project_id)
    if not _film_path_is_regular(path):
        raise FilmError("FILM_TRANSACTION_CONFLICT", "恢复期间 film.html 不存在或路径不安全", 409)
    current_text = path.read_bytes().decode("utf-8")
    current_rev = revision_of(current_text)
    if current_rev not in {payload["before_rev"], payload["after_rev"]}:
        raise FilmError("FILM_TRANSACTION_CONFLICT", "film.html 已被事务之外的修改改变；保留事务日志并拒绝覆盖", 409)
    if current_rev != payload["after_rev"]:
        _write_atomic(path, film_text)
    _history_write(project_id, payload["history"])
    journal.unlink()
    try:
        descriptor = os.open(str(journal.parent), os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError:
        # Directory fsync is not available on every supported platform.
        pass


def _commit_film_transaction(project_id: str, before_text: str, after_text: str, history: dict) -> None:
    """Persist redo intent first, then atomically replace each member of the pair."""
    parse_film(after_text)
    payload = {
        "version": 1,
        "project_id": validate_project_id(project_id),
        "before_rev": revision_of(before_text),
        "after_rev": revision_of(after_text),
        "film_text": after_text,
        "history": history,
    }
    journal = _transaction_path(project_id)
    if journal.exists() or journal.is_symlink():
        raise FilmError("FILM_TRANSACTION_PENDING", "存在未恢复的影片事务，拒绝启动新写入", 409)
    _write_atomic(journal, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    # Make the redo intent's directory entry durable before touching film.html.
    try:
        descriptor = os.open(str(journal.parent), os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError:
        pass
    _write_atomic(_film_path(project_id), after_text)
    _history_write(project_id, history)
    journal.unlink()
    try:
        descriptor = os.open(str(journal.parent), os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError:
        pass


def _recorded_history_transition(history: dict, before_text: str, after_text: str) -> bool:
    """Return True when the observed text jump is a contiguous stack transition.

    The debounced watcher can coalesce several internal edits/undo/redo
    transactions into one observed before -> after snapshot. Walking the top
    of the active past/future stacks from the current settled text recognizes
    that complete chain without searching arbitrary historical states, so a
    genuine external edit that restores an old snapshot is still recorded.
    """
    before_revision = revision_of(before_text)
    after_revision = revision_of(after_text)

    def state(entry: dict, text_key: str, rev_key: str):
        text = entry.get(text_key)
        rev = entry.get(rev_key)
        if not isinstance(text, str) or not isinstance(rev, str):
            return None
        if revision_of(text) != rev:
            return None
        return text, rev

    cursor_text, cursor_rev = after_text, after_revision
    for entry in reversed(history.get("past") or []):
        if not isinstance(entry, dict):
            break
        if entry.get("after") != cursor_text or entry.get("after_rev") != cursor_rev:
            break
        previous = state(entry, "before", "before_rev")
        if previous is None:
            break
        cursor_text, cursor_rev = previous
        if cursor_text == before_text and cursor_rev == before_revision:
            return True

    cursor_text, cursor_rev = after_text, after_revision
    for entry in reversed(history.get("future") or []):
        if not isinstance(entry, dict):
            break
        if entry.get("before") != cursor_text or entry.get("before_rev") != cursor_rev:
            break
        following = state(entry, "after", "after_rev")
        if following is None:
            break
        cursor_text, cursor_rev = following
        if cursor_text == before_text and cursor_rev == before_revision:
            return True
    return False


def record_external_film_revision(
    project_id: str, before_text: str, after_text: str, *, source: str = "external_file"
) -> dict:
    """Record a validated external film.html write in the shared undo/diff history.

    The external editor owns the file write. This helper never rewrites film.html;
    it verifies the exact settled snapshot under the shared project lock, then
    journals that snapshot so Studio undo, CLI diff and future edits share history.
    """
    pid = validate_project_id(project_id)
    if not isinstance(before_text, str) or not isinstance(after_text, str):
        return {"status": "invalid_snapshot"}
    source_label = str(source or "external_file").strip()[:80] or "external_file"
    before_revision = revision_of(before_text)
    after_revision = revision_of(after_text)
    if before_revision == after_revision:
        return {"status": "unchanged", "revision": after_revision}

    with project_lock(pid):
        _recover_film_transaction(pid)
        path = _film_path(pid)
        try:
            if not _film_path_is_regular(path):
                return {"status": "unreadable", "revision": after_revision}
            current_text = path.read_bytes().decode("utf-8")
        except FilmError as exc:
            return {"status": "unsafe", "error": exc.code, "revision": after_revision}
        except (OSError, UnicodeError):
            return {"status": "unreadable", "revision": after_revision}
        if current_text != after_text:
            return {"status": "superseded", "revision": revision_of(current_text)}

        try:
            parse_film(before_text)
            parse_film(after_text)
        except FilmError as exc:
            return {"status": "invalid_snapshot", "error": str(exc)[:800]}

        history = _history_read(pid)
        past = history["past"]
        # Only the top of the active stack can represent the immediately
        # preceding Studio save/undo/redo that the watcher has just observed.
        # Searching all history by content is incorrect: a new external edit may
        # intentionally restore a revision that appeared days/edits earlier.
        last_past = history["past"][-1] if history["past"] else None
        if (
            last_past
            and last_past.get("before") == before_text
            and last_past.get("after") == after_text
            and last_past.get("before_rev") == before_revision
            and last_past.get("after_rev") == after_revision
        ):
            return {"status": "already_recorded", "revision": after_revision}
        last_future = history["future"][-1] if history["future"] else None
        if (
            last_future
            and last_future.get("before") == after_text
            and last_future.get("before_rev") == after_revision
            and last_future.get("after") == before_text
            and last_future.get("after_rev") == before_revision
        ):
            return {"status": "already_recorded", "revision": after_revision}
        if _recorded_history_transition(history, before_text, after_text):
            return {"status": "already_recorded", "revision": after_revision}
        if past:
            last = past[-1]
            if last.get("after_rev") != before_revision:
                # The watcher may have been opened after a direct write happened.
                # Bridge from the last known journal snapshot to the exact baseline
                # we observed, rather than leaving an undo stack with a broken chain.
                last_text = last.get("after")
                last_revision = last.get("after_rev")
                if not isinstance(last_text, str) or not isinstance(last_revision, str):
                    return {"status": "history_conflict", "revision": after_revision}
                past.append({
                    "before": last_text, "after": before_text,
                    "before_rev": last_revision, "after_rev": before_revision,
                    "source": source_label,
                    "ops": [{"op": "external_reconcile", "source": source_label}],
                })
        past.append({
            "before": before_text, "after": after_text,
            "before_rev": before_revision, "after_rev": after_revision,
            "source": source_label,
            "ops": [{"op": "external_file", "source": source_label}],
        })
        history["past"] = past[-200:]
        history["future"] = []
        _history_write(pid, history)
        return {"status": "recorded", "revision": after_revision}


class _FilmSourceLocator(HTMLParser):
    """Record exact source spans for tracks and empty media elements."""

    def __init__(self, source: str):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.line_offsets = [0]
        for match in re.finditer("\n", source):
            self.line_offsets.append(match.end())
        self.in_body = False
        self.current_track = -1
        self.tracks: list[dict] = []
        self.clips_by_track: list[list[dict]] = []
        self.open_clips: list[dict] = []
        self.body_close_start: int | None = None
        self.body_close_end: int | None = None
        self.feed(source)
        self.close()

    def _position(self) -> int:
        line, column = self.getpos()
        return self.line_offsets[line - 1] + column

    def _tag_span(self) -> tuple[int, int, str]:
        start = self._position()
        token = self.get_starttag_text() or ""
        return start, start + len(token), token

    def _closing_span(self) -> tuple[int, int]:
        start = self._position()
        end = self.source.find(">", start)
        if end < 0:
            raise FilmError("SOURCE_SPAN_INVALID", "无法定位 HTML 结束标签", 422)
        return start, end + 1

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = {key.lower(): ("" if value is None else value) for key, value in attrs}
        if tag == "body":
            self.in_body = True
            return
        if not self.in_body:
            return
        start, open_end, token = self._tag_span()
        item = {"tag": tag, "start": start, "open_end": open_end, "end": open_end,
                "open": token, "attrs": attr_map}
        if tag == "section":
            self.current_track = len(self.tracks)
            item["close_start"] = None
            item["close_end"] = None
            self.tracks.append(item)
            self.clips_by_track.append([])
        elif tag in CLIP_TAGS and self.current_track >= 0:
            item["track_index"] = self.current_track
            self.clips_by_track[self.current_track].append(item)
            if tag not in VOID_TAGS and not token.rstrip().endswith("/>"):
                self.open_clips.append(item)

    def handle_startendtag(self, tag, attrs):
        # HTMLParser calls handle_startendtag as one event rather than invoking
        # handle_starttag + handle_endtag by default.
        tag = tag.lower()
        attr_map = {key.lower(): ("" if value is None else value) for key, value in attrs}
        if tag == "body":
            self.in_body = True
            return
        if not self.in_body:
            return
        start, open_end, token = self._tag_span()
        item = {"tag": tag, "start": start, "open_end": open_end, "end": open_end,
                "open": token, "attrs": attr_map}
        if tag == "section":
            self.current_track = len(self.tracks)
            item["close_start"] = None
            item["close_end"] = None
            self.tracks.append(item)
            self.clips_by_track.append([])
        elif tag in CLIP_TAGS and self.current_track >= 0:
            item["track_index"] = self.current_track
            self.clips_by_track[self.current_track].append(item)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "body":
            self.body_close_start, self.body_close_end = self._closing_span()
            self.in_body = False
            return
        if not self.in_body:
            return
        if tag in CLIP_TAGS:
            for index in range(len(self.open_clips) - 1, -1, -1):
                item = self.open_clips[index]
                if item["tag"] == tag:
                    _, close_end = self._closing_span()
                    item["end"] = close_end
                    self.open_clips.pop(index)
                    break
        elif tag == "section" and self.current_track >= 0:
            close_start, close_end = self._closing_span()
            item = self.tracks[self.current_track]
            item["close_start"], item["close_end"], item["end"] = close_start, close_end, close_end
            self.current_track = -1


def _attribute_token_span(open_tag: str, name: str) -> tuple[int, int] | None:
    """Lex attributes without matching text inside quoted attribute values."""
    if not open_tag.startswith("<"):
        return None
    i = 1
    length = len(open_tag)
    while i < length and not open_tag[i].isspace() and open_tag[i] not in "/>":
        i += 1
    while i < length:
        while i < length and (open_tag[i].isspace() or open_tag[i] == "/"):
            i += 1
        if i >= length or open_tag[i] == ">":
            return None
        token_start = i
        while i < length and not open_tag[i].isspace() and open_tag[i] not in "=/>":
            i += 1
        if i == token_start:
            i += 1
            continue
        attr_name = open_tag[token_start:i]
        while i < length and open_tag[i].isspace():
            i += 1
        if i < length and open_tag[i] == "=":
            i += 1
            while i < length and open_tag[i].isspace():
                i += 1
            if i < length and open_tag[i] in {"'", '"'}:
                quote_char = open_tag[i]
                i += 1
                while i < length and open_tag[i] != quote_char:
                    i += 1
                if i < length:
                    i += 1
            else:
                while i < length and not open_tag[i].isspace() and open_tag[i] not in ">":
                    i += 1
        if attr_name.lower() == name.lower():
            return token_start, i
    return None


def _replace_html_attribute(open_tag: str, name: str, value: Any) -> str:
    """Update one HTML attribute while preserving all other raw attribute bytes."""
    if not re.fullmatch(r"[A-Za-z_:][A-Za-z0-9_.:-]*", name):
        raise FilmError("INVALID_ATTRIBUTE_NAME", f"非法 HTML 属性名：{name}", 422)
    span = _attribute_token_span(open_tag, name)
    if value is None or value is False:
        if span:
            start, end = span
            if start > 0 and open_tag[start - 1] in " \t":
                start -= 1
            return open_tag[:start] + open_tag[end:]
        return open_tag
    serialized = f'{name}="{html.escape(str(value), quote=True)}"'
    if span:
        return open_tag[:span[0]] + serialized + open_tag[span[1]:]
    close_at = open_tag.rfind(">")
    if close_at < 0:
        raise FilmError("SOURCE_SPAN_INVALID", "无法定位 HTML 开始标签结尾", 422)
    insert_at = close_at - 1 if close_at > 0 and open_tag[close_at - 1] == "/" else close_at
    return open_tag[:insert_at] + " " + serialized + open_tag[insert_at:]


def _expanded_line_range(source: str, start: int, end: int) -> tuple[int, int]:
    """Include a node's surrounding line only when it contains no other content."""
    line_start = source.rfind("\n", 0, start) + 1
    prefix = source[line_start:start]
    next_newline = source.find("\n", end)
    line_end = len(source) if next_newline < 0 else next_newline
    suffix = source[end:line_end]
    if not prefix.strip() and not suffix.strip():
        return line_start, len(source) if next_newline < 0 else next_newline + 1
    return start, end


def _serialize_clip_node(clip: dict) -> str:
    attrs = dict(clip.get("attrs") or {})
    attrs["id"] = clip["id"]
    tag = clip["tag"]
    opening = f"<{tag}{_serialize_attrs(attrs)}>"
    return opening if tag == "img" else opening + f"</{tag}>"


def _serialize_track_node(track: dict, child_indent: str) -> str:
    attrs = dict(track.get("attrs") or {})
    attrs["id"] = track["id"]
    pieces = [f"<section{_serialize_attrs(attrs)}>"]
    for clip in sorted(track.get("clips") or [], key=lambda c: _number(c["attrs"].get("at", 0), "at", 0)):
        pieces.append(child_indent + _serialize_clip_node(clip))
    pieces.append("</section>")
    return "\n".join(pieces)


def _line_insertion_point(source: str, tag_start: int) -> tuple[int, str]:
    line_start = source.rfind("\n", 0, tag_start) + 1
    prefix = source[line_start:tag_start]
    if not prefix.strip():
        return line_start, prefix
    return tag_start, ""


def _indent_at(source: str, tag_start: int) -> str:
    line_start = source.rfind("\n", 0, tag_start) + 1
    prefix = source[line_start:tag_start]
    return prefix if not prefix.strip() else ""


def _preserve_film_text(original_text: str, old_doc: dict, new_doc: dict) -> str | None:
    """Patch source spans for both attribute and structural edits.

    Existing untouched track/clip nodes are retained byte-for-byte. Deleted nodes
    lose only their own source range; added/moved clips and tracks are inserted as
    new nodes. Any ambiguous/unlocatable span returns None so the caller can fail
    closed or use the serializer fallback.
    """
    if _normalize_film_markers(old_doc.get("markers", [])) != _normalize_film_markers(new_doc.get("markers", [])):
        return None
    old_tracks = old_doc.get("tracks") or []
    new_tracks = new_doc.get("tracks") or []
    locator = _FilmSourceLocator(original_text)
    if (len(locator.tracks) != len(old_tracks)
            or any(len(locator.clips_by_track[i]) != len(track.get("clips") or [])
                   for i, track in enumerate(old_tracks))
            or locator.body_close_start is None):
        return None
    if any(track.get("close_start") is None or track.get("end") is None for track in locator.tracks):
        return None
    if any(item.get("end") is None for lane in locator.clips_by_track for item in lane):
        return None

    old_track_by_id = {track["id"]: track for track in old_tracks}
    new_track_by_id = {track["id"]: track for track in new_tracks}
    old_clip_by_id, old_owner = {}, {}
    new_clip_by_id, new_owner = {}, {}
    source_track_item = {}
    source_clip_item = {}
    for index, track in enumerate(old_tracks):
        source_track_item[track["id"]] = locator.tracks[index]
        for clip, item in zip(track.get("clips") or [], locator.clips_by_track[index]):
            old_clip_by_id[clip["id"]] = clip
            old_owner[clip["id"]] = track["id"]
            source_clip_item[clip["id"]] = item
    for track in new_tracks:
        for clip in track.get("clips") or []:
            new_clip_by_id[clip["id"]] = clip
            new_owner[clip["id"]] = track["id"]

    patches: dict[tuple[int, int], str] = {}
    insertions: dict[int, list[tuple[int, int, str]]] = {}
    removed_track_ids = set(old_track_by_id) - set(new_track_by_id)
    added_track_ids = set(new_track_by_id) - set(old_track_by_id)

    def add_patch(start: int, end: int, replacement_text: str) -> None:
        key = (start, end)
        if key in patches and patches[key] != replacement_text:
            raise FilmError("SOURCE_PATCH_CONFLICT", "多个编辑操作覆盖了同一处 HTML 文本", 422)
        patches[key] = replacement_text

    # Remove complete tracks first. Children inside a deleted parent must not emit
    # additional overlapping patches.
    for track_id in removed_track_ids:
        item = source_track_item[track_id]
        start, end = _expanded_line_range(original_text, item["start"], item["end"])
        add_patch(start, end, "")

    # Existing track headers can be updated without reserializing their contents.
    for track_id in set(old_track_by_id) & set(new_track_by_id):
        if track_id in removed_track_ids:
            continue
        old_track, new_track = old_track_by_id[track_id], new_track_by_id[track_id]
        item = source_track_item[track_id]
        old_attrs, new_attrs = old_track.get("attrs") or {}, new_track.get("attrs") or {}
        changed = [key for key in (set(old_attrs) | set(new_attrs)) if old_attrs.get(key) != new_attrs.get(key)]
        needs_id = bool(changed) and "id" not in item["attrs"]
        if changed or needs_id:
            token = item["open"]
            for key in sorted(changed):
                token = _replace_html_attribute(token, key, new_attrs.get(key))
            if needs_id:
                token = _replace_html_attribute(token, "id", track_id)
            add_patch(item["start"], item["open_end"], token)

    # Existing clip nodes: patch their attributes in-place, or remove nodes that
    # were deleted/moved. If their parent track is deleted, the parent removal wins.
    for clip_id, old_clip in old_clip_by_id.items():
        owner = old_owner[clip_id]
        if owner in removed_track_ids:
            continue
        item = source_clip_item[clip_id]
        if clip_id not in new_clip_by_id or new_owner[clip_id] != owner:
            start, end = _expanded_line_range(original_text, item["start"], item["end"])
            add_patch(start, end, "")
            continue
        new_clip = new_clip_by_id[clip_id]
        if old_clip["tag"] != new_clip["tag"]:
            return None
        old_attrs, new_attrs = old_clip.get("attrs") or {}, new_clip.get("attrs") or {}
        changed = [key for key in (set(old_attrs) | set(new_attrs)) if old_attrs.get(key) != new_attrs.get(key)]
        needs_id = bool(changed) and "id" not in item["attrs"]
        if changed or needs_id:
            token = item["open"]
            for key in sorted(changed):
                token = _replace_html_attribute(token, key, new_attrs.get(key))
            if needs_id:
                token = _replace_html_attribute(token, "id", clip_id)
            add_patch(item["start"], item["open_end"], token)

    def add_insertion(point: int, at: float, html_node: str, indent: str) -> None:
        insertions.setdefault(point, []).append((at, len(insertions.get(point, [])), indent + html_node))

    # Added tracks are emitted as a self-contained section, at their requested
    # document order, without touching the bytes of existing sections.
    new_track_positions = {track["id"]: i for i, track in enumerate(new_tracks)}
    for track_id in added_track_ids:
        track = new_track_by_id[track_id]
        index = new_track_positions[track_id]
        following = next((new_tracks[j]["id"] for j in range(index + 1, len(new_tracks))
                          if new_tracks[j]["id"] in source_track_item
                          and new_tracks[j]["id"] not in removed_track_ids), None)
        if following:
            anchor = source_track_item[following]["start"]
        else:
            anchor = locator.body_close_start
        point, indent = _line_insertion_point(original_text, anchor)
        existing_clip_indent = next(
            (_indent_at(original_text, source_clip_item[c["id"]]["start"])
             for c in track.get("clips") or []
             if c["id"] in source_clip_item and old_owner.get(c["id"]) == track_id),
            indent,
        )
        block = _serialize_track_node(track, existing_clip_indent or indent)
        add_insertion(point, float(index), block, indent)

    # Insert new or cross-track moved clips into an existing destination track.
    for clip_id, clip in new_clip_by_id.items():
        owner = new_owner[clip_id]
        if owner in added_track_ids:
            continue
        if clip_id in old_clip_by_id and old_owner[clip_id] == owner:
            continue
        if owner not in source_track_item or owner in removed_track_ids:
            return None
        new_track = new_track_by_id[owner]
        existing_candidates = []
        for candidate in new_track.get("clips") or []:
            candidate_id = candidate["id"]
            if candidate_id == clip_id or candidate_id not in source_clip_item:
                continue
            if old_owner.get(candidate_id) != owner or candidate_id not in new_clip_by_id:
                continue
            item = source_clip_item[candidate_id]
            if candidate.get("tag") != old_clip_by_id[candidate_id].get("tag"):
                return None
            candidate_at = _number(candidate.get("attrs", {}).get("at", 0), "at", 0)
            if candidate_at >= _number(clip.get("attrs", {}).get("at", 0), "at", 0):
                existing_candidates.append((candidate_at, item["start"], item))
        if existing_candidates:
            _, anchor, anchor_item = min(existing_candidates, key=lambda x: (x[0], x[1]))
            point, indent = _line_insertion_point(original_text, anchor)
        else:
            anchor_item = source_track_item[owner]
            point, indent = _line_insertion_point(original_text, anchor_item["close_start"])
        child_indent = next(
            (_indent_at(original_text, source_clip_item[c["id"]]["start"])
             for c in new_track.get("clips") or []
             if c["id"] in source_clip_item and old_owner.get(c["id"]) == owner),
            indent,
        )
        add_insertion(point, _number(clip.get("attrs", {}).get("at", 0), "at", 0),
                      _serialize_clip_node(clip), child_indent)

    # If a track is entirely new, all of its clips are already part of its block.
    # Group inserts at identical offsets, preserve temporal order, then splice the
    # original file right-to-left so earlier spans never shift.
    for point, entries in insertions.items():
        ordered = sorted(entries, key=lambda entry: (entry[0], entry[1]))
        block = "\n".join(entry[2] for entry in ordered) + "\n"
        if point > 0 and original_text[point - 1] != "\n":
            block = "\n" + block
        add_patch(point, point, block)

    result = original_text
    for (start, end), replacement_text in sorted(patches.items(), key=lambda item: (item[0][0], item[0][1]), reverse=True):
        result = result[:start] + replacement_text + result[end:]
    return result




def _validate_slip_source_bounds(project_id: str, doc: dict, normalized_ops: list[dict]) -> None:
    """Reject slip edits and video replacements beyond the actual media duration."""
    slip_ids = {
        str(op.get("clip") or "")
        for op in normalized_ops
        if isinstance(op, dict) and (
            op.get("op") == "slip"
            or (op.get("op") == "replace_unmatched" and op.get("tag") == "video")
        )
    }
    if not slip_ids:
        return

    from video_director import prober

    clips = {
        clip["id"]: clip
        for track in doc.get("tracks", [])
        for clip in track.get("clips", [])
    }
    for clip_id in sorted(slip_ids):
        clip = clips.get(clip_id)
        if clip is None:
            # A compound edit may subsequently remove the slipped clip; no invalid
            # source range remains in the committed document in that case.
            continue
        if clip["tag"] not in {"video", "audio"}:
            raise FilmError("SLIP_MEDIA_UNSUPPORTED", f"片段 {clip_id} 不支持源区间滑移", 422)
        src = str((clip.get("attrs") or {}).get("src") or "")
        source_in, source_out = _source_range(src)
        if source_out is None or source_in < 0:
            raise FilmError("SOURCE_RANGE_REQUIRED", f"滑移后的片段 {clip_id} 缺少合法源时间区间", 422)
        path = media_path_for_src(project_id, src)
        try:
            probe = prober.probe_media(str(path))
        except prober.ProbeError as exc:
            raise FilmError("SOURCE_PROBE_FAILED", f"无法验证片段 {clip_id} 的素材时长：{exc}", 422) from None
        if clip["tag"] == "video" and not probe.has_video_stream:
            raise FilmError("VIDEO_STREAM_MISSING", f"视频片段 {clip_id} 指向的素材没有视频流", 422)
        if clip["tag"] == "audio" and not probe.has_audio_stream:
            raise FilmError("AUDIO_STREAM_MISSING", f"音频片段 {clip_id} 指向的素材没有音频流", 422)
        if probe.duration is None or not math.isfinite(float(probe.duration)) or float(probe.duration) <= 0:
            raise FilmError("SOURCE_DURATION_UNKNOWN", f"无法确认片段 {clip_id} 的真实素材时长，已拒绝滑移", 422)
        if source_out > float(probe.duration) + 0.05:
            raise FilmError(
                "SOURCE_RANGE_OUT_OF_BOUNDS",
                f"滑移后片段 {clip_id} 的源出点 {source_out:.3f}s 超出素材时长 {float(probe.duration):.3f}s",
                422,
            )


def _validate_trim_source_bounds(
    project_id: str, before_doc: dict, after_doc: dict, normalized_ops: list[dict],
) -> None:
    """Permit source extension only when the real media duration proves it is safe."""
    trim_ids = {
        str(op.get("clip") or "")
        for op in normalized_ops
        if isinstance(op, dict) and op.get("op") == "trim"
    }
    if not trim_ids:
        return
    from video_director import prober

    def clips_by_id(doc: dict) -> dict[str, dict]:
        return {
            clip["id"]: clip
            for track in doc.get("tracks", [])
            for clip in track.get("clips", [])
        }

    old_clips, new_clips = clips_by_id(before_doc), clips_by_id(after_doc)
    for clip_id in sorted(trim_ids):
        clip = new_clips.get(clip_id)
        if clip is None or clip.get("tag") not in {"video", "audio"}:
            continue
        src = str((clip.get("attrs") or {}).get("src") or "")
        source_in, source_out = _source_range(src)
        old = old_clips.get(clip_id)
        if old is not None:
            old_src = str((old.get("attrs") or {}).get("src") or "")
            old_in, old_out = _source_range(old_src)
            expanded = source_in < old_in - 0.001 or (
                source_out is not None and (old_out is None or source_out > old_out + 0.001)
            )
            if not expanded:
                continue
        path = media_path_for_src(project_id, src)
        try:
            probe = prober.probe_media(str(path))
        except Exception as exc:
            raise FilmError(
                "SOURCE_PROBE_FAILED",
                f"无法验证片段 {clip_id} 的真实素材时长，已拒绝扩展源区间：{str(exc)[:240]}",
                422,
            ) from None
        if clip["tag"] == "video" and not probe.has_video_stream:
            raise FilmError("VIDEO_STREAM_MISSING", f"视频片段 {clip_id} 指向的素材没有视频流", 422)
        if clip["tag"] == "audio" and not probe.has_audio_stream:
            raise FilmError("AUDIO_STREAM_MISSING", f"音频片段 {clip_id} 指向的素材没有音频流", 422)
        if probe.duration is None or not math.isfinite(float(probe.duration)) or float(probe.duration) <= 0:
            raise FilmError(
                "SOURCE_DURATION_UNKNOWN", f"无法确认片段 {clip_id} 的真实素材时长，已拒绝扩展源区间", 422
            )
        if source_out is None or source_in < -0.001 or source_out > float(probe.duration) + 0.05:
            raise FilmError(
                "SOURCE_RANGE_OUT_OF_BOUNDS",
                f"片段 {clip_id} 的源区间 {source_in:.3f}–"
                f"{source_out if source_out is not None else '未知'}s 超出素材时长 {float(probe.duration):.3f}s",
                422,
            )


_REPLACE_MEDIA_TARGET_ASSET_TAG = {"video": "video", "audio": "audio", "img": "img", "iframe": "img"}
_REPLACE_MEDIA_ALLOWED_KEYS = {"op", "clip", "asset_id", "source_in"}


def _probe_replace_media_duration(project_id: str, src: str, target_tag: str) -> float:
    """Trust only the real replacement asset duration for source-range checks."""
    from video_director import prober

    path = media_path_for_src(project_id, src)
    try:
        probe = prober.probe_media(str(path))
    except prober.ProbeError as exc:
        raise FilmError("SOURCE_PROBE_FAILED", f"无法验证替换素材的真实时长：{exc}", 422) from None
    if target_tag == "video" and not probe.has_video_stream:
        raise FilmError("VIDEO_STREAM_MISSING", "替换视频素材没有视频流", 422)
    if target_tag == "audio" and not probe.has_audio_stream:
        raise FilmError("AUDIO_STREAM_MISSING", "替换音频素材没有音频流", 422)
    if probe.duration is None or not math.isfinite(float(probe.duration)) or float(probe.duration) <= 0:
        raise FilmError("SOURCE_DURATION_UNKNOWN", "无法确认替换素材的真实时长", 422)
    return float(probe.duration)


def _prepare_replace_media_ops(
    project_id: str, document: dict, ops: list[dict], source_label: str,
) -> list[dict]:
    """Resolve a user-selected library asset into one atomic in-place media replacement."""
    if not isinstance(ops, list):
        return ops
    media_ops = [op for op in ops if isinstance(op, dict) and op.get("op") == "replace_media"]
    if not media_ops:
        return ops
    if source_label != "studio":
        raise FilmError(
            "REPLACE_MEDIA_REQUIRES_USER_ACTION",
            "matched clip media replacement is available only through an explicit Studio edit",
            403,
        )
    if len(ops) != 1 or len(media_ops) != 1:
        raise FilmError(
            "REPLACE_MEDIA_MUST_BE_ATOMIC",
            "replace_media must be the only operation in its transaction",
            422,
        )
    op = ops[0]
    forbidden = sorted(set(op) - _REPLACE_MEDIA_ALLOWED_KEYS)
    if forbidden:
        raise FilmError(
            "REPLACE_MEDIA_ASSET_INVALID",
            "clients must select an asset ID only; internal media descriptors and reserved fields are not accepted",
            422,
        )
    target_id = str(op.get("clip") or "")
    track, target = _find_clip(document, target_id)
    _ensure_unlocked(track, target)
    target_tag = target.get("tag")
    expected_asset_tag = _REPLACE_MEDIA_TARGET_ASSET_TAG.get(target_tag)
    if expected_asset_tag is None:
        raise FilmError(
            "REPLACE_MEDIA_TARGET_INVALID",
            "replace_media target must be a matched video, audio, image or iframe clip",
            422,
        )
    target_attrs = target.get("attrs")
    if not isinstance(target_attrs, dict):
        raise FilmError("REPLACE_MEDIA_TARGET_INVALID", "target clip attributes are malformed", 422)
    target_src = str(target_attrs.get("src") or "")
    try:
        target_src_in, target_src_out = _source_range(target_src)
        target_duration = clip_duration(target)
    except FilmError:
        raise FilmError(
            "REPLACE_MEDIA_TARGET_INVALID",
            f"target clip {target_id} has a malformed source range or speed",
            422,
        ) from None
    if target_src_out is None or target_src_out <= target_src_in:
        raise FilmError(
            "REPLACE_MEDIA_TARGET_INVALID",
            f"target clip {target_id} has no explicit source range",
            422,
        )
    if target_duration is None or not math.isfinite(float(target_duration)) or target_duration <= 0:
        raise FilmError(
            "REPLACE_MEDIA_TARGET_INVALID",
            f"target clip {target_id} has no positive timeline duration",
            422,
        )
    target_speed = (
        _number(target_attrs.get("speed", 1), "speed", 0.25, 4)
        if target_tag in {"video", "audio"} else 1.0
    )
    at = _number(target_attrs.get("at", 0), "at", 0)
    asset_id = str(op.get("asset_id") or "").strip()
    if not asset_id:
        raise FilmError("ASSET_ID_REQUIRED", "replacement requires a real asset ID", 400)
    source_in = _number(op.get("source_in", 0), "source_in", 0)
    resolved = library_asset_clip(project_id, asset_id, at, still_duration=target_duration)
    resolved_tag = resolved.get("tag") if isinstance(resolved, dict) else None
    if resolved_tag not in {"video", "audio", "img"}:
        raise FilmError("REPLACE_MEDIA_ASSET_INVALID", "asset resolver returned invalid media type", 422)
    if resolved_tag != expected_asset_tag:
        raise FilmError(
            "REPLACE_MEDIA_ASSET_TYPE_MISMATCH",
            f"{target_tag} clip can only be replaced by a {expected_asset_tag} asset",
            422,
        )
    resolved_attrs = resolved.get("attrs")
    if not isinstance(resolved_attrs, dict):
        raise FilmError("REPLACE_MEDIA_ASSET_INVALID", "asset resolver returned invalid clip attributes", 422)
    resolved_attrs = copy.deepcopy(resolved_attrs)
    _reject_client_data_link(resolved_attrs, "replace_media")
    if str(resolved_attrs.get("data-asset-id") or "").strip() != asset_id:
        raise FilmError("REPLACE_MEDIA_ASSET_ID_MISMATCH", "asset resolver returned a different asset ID", 422)
    resolved_src = _validate_src_syntax(resolved_attrs.get("src"))
    base_src = resolved_src.split("#", 1)[0]
    if expected_asset_tag == "img":
        if abs(source_in) > 0.001:
            raise FilmError("REPLACE_MEDIA_SOURCE_RANGE_INVALID", "image replacement source_in must be zero", 422)
        source_in = 0.0
        new_src = _validate_src_syntax(f"{base_src}#t=0,{_fmt(target_duration)}")
    else:
        asset_duration = _probe_replace_media_duration(project_id, base_src, target_tag)
        source_span = target_duration * target_speed
        source_out = source_in + source_span
        if source_out <= source_in + 0.001:
            raise FilmError("REPLACE_MEDIA_SOURCE_RANGE_INVALID", "replacement source span must be positive", 422)
        if source_out > asset_duration + 0.001:
            raise FilmError(
                "REPLACE_MEDIA_SOURCE_RANGE_UNAVAILABLE",
                "selected asset does not contain the required source interval",
                422,
            )
        new_src = _validate_src_syntax(_with_source_range(base_src, source_in, source_out))
    replacement = {
        "id": target_id,
        "tag": target_tag,
        "attrs": {"src": new_src, "data-asset-id": asset_id},
    }
    return [{
        "op": "replace_media",
        "clip": target_id,
        "asset_id": asset_id,
        "source_in": _fmt(source_in),
        "replacement": replacement,
        "_validated_asset": True,
    }]


def _prepare_unmatched_replacement_ops(
    project_id: str, document: dict, ops: list[dict], source_label: str,
) -> list[dict]:
    """Resolve a user-selected library asset into one atomic unmatched replacement."""
    if not isinstance(ops, list):
        return ops
    replacement_ops = [op for op in ops if isinstance(op, dict) and op.get("op") == "replace_unmatched"]
    if not replacement_ops:
        return ops
    if source_label != "studio":
        raise FilmError("UNMATCHED_REPLACEMENT_REQUIRES_USER_ACTION", "unmatched replacement is available only through an explicit Studio edit", 403)
    if len(ops) != 1 or len(replacement_ops) != 1:
        raise FilmError("UNMATCHED_REPLACEMENT_MUST_BE_ATOMIC", "replace_unmatched must be the only operation in its transaction", 422)
    op = ops[0]
    if "replacement" in op or "_validated_asset" in op:
        raise FilmError("UNMATCHED_REPLACEMENT_ASSET_INVALID", "clients must select an asset ID, not submit an internal media descriptor", 422)
    target_id = str(op.get("clip") or "")
    track, target = _find_clip(document, target_id)
    _ensure_unlocked(track, target)
    if target.get("tag") != "unmatched":
        raise FilmError("UNMATCHED_REPLACEMENT_TARGET_INVALID", "replacement target must be an unmatched slot", 422)
    target_issues = unmatched_slot_issues(target)
    if target_issues:
        raise FilmError("UNMATCHED_SLOT_INVALID", "; ".join(target_issues), 422)
    target_attrs = target["attrs"]
    at = _number(target_attrs.get("at", 0), "at", 0)
    duration = clip_duration(target)
    if duration is None or duration <= 0:
        raise FilmError("INVALID_UNMATCHED_DURATION", "replacement requires a positive explicit unmatched duration", 422)
    asset_id = str(op.get("asset_id") or "").strip()
    if not asset_id:
        raise FilmError("ASSET_ID_REQUIRED", "replacement requires a real asset ID", 400)
    source_in = _number(op.get("source_in", 0), "source_in", 0)
    resolved = library_asset_clip(project_id, asset_id, at, still_duration=duration)
    tag = resolved.get("tag")
    if tag not in {"video", "img"}:
        raise FilmError("UNMATCHED_REPLACEMENT_ASSET_TYPE_UNSUPPORTED", "only video and image assets can resolve a shot requirement", 422)
    asset_duration = _number(resolved.get("duration"), "asset duration", 0.001)
    if tag == "img":
        if source_in > 0.001:
            raise FilmError("UNMATCHED_REPLACEMENT_SOURCE_RANGE_INVALID", "image replacement source-in must be zero", 422)
        source_in = 0.0
        source_out = duration
    else:
        source_out = source_in + duration
        if source_out > asset_duration + 0.001:
            raise FilmError("UNMATCHED_REPLACEMENT_SOURCE_RANGE_UNAVAILABLE", "selected video does not contain the requested source interval", 422)
        source_out = min(source_out, asset_duration)
    resolved_attrs = resolved.get("attrs")
    if not isinstance(resolved_attrs, dict):
        raise FilmError("UNMATCHED_REPLACEMENT_ASSET_INVALID", "asset resolver returned invalid clip attributes", 422)
    resolved_attrs = copy.deepcopy(resolved_attrs)
    _reject_client_data_link(resolved_attrs, "replace_unmatched")
    if str(resolved_attrs.get("data-asset-id") or "").strip() != asset_id:
        raise FilmError("UNMATCHED_REPLACEMENT_ASSET_ID_MISMATCH", "asset resolver returned a different asset ID", 422)
    src = _validate_src_syntax(resolved_attrs.get("src"))
    source_start, source_end = _source_range(src)
    if source_end is None or source_in < source_start - 0.001 or source_out > source_end + 0.001:
        raise FilmError("UNMATCHED_REPLACEMENT_SOURCE_RANGE_UNAVAILABLE", "selected source interval is outside the resolved asset range", 422)
    resolved_attrs["src"] = _with_source_range(src, source_in, source_out)
    resolved_attrs["at"] = _fmt(at)
    resolved_attrs["id"] = target_id
    replacement = {"id": target_id, "tag": tag, "attrs": resolved_attrs}
    prepared = dict(op)
    prepared["asset_id"] = asset_id
    prepared["source_in"] = _fmt(source_in)
    prepared["replacement"] = replacement
    prepared["_validated_asset"] = True
    return [prepared]


def edit_project_film(
    project_id: str, base: str | None, ops: list[dict], *,
    require_base: bool = False, source: str = "api",
) -> dict:
    pid = validate_project_id(project_id)
    source_label = str(source or "api").strip()[:80] or "api"
    with project_lock(pid):
        _recover_film_transaction(pid)
        current = read_project_film(pid)
        if not current["exists"]:
            raise FilmError("FILM_NOT_INITIALIZED", "当前项目还没有 film.html，请先初始化影片文档", 409)
        if require_base and base != current["rev"]:
            raise FilmError("REVISION_CONFLICT", "影片文档已变化；该 AI 提案已过期，请重新生成提案。", 409)
        original_doc = current["doc"]
        prepared_ops = _prepare_unmatched_replacement_ops(pid, original_doc, ops, source_label)
        prepared_ops = _prepare_replace_media_ops(pid, original_doc, prepared_ops, source_label)
        doc, normalized = apply_ops(original_doc, prepared_ops, allow_source_extension=True)
        _validate_slip_source_bounds(pid, doc, normalized)
        _validate_trim_source_bounds(pid, original_doc, doc, normalized)
        updated = _preserve_film_text(current["text"], original_doc, doc)
        if updated is not None:
            # Source-span patching is an optimization, never the authority. A
            # structurally changed document must round-trip to the exact edited
            # model; otherwise a missed insertion span could return HTTP 200 while
            # silently leaving film.html at the previous revision.
            try:
                preserved_doc = parse_film(updated)
            except FilmError:
                updated = None
            else:
                if preserved_doc != doc:
                    updated = None
        if updated is None:
            updated = serialize_film(doc)
        # Both the source-preserving patch and the canonical serializer are
        # untrusted until they round-trip to the exact operation result. A
        # syntactically valid but semantically incomplete write must never be
        # committed as HTTP 200 with an unchanged or partial FilmDocument.
        try:
            round_tripped_doc = parse_film(updated)
        except FilmError:
            raise
        if not _film_document_roundtrip_matches(doc, round_tripped_doc):
            raise FilmError(
                "FILM_SERIALIZATION_MISMATCH",
                "影片文档序列化后与编辑结果不一致；拒绝提交不完整的 revision。",
                500,
            )
        new_revision = revision_of(updated)
        unchanged_edit = new_revision == current["rev"]
        if unchanged_edit:
            # 值没变的编辑（把字段设成它已有值等）序列化后文本与原文完全相同。
            # 不写事务、不进撤销历史、不改文件——但必须如实标 unchanged：
            # 前端只按 ops.length 报「已保存 N 项编辑」，不标的话用户会看到成功
            # 提示而 film.html 一个字节都没变（静默失败的经典形态）。
            # 写一个 before_rev == after_rev 的 transaction journal 更糟：
            # 崩溃恢复会拿到一个前后相同的待恢复事务。
            return {"ok": True, "project_id": pid, "rev": new_revision, "base": base,
                    "rebased": bool(base and base != current["rev"]),
                    "unchanged": True,
                    "document": doc, "ops": normalized, "source": source_label}
        history = _history_read(pid)
        history["past"].append({"before": current["text"], "after": updated,
                                "before_rev": current["rev"], "after_rev": new_revision,
                                "source": source_label, "ops": normalized})
        history["past"] = history["past"][-200:]
        history["future"] = []
        _commit_film_transaction(pid, current["text"], updated, history)
        return {"ok": True, "project_id": pid, "rev": new_revision, "base": base,
                "rebased": bool(base and base != current["rev"]),
                "unchanged": False,
                "document": doc, "ops": normalized, "source": source_label}


def undo_redo_project_film(project_id: str, base: str | None, action: str) -> dict:
    pid = validate_project_id(project_id)
    if action not in {"undo", "redo"}:
        raise FilmError("INVALID_HISTORY_ACTION", "action 必须是 undo 或 redo")
    with project_lock(pid):
        _recover_film_transaction(pid)
        current = read_project_film(pid)
        if not current["exists"]:
            raise FilmError("FILM_NOT_INITIALIZED", "当前项目还没有 film.html", 409)
        if base is not None and base != current["rev"]:
            raise FilmError(
                "REVISION_CONFLICT",
                "影片 revision 已变化；本次撤销/重做未执行，请重新载入后重试。",
                409,
            )
        history = _history_read(pid)
        source, destination = (history["past"], history["future"]) if action == "undo" else (history["future"], history["past"])
        if not source:
            raise FilmError("NOTHING_TO_UNDO" if action == "undo" else "NOTHING_TO_REDO",
                            "没有可撤销的编辑" if action == "undo" else "没有可重做的编辑", 409)
        entry = source[-1]
        expected = entry["after_rev"] if action == "undo" else entry["before_rev"]
        if current["rev"] != expected:
            raise FilmError("HISTORY_CONFLICT", "影片已被外部修改；请重新载入以避免覆盖外部编辑", 409)
        text = entry["before"] if action == "undo" else entry["after"]
        parse_film(text)
        source.pop()
        destination.append(entry)
        _commit_film_transaction(pid, current["text"], text, history)
        return {"ok": True, "project_id": pid, "rev": revision_of(text), "document": parse_film(text), "action": action}


def media_path_for_src(project_id: str, src: str) -> Path:
    pid = validate_project_id(project_id)
    raw = unquote(str(src or "")).strip().split("#", 1)[0]
    if (not raw or raw.startswith(("/", "\\")) or "\\" in raw
            or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw) or raw.startswith("//")):
        raise FilmError("INVALID_MEDIA_PATH", "影片素材必须是存储范围内的相对文件路径", 403)
    candidate = _assert_media_path_allowed(pid, _project_root(pid) / raw)
    if not candidate.is_file():
        raise FilmError("MEDIA_NOT_FOUND", f"影片素材文件不存在：{raw}", 404)
    return candidate


def _safe_storage_uri(project_id: str, source_file: str | Path) -> str:
    root = _project_root(project_id)
    composer_root = config.composer_storage_root().resolve()
    p = Path(source_file)
    if not p.is_absolute():
        candidates = [root / p, composer_root / p, composer_root.parent / p]
        p = next((candidate.resolve() for candidate in candidates if candidate.is_file()), candidates[0].resolve())
    else:
        p = p.resolve()
    p = _assert_media_path_allowed(project_id, p)
    if not p.is_file():
        raise FilmError("ASSET_NOT_FOUND", f"素材文件不存在：{p.name}", 422)
    return quote(os.path.relpath(p, root).replace("\\", "/"), safe="/-._~")


def _library_asset_entry(project_id: str, asset_id: str) -> tuple[str, str, dict, str, Any, str]:
    """Resolve one approved library/project asset entry to trusted server-side data."""
    pid = validate_project_id(project_id)
    aid = str(asset_id or "").strip()
    if not aid or len(aid) > 160:
        raise FilmError("ASSET_ID_REQUIRED", "缺少有效的素材 ID", 400)
    entry = None
    try:
        from video_director import asset_catalog as vd_assets
        entry = vd_assets.get_asset(aid)
    except Exception:
        entry = None
    if entry is None:
        root = config.composer_storage_root()
        if root.is_dir():
            for folder in root.iterdir():
                manifest_path = folder / "assets" / "manifest.json"
                if not folder.is_dir() or not manifest_path.is_file():
                    continue
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(manifest, list):
                    continue
                for item in manifest:
                    if isinstance(item, dict) and str(item.get("id") or item.get("asset_id") or "") == aid:
                        entry = dict(item)
                        entry["asset_id"] = aid
                        break
                if entry is not None:
                    break
    if not isinstance(entry, dict):
        raise FilmError("ASSET_NOT_FOUND", f"素材库中不存在素材：{aid}", 404)
    kind = str(entry.get("type") or "").lower()
    if kind not in {"video", "image", "audio"}:
        raise FilmError("ASSET_TYPE_UNSUPPORTED", f"素材类型 {kind or 'unknown'} 暂不支持直接加入时间线", 422)
    file_value = entry.get("file") or entry.get("path") or ""
    if not file_value:
        raise FilmError("ASSET_FILE_MISSING", f"素材 {aid} 没有可用文件路径", 422)
    src_uri = _safe_storage_uri(pid, file_value)
    return pid, aid, entry, kind, file_value, src_uri


def _probed_video_duration(project_id: str, src_uri: str) -> float:
    """Trust only the real media duration when a source interval is requested."""
    from video_director import prober
    path = media_path_for_src(project_id, src_uri)
    try:
        probe = prober.probe_media(str(path))
    except prober.ProbeError as exc:
        raise FilmError("SOURCE_PROBE_FAILED", f"无法验证素材 {Path(src_uri).name} 的真实时长：{exc}", 422) from None
    if not probe.has_video_stream:
        raise FilmError("VIDEO_STREAM_MISSING", "所选素材没有视频流，不能作为视频源区间插入", 422)
    if probe.duration is None or not math.isfinite(float(probe.duration)) or float(probe.duration) <= 0:
        raise FilmError("SOURCE_DURATION_UNKNOWN", "无法确认素材的真实时长，已拒绝源区间插入", 422)
    return float(probe.duration)


def _validated_source_range(
    asset_duration: float, source_in: Any, source_out: Any, fps: Any,
) -> tuple[float, float]:
    """Validate a browser-requested source range against the server-probed duration."""
    start = _number(0 if source_in is None else source_in, "source_in", 0)
    end = _number(asset_duration if source_out is None else source_out, "source_out", 0)
    if end <= start + 0.001:
        raise FilmError("INVALID_SOURCE_RANGE", "source_out 必须大于 source_in", 422)
    if end > asset_duration + 0.05:
        raise FilmError(
            "SOURCE_RANGE_OUT_OF_BOUNDS",
            f"源出点 {end:.3f}s 超出素材时长 {asset_duration:.3f}s",
            422,
        )
    if fps is not None:
        rate = _number(fps, "fps", 1, 60)
        start = round(start * rate) / rate
        end = round(end * rate) / rate
        if end > asset_duration + 0.001:
            end = asset_duration
        if end <= start + 0.0005:
            raise FilmError("INVALID_SOURCE_RANGE", "帧对齐后源区间为空，请重新标记入点/出点", 422)
    return start, end


def library_asset_info(project_id: str, asset_id: str) -> dict:
    """Read-only metadata for the Studio Source Monitor; no timeline write."""
    pid, aid, entry, kind, file_value, src_uri = _library_asset_entry(project_id, asset_id)
    if kind == "audio":
        raise FilmError("ASSET_TYPE_UNSUPPORTED", "源监视器只支持视频或图片素材", 422)
    title = str(entry.get("description") or Path(str(file_value)).name)[:200]
    if kind == "image":
        duration = None
    else:
        duration = _probed_video_duration(pid, src_uri)
    return {
        "ok": True,
        "project_id": pid,
        "asset_id": aid,
        "kind": "image" if kind == "image" else "video",
        "title": title,
        "duration": duration,
        "src": src_uri,
        "url": "/api/editor/film/media?" + urlencode({"project_id": pid, "src": src_uri}),
    }


def library_asset_clip(
    project_id: str, asset_id: str, at: float, still_duration: float = 5.0, *,
    source_in: Any = None, source_out: Any = None, fps: Any = None,
) -> dict:
    """Resolve an approved library/project asset into a safe film clip descriptor.

    Optional source_in/source_out (video only) are validated against the real
    media duration, never against a browser-supplied duration. Images accept
    only source_in==0 and source_out==still_duration.
    """
    pid, aid, entry, kind, file_value, src_uri = _library_asset_entry(project_id, asset_id)
    at_value = _fmt(_number(at, "at", 0))
    if kind == "image":
        duration = _number(still_duration, "图片片段时长", 0.25, 600)
        tag = "img"
        if source_in is not None and abs(_number(source_in, "source_in", 0)) > 0.001:
            raise FilmError("INVALID_SOURCE_RANGE", "图片素材的 source_in 必须为 0", 422)
        if source_out is not None and abs(_number(source_out, "source_out", 0) - duration) > 0.001:
            raise FilmError("INVALID_SOURCE_RANGE", "图片素材的 source_out 必须等于静帧时长", 422)
        src_start, src_end = 0.0, duration
    else:
        tag = "audio" if kind == "audio" else "video"
        if source_in is not None or source_out is not None:
            if kind != "video":
                raise FilmError("ASSET_TYPE_UNSUPPORTED", "只有视频素材支持源区间插入", 422)
            asset_duration = _probed_video_duration(pid, src_uri)
            src_start, src_end = _validated_source_range(asset_duration, source_in, source_out, fps)
            duration = src_end - src_start
        else:
            duration = _number(entry.get("duration"), "素材时长", 0.001)
            src_start, src_end = 0.0, duration
    clip_id = "clip-" + hashlib.sha1(f"{aid}|{time.time_ns()}".encode("utf-8")).hexdigest()[:16]
    attrs = {"id": clip_id, "src": f"{src_uri}#t={_fmt(src_start)},{_fmt(src_end)}", "at": at_value,
             "title": str(entry.get("description") or Path(str(file_value)).name)[:200], "data-asset-id": aid}
    if tag in {"video", "audio"}:
        attrs["volume"] = "1"
    if tag == "audio":
        attrs["data-role"] = str(entry.get("type") or "audio")
    return {"id": clip_id, "tag": tag, "attrs": attrs, "asset_id": aid, "duration": duration}


def _subtitle_page(width: int, height: int, duration: float, cues: list[dict], style: dict | None) -> str:
    data = json.dumps(cues, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    opts = style or {}
    absolute_size = opts.get("font_size", opts.get("fontSize"))
    if absolute_size is None:
        relative_size = _number(opts.get("size", 1.0), "subtitle style size", 0.01, 20)
        requested_size = 54 * relative_size
    else:
        requested_size = _number(absolute_size, "subtitle font size", 1, 1000)
    font_size = int(max(12, min(160, requested_size)))
    max_lines_raw = opts.get("max_lines", opts.get("maxLines", 0))
    if max_lines_raw in (None, ""):
        max_lines_raw = 0
    max_lines_number = _number(max_lines_raw, "subtitle max_lines", 0, 8)
    if not max_lines_number.is_integer():
        raise FilmError("INVALID_SUBTITLE_MAX_LINES", "subtitle max_lines 必须是整数", 422)
    max_lines = int(max_lines_number)
    line_limit_css = (
        f"display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:{max_lines};overflow:hidden;"
        if max_lines else ""
    )
    display_mode = "-webkit-box" if max_lines else "block"

    color = str(opts.get("color") or "#FFFFFF")
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        color = "#FFFFFF"
    stroke_color = str(opts.get("stroke_color") or "#000000")
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", stroke_color):
        stroke_color = "#000000"
    stroke_width = int(max(0, min(12, _number(opts.get("stroke_width", 2), "subtitle stroke width", 0, 12))))

    background_css = ""
    background = str(opts.get("background") or "")
    background_match = re.fullmatch(r"#([0-9a-fA-F]{6})(?:@([0-9]*\.?[0-9]+))?", background)
    if background_match:
        raw_hex = background_match.group(1)
        alpha = _number(
            background_match.group(2) if background_match.group(2) is not None else opts.get("background_opacity", 0.5),
            "subtitle background opacity", 0, 1,
        )
        red, green, blue = (int(raw_hex[i:i + 2], 16) for i in (0, 2, 4))
        background_css = f"background-color:rgba({red},{green},{blue},{_fmt(alpha)});padding:0.12em 0.24em;border-radius:0.12em;"

    max_width = _number(opts.get("max_width", 0.9), "subtitle max_width", 0.3, 1.0) * 100
    # Preserve the legacy 10% edge margin when safe_zone is absent (0.8 safe
    # area). When Composition explicitly supplies safe_zone, compile its
    # vertical inset into subtitle positioning rather than merely archiving it.
    safe_zone = _number(opts.get("safe_zone", 0.8), "subtitle safe_zone", 0.5, 1.0)
    alignment = str(opts.get("alignment") or "center")
    if alignment not in {"left", "center", "right"}:
        alignment = "center"
    position = str(opts.get("position") or "bottom")
    margin = int(round(max(0, min(height - 10, height * (1.0 - safe_zone) / 2.0))))
    if position == "top":
        position_css, base_transform = f"top:{margin}px;bottom:auto;", "translateX(-50%)"
    elif position == "center":
        position_css, base_transform = "top:50%;bottom:auto;", "translate(-50%,-50%)"
    else:
        position_css, base_transform = f"bottom:{margin}px;top:auto;", "translateX(-50%)"

    font_name = str(opts.get("font") or "")
    if re.fullmatch(r"[A-Za-z0-9 _-]{1,80}", font_name):
        font_family = f'"{font_name}","WenQuanYi Micro Hei",sans-serif'
    else:
        font_family = 'Arial,"WenQuanYi Micro Hei",sans-serif'
    animation = str(opts.get("animation") or "none")
    if animation not in {"none", "fade", "pop_spring"}:
        animation = "none"

    return f'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width={width},height={height}"><style>
html,body{{margin:0;width:100%;height:100%;overflow:hidden;background:transparent}}#stage{{position:relative;width:{width}px;height:{height}px;pointer-events:none}}
#caption{{position:absolute;left:50%;width:{_fmt(max_width)}%;max-width:{_fmt(max_width)}%;box-sizing:border-box;{position_css}transform:{base_transform};text-align:{alignment};font-family:{font_family};font-size:{font_size}px;font-weight:700;color:{color};-webkit-text-stroke:{stroke_width}px {stroke_color};text-shadow:0 2px 4px rgba(0,0,0,.9);{background_css}{line_limit_css}white-space:pre-wrap;line-height:1.25}}
</style></head><body><div id="stage"><div id="caption"></div></div><script>
const cues={data};const caption=document.getElementById('caption');
const baseTransform="{base_transform}";const animation="{animation}";
window.film={{width:{width},height:{height},duration:{_fmt(duration)},frame(t){{
  const active=cues.filter(c=>Number(c.start)<=t&&t<Number(c.end));
  caption.textContent=active.map(c=>String(c.text||'')).join('\\\\n');
  caption.style.display=active.length?'{display_mode}':'none';
  let alpha=1;let transform=baseTransform;
  if(active.length){{
    const start=Math.min(...active.map(c=>Number(c.start)||0));
    if(animation==='fade'){{
      const trackStart=Math.min(...cues.map(c=>Number(c.start)||0));
      const trackEnd=Math.max(...cues.map(c=>Number(c.end)||0));
      const edge=Math.min(0.2,Math.max(0.04,(trackEnd-trackStart)/2));
      alpha=Math.min(1,Math.max(0,(t-trackStart)/edge),Math.max(0,(trackEnd-t)/edge));
    }}else if(animation==='pop_spring'){{
      const p=Math.max(0,Math.min(1,(t-start)/0.28));const eased=1-Math.pow(1-p,3);
      transform=baseTransform+' scale('+(0.82+0.18*eased)+')';
    }}
  }}
  caption.style.opacity=String(alpha);caption.style.transform=transform;
}}}};
window.film.frame(0);
window.addEventListener('message',function(event){{
  if(event.source!==parent||!event.data||event.data.type!=='film-time')return;
  const t=Number(event.data.time);
  if(!Number.isFinite(t))return;
  const current=Math.max(0,Math.min(window.film.duration,t));
  window.film.frame(current);
  // 离线渲染会给本页注入受控 RAF（film-frame 桥），但字幕页走 legacy film-time
  // 协议，受控 RAF 队列无人 flush——若用 requestAnimationFrame 延迟回 ready，
  // 回调永不触发，渲染报「字幕页未确认指定帧」。改用 setTimeout 宏任务：
  // 不被受控 RAF 拦截，正常触发，且给浏览器一个宏任务周期完成 DOM 绘制。
  setTimeout(function(){{
    parent.postMessage({{type:'film-time:ready',time:current}},'*');
  }},0);
}});
</script></body></html>'''




def _watermark_page(width: int, height: int, duration: float, watermark: dict,
                    image_src: str | None = None) -> str:
    anchor = str(watermark.get("anchor") or "bottom_right")
    if anchor not in _FILM_ANCHORS:
        raise FilmError("INVALID_WATERMARK_ANCHOR", f"水印 anchor 不支持：{anchor}", 422)
    anchor_x, anchor_y = _FILM_ANCHORS[anchor]
    safe_area = _number(watermark.get("safe_area", 32), "watermark safe_area", 0, 200)
    offset_x = _number(watermark.get("offset_x", 0), "watermark offset_x")
    offset_y = _number(watermark.get("offset_y", 0), "watermark offset_y")
    opacity = _number(watermark.get("opacity", 0.75), "watermark opacity", 0, 1)
    scale = _number(watermark.get("scale", 1), "watermark scale", 0.000001)
    if anchor_x == 0:
        horizontal = f"left:{_fmt(safe_area + offset_x)}px;right:auto;"
    elif anchor_x == 1:
        horizontal = f"right:{_fmt(safe_area - offset_x)}px;left:auto;"
    else:
        horizontal = "left:50%;right:auto;"
    if anchor_y == 0:
        vertical = f"top:{_fmt(safe_area + offset_y)}px;bottom:auto;"
    elif anchor_y == 1:
        vertical = f"bottom:{_fmt(safe_area - offset_y)}px;top:auto;"
    else:
        vertical = "top:50%;bottom:auto;"
    translates = []
    if anchor_x == 0.5:
        translates.append("translateX(-50%)")
    if anchor_y == 0.5:
        translates.append("translateY(-50%)")
    transforms = translates + [f"scale({_fmt(scale)})"]
    transform = " ".join(transforms)
    transform_origin = f"{int(anchor_x * 100)}% {int(anchor_y * 100)}%"
    if image_src:
        body = f'<img id="watermark" alt="" src="{html.escape(image_src, quote=True)}">'
        content_css = (
            f"width:auto;height:auto;max-width:none;max-height:none;object-fit:contain;"
            f"transform:{transform};transform-origin:{transform_origin};"
        )
    else:
        text = html.escape(str(watermark.get("text") or ""), quote=False)
        # CompositionIR has a scale multiplier, but no absolute text size; 24px is
        # the explicit migration baseline and is surfaced as a warning by the caller.
        font_size = _number(scale * 24, "watermark text font size", 0.1, 240)
        body = f'<div id="watermark">{text}</div>'
        content_css = (
            f"font-family:Arial,'WenQuanYi Micro Hei',sans-serif;font-size:{_fmt(font_size)}px;"
            f"font-weight:700;color:#ffffff;text-shadow:0 1px 3px rgba(0,0,0,.9);"
            f"white-space:pre-wrap;transform:{transform};transform-origin:{transform_origin};"
        )
    return f'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width={width},height={height}"><style>
html,body{{margin:0;width:100%;height:100%;overflow:hidden;background:transparent}}#stage{{position:relative;width:{width}px;height:{height}px;pointer-events:none}}
#watermark{{position:absolute;{horizontal}{vertical}opacity:{_fmt(opacity)};{content_css}}}
</style></head><body><div id="stage">{body}</div><script>
window.film={{width:{width},height:{height},duration:{_fmt(duration)},frame:function(_t){{}}}};
</script></body></html>'''





_FILM_ANCHORS = {
    "top_left": (0.0, 0.0), "top_center": (0.5, 0.0), "top_right": (1.0, 0.0),
    "center_left": (0.0, 0.5), "center": (0.5, 0.5), "center_right": (1.0, 0.5),
    "bottom_left": (0.0, 1.0), "bottom_center": (0.5, 1.0), "bottom_right": (1.0, 1.0),
}
_FILM_KEYFRAME_PROPERTIES = {"x", "y", "scale", "scale_x", "scale_y", "rotation", "opacity", "blur", "camera_x", "camera_y", "camera_scale", "offset_x", "offset_y"}

_FILM_GRADE_BASIC_DEFAULTS = {
    "exposure_ev": 0.0,
    "contrast": 1.0,
    "temperature_shift": 0.0,
    "tint_shift": 0.0,
    "saturation": 1.0,
}
_FILM_GRADE_BASIC_RANGES = {
    "exposure_ev": (-5.0, 5.0),
    "contrast": (0.0, 4.0),
    "temperature_shift": (-100.0, 100.0),
    "tint_shift": (-100.0, 100.0),
    "saturation": (0.0, 4.0),
}
_FILM_GRADE_V2_ONLY_DEFAULTS = {
    "vibrance": 0.0,
    "highlights": 0.0,
    "shadows": 0.0,
    "whites": 0.0,
    "blacks": 0.0,
}
_FILM_GRADE_V2_BASIC_DEFAULTS = {
    **_FILM_GRADE_BASIC_DEFAULTS,
    **_FILM_GRADE_V2_ONLY_DEFAULTS,
}
_FILM_GRADE_V2_BASIC_RANGES = {
    **_FILM_GRADE_BASIC_RANGES,
    **{key: (-100.0, 100.0) for key in _FILM_GRADE_V2_ONLY_DEFAULTS},
}
_FILM_GRADE_EXPOSURE_DOMAINS = {"display", "linear"}
_FILM_GRADE_MAX_LENGTH_V1 = 4000
_FILM_GRADE_MAX_LENGTH_V2 = 20000
_FILM_GRADE_MAX_LENGTH_V3 = 64000
_FILM_GRADE_ASSET_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_FILM_GRADE_V3_TOP_LEVEL_KEYS = (
    "version", "space", "exposure_domain", "basic", "wheels", "curves", "hsl", "lut",
)
_FILM_GRADE_V3_WHEEL_DEFAULTS = {
    "lift": {"r": 0.0, "g": 0.0, "b": 0.0, "m": 0.0},
    "gamma": {"r": 1.0, "g": 1.0, "b": 1.0, "m": 1.0},
    "gain": {"r": 1.0, "g": 1.0, "b": 1.0, "m": 1.0},
}
_FILM_GRADE_V3_WHEEL_RANGES = {
    "lift": (-1.0, 1.0),
    "gamma": (0.01, 4.0),
    "gain": (0.0, 4.0),
}
_FILM_GRADE_V3_WHEEL_CHANNELS = ("r", "g", "b", "m")
_FILM_GRADE_V3_CURVE_NAMES = ("master", "red", "green", "blue")
_FILM_GRADE_V3_CURVE_MIN_POINTS = 2
_FILM_GRADE_V3_CURVE_MAX_POINTS = 32
_FILM_GRADE_V3_HSL_BANDS = (
    "red", "orange", "yellow", "green", "cyan", "blue", "purple", "magenta",
)
_FILM_GRADE_V3_HSL_RANGES = {
    "hue": (-180.0, 180.0),
    "saturation": (-100.0, 100.0),
    "lightness": (-100.0, 100.0),
}


def _normalize_grade_basic(basic_value: Any, defaults: dict[str, float],
                           ranges: dict[str, tuple[float, float]], *,
                           require_all: bool) -> dict[str, float]:
    if not isinstance(basic_value, dict):
        raise FilmError("INVALID_FILM_GRADE", "data-film-grade.basic 必须是对象", 422)
    unknown_basic = sorted(set(basic_value) - set(defaults))
    if unknown_basic:
        raise FilmError(
            "INVALID_FILM_GRADE",
            "data-film-grade.basic 包含未知字段：" + ", ".join(str(item) for item in unknown_basic[:12]),
            422,
        )
    if require_all:
        missing = sorted(set(defaults) - set(basic_value))
        if missing:
            raise FilmError(
                "INVALID_FILM_GRADE",
                "data-film-grade.basic 缺少字段：" + ", ".join(missing[:12]),
                422,
            )
    basic: dict[str, float] = {}
    for key, default in defaults.items():
        low, high = ranges[key]
        number = _number(basic_value.get(key, default), "data-film-grade.basic." + key, low, high)
        basic[key] = round(number, 6)
    return basic


def _normalize_grade_lut(value: dict) -> dict | None:
    lut_value = value.get("lut")
    if lut_value is None:
        return None
    if not isinstance(lut_value, dict):
        raise FilmError("INVALID_FILM_GRADE", "data-film-grade.lut 必须是对象或 null", 422)
    unknown_lut = sorted(set(lut_value) - {"asset_id", "strength"})
    if unknown_lut:
        raise FilmError(
            "INVALID_FILM_GRADE",
            "data-film-grade.lut 包含未知字段：" + ", ".join(str(item) for item in unknown_lut[:12]),
            422,
        )
    asset_id = lut_value.get("asset_id")
    if not isinstance(asset_id, str) or not _FILM_GRADE_ASSET_ID.fullmatch(asset_id):
        raise FilmError("INVALID_FILM_GRADE", "data-film-grade.lut.asset_id 无效", 422)
    strength = _number(lut_value.get("strength", 1.0), "data-film-grade.lut.strength", 0, 1)
    return {"asset_id": asset_id, "strength": round(strength, 6)}


def _normalize_grade_v1(value: dict) -> str | None:
    unknown = sorted(set(value) - {"version", "space", "basic", "lut"})
    if unknown:
        raise FilmError(
            "INVALID_FILM_GRADE",
            "data-film-grade 包含未知字段：" + ", ".join(str(item) for item in unknown[:12]),
            422,
        )
    if "space" in value:
        space = value["space"]
        if type(space) is not str or space != "rec709":
            raise FilmError("INVALID_FILM_GRADE", "data-film-grade.space 只支持 rec709", 422)
    basic = _normalize_grade_basic(
        value.get("basic", {}), _FILM_GRADE_BASIC_DEFAULTS, _FILM_GRADE_BASIC_RANGES,
        require_all=False,
    )
    lut = _normalize_grade_lut(value)
    neutral = lut is None and all(
        abs(basic[key] - _FILM_GRADE_BASIC_DEFAULTS[key]) <= 1e-9
        for key in _FILM_GRADE_BASIC_DEFAULTS
    )
    if neutral:
        return None
    return json.dumps(
        {"version": 1, "space": "rec709", "basic": basic, "lut": lut},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )


def _normalize_grade_v2(value: dict) -> str | None:
    unknown = sorted(set(value) - {"version", "space", "exposure_domain", "basic", "lut"})
    if unknown:
        raise FilmError(
            "INVALID_FILM_GRADE",
            "data-film-grade 包含未知字段：" + ", ".join(str(item) for item in unknown[:12]),
            422,
        )
    if "space" in value:
        space = value["space"]
        if type(space) is not str or space != "rec709":
            raise FilmError("INVALID_FILM_GRADE", "data-film-grade.space 只支持 rec709", 422)
    domain = value.get("exposure_domain", "display")
    if type(domain) is not str or domain not in _FILM_GRADE_EXPOSURE_DOMAINS:
        raise FilmError(
            "INVALID_FILM_GRADE",
            "data-film-grade.exposure_domain 只支持 display 或 linear",
            422,
        )
    # v2 has no partial form: callers must send the complete ten-key Basic object.
    # This keeps the wire format unambiguous and makes a v1-era parser reject v2
    # instead of silently filling defaults.
    basic = _normalize_grade_basic(
        value.get("basic"), _FILM_GRADE_V2_BASIC_DEFAULTS, _FILM_GRADE_V2_BASIC_RANGES,
        require_all=True,
    )
    lut = _normalize_grade_lut(value)
    v2_only_neutral = all(
        abs(basic[key] - default) <= 1e-9
        for key, default in _FILM_GRADE_V2_ONLY_DEFAULTS.items()
    )
    linear_exposure = domain == "linear" and abs(basic["exposure_ev"]) > 1e-9
    if v2_only_neutral and not linear_exposure:
        # Content-driven lazy upgrade: without a v2-only control or a non-zero
        # linear exposure the pixels are exactly the v1 result, so write v1 (or
        # remove the neutral attribute) instead of a version-2 document.
        v1_basic = {key: basic[key] for key in _FILM_GRADE_BASIC_DEFAULTS}
        neutral = lut is None and all(
            abs(v1_basic[key] - _FILM_GRADE_BASIC_DEFAULTS[key]) <= 1e-9
            for key in _FILM_GRADE_BASIC_DEFAULTS
        )
        if neutral:
            return None
        return json.dumps(
            {"version": 1, "space": "rec709", "basic": v1_basic, "lut": lut},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
    canonical = json.dumps(
        {"version": 2, "space": "rec709", "exposure_domain": domain, "basic": basic, "lut": lut},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    if len(canonical) > _FILM_GRADE_MAX_LENGTH_V2:
        raise FilmError("FIELD_TOO_LARGE", "data-film-grade 太长", 422)
    return canonical


def _grade_v3_object(value: Any, label: str, keys: Any) -> dict:
    if not isinstance(value, dict):
        raise FilmError("INVALID_FILM_GRADE", f"{label} 必须是对象", 422)
    allowed = set(keys)
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise FilmError(
            "INVALID_FILM_GRADE",
            f"{label} 包含未知字段：" + ", ".join(str(item) for item in unknown[:12]),
            422,
        )
    missing = sorted(allowed - set(value))
    if missing:
        raise FilmError(
            "INVALID_FILM_GRADE",
            f"{label} 缺少字段：" + ", ".join(str(item) for item in missing[:12]),
            422,
        )
    return value


def _grade_v3_number(value: Any, label: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FilmError("INVALID_FILM_GRADE", f"{label} 必须是有限数字", 422)
    try:
        number = float(value)
    except (OverflowError, ValueError):
        raise FilmError("INVALID_FILM_GRADE", f"{label} 必须是有限数字", 422) from None
    if not math.isfinite(number):
        raise FilmError("INVALID_FILM_GRADE", f"{label} 必须是有限数字", 422)
    if number < low or number > high:
        raise FilmError("INVALID_FILM_GRADE", f"{label} 必须在 [{low}, {high}] 范围内", 422)
    return number


def _normalize_grade_v3_basic(value: Any) -> dict[str, float]:
    basic = _grade_v3_object(value, "data-film-grade.basic", _FILM_GRADE_V2_BASIC_DEFAULTS)
    result: dict[str, float] = {}
    for key in _FILM_GRADE_V2_BASIC_DEFAULTS:
        low, high = _FILM_GRADE_V2_BASIC_RANGES[key]
        number = _grade_v3_number(basic[key], "data-film-grade.basic." + key, low, high)
        result[key] = round(number, 6)
    return result


def _normalize_grade_v3_wheels(value: Any) -> dict[str, dict[str, float]]:
    wheels = _grade_v3_object(value, "data-film-grade.wheels", _FILM_GRADE_V3_WHEEL_DEFAULTS)
    result: dict[str, dict[str, float]] = {}
    for name in _FILM_GRADE_V3_WHEEL_DEFAULTS:
        label = "data-film-grade.wheels." + name
        wheel = _grade_v3_object(wheels[name], label, _FILM_GRADE_V3_WHEEL_CHANNELS)
        low, high = _FILM_GRADE_V3_WHEEL_RANGES[name]
        result[name] = {
            channel: round(_grade_v3_number(
                wheel[channel], f"{label}.{channel}", low, high), 6)
            for channel in _FILM_GRADE_V3_WHEEL_CHANNELS
        }
    return result


def _normalize_grade_v3_curve(value: Any, label: str) -> list[list[float]]:
    if not isinstance(value, list):
        raise FilmError("INVALID_FILM_GRADE", f"{label} 必须是数组", 422)
    if not (_FILM_GRADE_V3_CURVE_MIN_POINTS <= len(value) <= _FILM_GRADE_V3_CURVE_MAX_POINTS):
        raise FilmError("INVALID_FILM_GRADE", f"{label} 必须包含 2 到 32 个点", 422)
    points: list[tuple[float, float]] = []
    for index, point in enumerate(value):
        point_label = f"{label}[{index}]"
        if not isinstance(point, list) or len(point) != 2:
            raise FilmError("INVALID_FILM_GRADE", f"{point_label} 必须是两个数字的数组", 422)
        x = _grade_v3_number(point[0], point_label + ".x", 0.0, 1.0)
        y = _grade_v3_number(point[1], point_label + ".y", 0.0, 1.0)
        if index > 0:
            prev_x, prev_y = points[-1]
            if x <= prev_x:
                raise FilmError("INVALID_FILM_GRADE", f"{point_label}.x 必须严格递增", 422)
            if y < prev_y:
                raise FilmError("INVALID_FILM_GRADE", f"{point_label}.y 不能递减", 422)
        points.append((x, y))
    if points[0][0] != 0.0 or points[-1][0] != 1.0:
        raise FilmError("INVALID_FILM_GRADE", f"{label} 首尾 x 必须分别为 0 和 1", 422)
    rounded = [[round(x, 6), round(y, 6)] for x, y in points]
    for index in range(1, len(rounded)):
        if rounded[index][0] <= rounded[index - 1][0]:
            raise FilmError("INVALID_FILM_GRADE", f"{label} 四舍五入后 x 必须严格递增", 422)
        if rounded[index][1] < rounded[index - 1][1]:
            raise FilmError("INVALID_FILM_GRADE", f"{label} 四舍五入后 y 不能递减", 422)
    if rounded[0][0] != 0.0 or rounded[-1][0] != 1.0:
        raise FilmError("INVALID_FILM_GRADE", f"{label} 首尾 x 必须分别为 0 和 1", 422)
    return rounded


def _normalize_grade_v3_curves(value: Any) -> dict[str, list[list[float]]]:
    curves = _grade_v3_object(value, "data-film-grade.curves", _FILM_GRADE_V3_CURVE_NAMES)
    return {
        name: _normalize_grade_v3_curve(curves[name], "data-film-grade.curves." + name)
        for name in _FILM_GRADE_V3_CURVE_NAMES
    }


def _normalize_grade_v3_hsl(value: Any) -> dict[str, dict[str, float]]:
    hsl = _grade_v3_object(value, "data-film-grade.hsl", _FILM_GRADE_V3_HSL_BANDS)
    result: dict[str, dict[str, float]] = {}
    for band in _FILM_GRADE_V3_HSL_BANDS:
        label = "data-film-grade.hsl." + band
        band_value = _grade_v3_object(hsl[band], label, _FILM_GRADE_V3_HSL_RANGES)
        result[band] = {}
        for field, (low, high) in _FILM_GRADE_V3_HSL_RANGES.items():
            number = _grade_v3_number(band_value[field], f"{label}.{field}", low, high)
            result[band][field] = round(number, 6)
    return result


def _normalize_grade_v3_lut(value: dict) -> dict | None:
    lut_value = value.get("lut")
    if lut_value is None:
        return None
    if not isinstance(lut_value, dict):
        raise FilmError("INVALID_FILM_GRADE", "data-film-grade.lut 必须是对象或 null", 422)
    unknown_lut = sorted(set(lut_value) - {"asset_id", "strength"})
    if unknown_lut:
        raise FilmError(
            "INVALID_FILM_GRADE",
            "data-film-grade.lut 包含未知字段：" + ", ".join(str(item) for item in unknown_lut[:12]),
            422,
        )
    asset_id = lut_value.get("asset_id")
    if not isinstance(asset_id, str) or not _FILM_GRADE_ASSET_ID.fullmatch(asset_id):
        raise FilmError("INVALID_FILM_GRADE", "data-film-grade.lut.asset_id 无效", 422)
    strength = _grade_v3_number(
        lut_value.get("strength", 1.0), "data-film-grade.lut.strength", 0.0, 1.0)
    return {"asset_id": asset_id, "strength": round(strength, 6)}


def _grade_v3_sections_neutral(wheels: dict[str, dict[str, float]],
                               curves: dict[str, list[list[float]]],
                               hsl: dict[str, dict[str, float]]) -> bool:
    for name, defaults in _FILM_GRADE_V3_WHEEL_DEFAULTS.items():
        if any(abs(wheels[name][channel] - defaults[channel]) > 1e-9
               for channel in _FILM_GRADE_V3_WHEEL_CHANNELS):
            return False
    if not all(abs(point[0] - point[1]) <= 1e-9
               for name in _FILM_GRADE_V3_CURVE_NAMES
               for point in curves[name]):
        return False
    return all(abs(hsl[band][field]) <= 1e-9
               for band in _FILM_GRADE_V3_HSL_BANDS
               for field in _FILM_GRADE_V3_HSL_RANGES)


def _normalize_grade_v3(value: dict) -> str | None:
    unknown = sorted(set(value) - set(_FILM_GRADE_V3_TOP_LEVEL_KEYS))
    if unknown:
        raise FilmError(
            "INVALID_FILM_GRADE",
            "data-film-grade 包含未知字段：" + ", ".join(str(item) for item in unknown[:12]),
            422,
        )
    if "space" in value:
        space = value["space"]
        if type(space) is not str or space != "rec709":
            raise FilmError("INVALID_FILM_GRADE", "data-film-grade.space 只支持 rec709", 422)
    domain = value.get("exposure_domain", "display")
    if type(domain) is not str or domain not in _FILM_GRADE_EXPOSURE_DOMAINS:
        raise FilmError(
            "INVALID_FILM_GRADE",
            "data-film-grade.exposure_domain 只支持 display 或 linear",
            422,
        )
    for section in ("basic", "wheels", "curves", "hsl"):
        if section not in value:
            raise FilmError("INVALID_FILM_GRADE", f"data-film-grade 缺少字段：{section}", 422)
    basic = _normalize_grade_v3_basic(value["basic"])
    wheels = _normalize_grade_v3_wheels(value["wheels"])
    curves = _normalize_grade_v3_curves(value["curves"])
    hsl = _normalize_grade_v3_hsl(value["hsl"])
    lut = _normalize_grade_v3_lut(value)
    if _grade_v3_sections_neutral(wheels, curves, hsl):
        # Neutral v3 sections are pixel-identical to v2: reuse the existing v2
        # normalizer so its exact v2->v1 lazy collapse and None removal apply.
        return _normalize_grade_v2({
            "version": 2,
            "space": "rec709",
            "exposure_domain": domain,
            "basic": basic,
            "lut": lut,
        })
    canonical = json.dumps(
        {
            "version": 3,
            "space": "rec709",
            "exposure_domain": domain,
            "basic": basic,
            "wheels": wheels,
            "curves": curves,
            "hsl": hsl,
            "lut": lut,
        },
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    if len(canonical) > _FILM_GRADE_MAX_LENGTH_V3:
        raise FilmError("FIELD_TOO_LARGE", "data-film-grade 太长", 422)
    return canonical


def _normalize_grade(value: Any) -> str | None:
    """Validate and canonicalize one clip's structured Grade.

    Returns None for the neutral grade (the attribute is removed).  Grade v1 is
    display-referred: every control operates on sRGB/Rec.709-encoded 0..1 values,
    not linear light.  The Runtime order is fixed: exposure (encoded-domain gain
    of 2^EV), temperature/tint channel gains, contrast around 0.5, saturation
    around encoded Rec.709 luma, then the LUT with its strength.  The ``space``
    field records the delivery space (``rec709``); it does not promise a
    transfer-function conversion in v1.

    Grade v2 adds an optional ``exposure_domain`` (``display`` by default, or
    ``linear`` for a true sRGB EOTF/OETF exposure stage) and five tone/vibrance
    controls.  A v2 input must carry the complete ten-key ``basic`` object;
    canonical v2 output always writes ``space``, ``exposure_domain`` and all ten
    keys.  When no v2-only control is engaged and no non-zero linear exposure is
    requested, the canonical output falls back to the byte-identical v1 form.

    Grade v3 adds wheels, curves and HSL sections on top of v2.  Its sections
    are strictly validated; when wheels/curves/HSL are all neutral the document
    collapses through the v2 path, otherwise the complete canonical v3 object
    is written.
    """
    raw_length = None
    if isinstance(value, str):
        raw_length = len(value)
        if raw_length > _FILM_GRADE_MAX_LENGTH_V3:
            raise FilmError("FIELD_TOO_LARGE", "data-film-grade 太长", 422)
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            if raw_length > _FILM_GRADE_MAX_LENGTH_V2:
                raise FilmError("FIELD_TOO_LARGE", "data-film-grade 太长", 422) from exc
            raise FilmError("INVALID_FILM_GRADE", f"data-film-grade 不是合法 JSON：{exc}", 422) from exc
    if not isinstance(value, dict):
        if raw_length is not None and raw_length > _FILM_GRADE_MAX_LENGTH_V2:
            raise FilmError("FIELD_TOO_LARGE", "data-film-grade 太长", 422)
        raise FilmError("INVALID_FILM_GRADE", "data-film-grade 必须是 JSON 对象", 422)
    version = value.get("version")
    if type(version) is not int or version not in {1, 2, 3}:
        if raw_length is not None and raw_length > _FILM_GRADE_MAX_LENGTH_V2:
            raise FilmError("FIELD_TOO_LARGE", "data-film-grade 太长", 422)
        raise FilmError("INVALID_FILM_GRADE", "data-film-grade.version 必须是 1、2 或 3", 422)
    if version == 1:
        if raw_length is not None and raw_length > _FILM_GRADE_MAX_LENGTH_V1:
            raise FilmError("FIELD_TOO_LARGE", "data-film-grade 太长", 422)
        # A v1 document must not carry v2 fields; the v1 unknown-field check below
        # rejects them explicitly rather than letting a parser guess.
        return _normalize_grade_v1(value)
    if version == 2:
        if raw_length is not None and raw_length > _FILM_GRADE_MAX_LENGTH_V2:
            raise FilmError("FIELD_TOO_LARGE", "data-film-grade 太长", 422)
        return _normalize_grade_v2(value)
    return _normalize_grade_v3(value)


def _film_transform_metadata(transform: dict | None, stage_width: int, stage_height: int,
                             base_width: float, base_height: float) -> dict:
    """Normalize the executable 2D contract, including allowlisted legacy non-uniform scale."""
    raw = transform or {}
    anchor = str(raw.get("anchor") or "center")
    if anchor not in _FILM_ANCHORS:
        raise FilmError("INVALID_TRANSFORM_ANCHOR", f"不支持的 Transform anchor：{anchor}", 422)
    return {
        "x": _number(raw.get("x", 0.5), "transform.x", 0, 1),
        "y": _number(raw.get("y", 0.5), "transform.y", 0, 1),
        "scale": _number(raw.get("scale", 1), "transform.scale", 0.1, 5),
        "scale_x": _number(raw.get("scale_x", 1), "transform.scale_x", 0.1, 5),
        "scale_y": _number(raw.get("scale_y", 1), "transform.scale_y", 0.1, 5),
        "rotation": _number(raw.get("rotation", 0), "transform.rotation", -3600, 3600),
        "opacity": _number(raw.get("opacity", 1), "transform.opacity", 0, 1),
        "anchor": anchor,
        "stage_width": int(stage_width),
        "stage_height": int(stage_height),
        "base_width": _number(base_width, "transform base width", 1),
        "base_height": _number(base_height, "transform base height", 1),
    }


def _film_transform_css(transform: dict, fit_mode: str | None = None) -> str:
    anchor_x, anchor_y = _FILM_ANCHORS[transform["anchor"]]
    scale = float(transform["scale"])
    width = float(transform["base_width"]) * scale * float(transform.get("scale_x", 1))
    height = float(transform["base_height"]) * scale * float(transform.get("scale_y", 1))
    left = float(transform["x"]) * int(transform["stage_width"]) - anchor_x * width
    top = float(transform["y"]) * int(transform["stage_height"]) - anchor_y * height
    origin = f"{int(anchor_x * 100)}% {int(anchor_y * 100)}%"
    parts = [
        f"left:{_fmt(left)}px", f"top:{_fmt(top)}px",
        f"width:{_fmt(width)}px", f"height:{_fmt(height)}px",
        f"opacity:{_fmt(float(transform['opacity']))}",
        f"rotate:{_fmt(float(transform['rotation']))}deg",
        f"transform-origin:{origin}",
    ]
    if fit_mode in {"cover", "contain", "fill", "none", "scale-down"}:
        parts.append(f"object-fit:{fit_mode}")
    return ";".join(parts)


def _film_keyframes(raw_tracks: list, duration: float) -> tuple[list[dict], list[str]]:
    """Convert the supported 2D properties and return explicit warnings for others."""
    channels, unsupported = [], []
    seen_properties: set[str] = set()
    if not isinstance(raw_tracks, list):
        return [], ["keyframes 格式无效"]
    for track in raw_tracks:
        if not isinstance(track, dict):
            unsupported.append("keyframes 项格式无效")
            continue
        prop = str(track.get("property") or "")
        points = track.get("keyframes") or []
        if prop not in _FILM_KEYFRAME_PROPERTIES:
            unsupported.append(prop or "unknown")
            continue
        if prop in seen_properties:
            # FilmRuntime resolves one channel per property (the first match).
            # Keep that same deterministic meaning instead of emitting duplicate
            # channels that the strict film.html validator would have to reject.
            unsupported.append(f"{prop} 重复关键帧通道；按 Runtime 语义保留首个通道")
            continue
        mapped, invalid = [], False
        for point in points:
            try:
                at = _number(point.get("at"), f"keyframe {prop}.at", 0)
                value = _number(point.get("value"), f"keyframe {prop}.value")
            except (AttributeError, FilmError):
                invalid = True
                break
            if at > duration + 0.001:
                unsupported.append(f"{prop}@{_fmt(at)}s 超出片段时长")
                continue
            limits = {
                "x": (0.0, 1.0), "y": (0.0, 1.0), "scale": (0.1, 5.0),
                "scale_x": (0.1, 5.0), "scale_y": (0.1, 5.0),
                "rotation": (-3600.0, 3600.0), "opacity": (0.0, 1.0), "blur": (0.0, 100.0),
                # Camera keyframes are 2D Composition-space view controls. FilmRuntime
                # applies them around the frame center to each clip in the active scene.
                "camera_x": (0.0, 1.0), "camera_y": (0.0, 1.0), "camera_scale": (0.1, 5.0),
                "offset_x": (-10000.0, 10000.0), "offset_y": (-10000.0, 10000.0),
            }[prop]
            if not limits[0] <= value <= limits[1]:
                invalid = True
                break
            easing = point.get("easing") or "linear"
            if isinstance(easing, str):
                if easing not in {"linear", "ease_in", "ease_out", "ease_in_out"}:
                    unsupported.append(f"{prop} 缓动 {easing}")
                    easing = "linear"
            elif isinstance(easing, dict) and easing.get("type") == "bezier":
                try:
                    if set(easing) != {"type", "x1", "y1", "x2", "y2"}:
                        raise FilmError("INVALID_FILM_KEYFRAMES", "贝塞尔结构无效", 422)
                    controls = {
                        key: _number(easing.get(key), f"keyframe {prop}.easing.{key}", 0, 1)
                        for key in ("x1", "y1", "x2", "y2")
                    }
                    if controls["x1"] > controls["x2"]:
                        raise FilmError("INVALID_FILM_KEYFRAMES", "贝塞尔控制点必须满足 x1 <= x2", 422)
                    easing = {"type": "bezier", **controls}
                except (FilmError, TypeError, ValueError):
                    unsupported.append(f"{prop} 贝塞尔缓动格式无效")
                    easing = "linear"
            elif isinstance(easing, dict) and easing.get("type") == "window":
                try:
                    if set(easing) == {"type", "preset", "start", "end"}:
                        preset = easing.get("preset")
                        if preset not in {"linear", "ease_in", "ease_out", "ease_in_out"}:
                            raise FilmError("INVALID_FILM_KEYFRAMES", "window 预设无效", 422)
                        start = _number(easing.get("start"), f"keyframe {prop}.easing.start", 0, 1)
                        end = _number(easing.get("end"), f"keyframe {prop}.easing.end", 0, 1)
                        if end <= start:
                            raise FilmError("INVALID_FILM_KEYFRAMES", "window 区间必须递增", 422)
                        easing = {"type": "window", "preset": preset, "start": start, "end": end}
                    elif set(easing) == {"type", "curve", "start", "end"}:
                        curve = easing.get("curve")
                        if not isinstance(curve, dict) or curve.get("type") != "bezier" or set(curve) != {"type", "x1", "y1", "x2", "y2"}:
                            raise FilmError("INVALID_FILM_KEYFRAMES", "window 贝塞尔曲线结构无效", 422)
                        controls = {
                            key: _number(curve.get(key), f"keyframe {prop}.easing.curve.{key}", 0, 1)
                            for key in ("x1", "y1", "x2", "y2")
                        }
                        if controls["x1"] > controls["x2"]:
                            raise FilmError("INVALID_FILM_KEYFRAMES", "贝塞尔控制点必须满足 x1 <= x2", 422)
                        start = _number(easing.get("start"), f"keyframe {prop}.easing.start", 0, 1)
                        end = _number(easing.get("end"), f"keyframe {prop}.easing.end", 0, 1)
                        if end <= start:
                            raise FilmError("INVALID_FILM_KEYFRAMES", "window 区间必须递增", 422)
                        easing = {"type": "window", "curve": {"type": "bezier", **controls}, "start": start, "end": end}
                    else:
                        raise FilmError("INVALID_FILM_KEYFRAMES", "window 缓动结构无效", 422)
                except (FilmError, TypeError, ValueError):
                    unsupported.append(f"{prop} 分段缓动格式无效")
                    easing = "linear"
            else:
                unsupported.append(f"{prop} 缓动格式无效")
                easing = "linear"
            mapped.append({"at": at, "value": value, "easing": copy.deepcopy(easing)})
        if invalid:
            unsupported.append(f"{prop} 含非数值或越界关键帧")
            continue
        if mapped:
            mapped.sort(key=lambda item: item["at"])
            deduplicated: list[dict] = []
            for point in mapped:
                if deduplicated and abs(deduplicated[-1]["at"] - point["at"]) <= 1e-9:
                    # Runtime sampling returns the last point for a zero-width span.
                    # Normalize that case here so a valid edit document has unique times.
                    deduplicated[-1] = point
                    unsupported.append(f"{prop}@{_fmt(point['at'])}s 重复关键帧；按 Runtime 语义保留最后一个")
                else:
                    deduplicated.append(point)
            channels.append({"property": prop, "keyframes": deduplicated})
            seen_properties.add(prop)
    return channels, list(dict.fromkeys(unsupported))




def _film_motion_recipe_keyframes(layer: dict, clip_duration: float) -> tuple[list[dict], list[str]]:
    """Resolve a version-pinned MotionRecipe into deterministic frame(t) keyframes.

    Recipe x/y channels are pixel offsets, while Layer.keyframes x/y are normalized
    composition coordinates. They intentionally use separate FilmRuntime properties.
    """
    recipe_id = str(layer.get("motion_recipe_id") or "")
    if not recipe_id:
        return [], []
    version = str(layer.get("motion_version") or "") or None
    warnings: list[str] = []
    instance = layer.get("motion_instance") or {}
    if not isinstance(instance, dict):
        return [], [f"motion_instance for {recipe_id} 必须是对象"]

    try:
        from video_director.registries.recipes import MotionRegistry
        recipe = MotionRegistry().get(recipe_id, version)
    except Exception as exc:
        return [], [
            f"动效配方 {recipe_id}@{version or 'latest'} 无法解析，关键帧未迁移："
            f"{type(exc).__name__}: {str(exc)[:160]}"
        ]

    recommended = float(recipe.duration_recommended)
    raw_duration = instance.get("duration", recommended)
    try:
        motion_duration = _number(
            raw_duration, f"{recipe_id}.duration",
            float(recipe.duration_min), float(recipe.duration_max)
        )
    except FilmError as exc:
        motion_duration = recommended
        warnings.append(
            f"动效 {recipe_id} 实例时长 {raw_duration!r} 不在 "
            f"{recipe.duration_min:g}–{recipe.duration_max:g}s 范围，"
            f"按推荐时长 {recommended:g}s 迁移：{exc}"
        )
    try:
        start_offset = _number(
            instance.get("start_offset", 0), f"{recipe_id}.start_offset", 0, 600
        )
    except FilmError as exc:
        return [], warnings + [f"动效 {recipe_id} 的 start_offset 无效，关键帧未迁移：{exc}"]

    raw_parameters = instance.get("parameters") or {}
    if not isinstance(raw_parameters, dict):
        warnings.append(f"动效 {recipe_id} 的 parameters 不是对象；按配方默认参数处理")
        raw_parameters = {}
    parameter_defs = {
        str(item.get("name")): item
        for item in recipe.parameters
        if isinstance(item, dict) and item.get("name")
    }
    parameters: dict[str, float] = {}
    for name, spec in parameter_defs.items():
        default = spec.get("default", 0)
        try:
            parameters[name] = _number(
                raw_parameters.get(name, default),
                f"{recipe_id}.parameters.{name}",
                float(spec.get("min", -1e9)),
                float(spec.get("max", 1e9))
            )
        except FilmError as exc:
            parameters[name] = float(default)
            warnings.append(
                f"动效 {recipe_id} 参数 {name}={raw_parameters.get(name)!r} 无效，"
                f"按默认值 {default!r} 迁移：{exc}"
            )

    property_map = {
        "opacity": "opacity",
        "scale": "scale",
        "rotation": "rotation",
        "blur": "blur",
        "x": "offset_x",
        "y": "offset_y",
    }
    mapped_channels: list[dict] = []
    for source_channel in recipe.channels:
        source_property = str(source_channel.property)
        target_property = property_map.get(source_property)
        if target_property is None:
            warnings.append(
                f"动效 {recipe_id} 的 channel {source_property} 当前 FilmRuntime 无对应属性，未迁移"
            )
            continue

        points: list[dict] = []
        bad_channel = False
        for keyframe in source_channel.keyframes:
            try:
                value = _number(keyframe.value, f"{recipe_id}.{source_property}.value")
            except FilmError:
                warnings.append(
                    f"动效 {recipe_id} 的 {source_property} 含非数值关键帧，channel 未迁移"
                )
                bad_channel = True
                break

            if source_property in {"x", "y"} and "offsetPx" in parameters:
                default_offset = float(parameter_defs["offsetPx"].get("default", 0) or 0)
                if abs(default_offset) > 1e-9:
                    value *= parameters["offsetPx"] / default_offset
            if source_property == "scale" and len(points) == 0 and "fromScale" in parameters:
                value = parameters["fromScale"]

            easing = keyframe.easing or {"type": "linear", "mode": "in"}
            if isinstance(easing, dict):
                easing_type = str(easing.get("type") or "linear")
                easing_mode = str(easing.get("mode") or "in").lower().replace("_", "")
                mode_to_preset = {"in": "ease_in", "out": "ease_out", "inout": "ease_in_out"}
                if easing_type == "linear" and easing_mode in {"in", "out", "inout"}:
                    easing = "linear"
                elif easing_type in {"quad", "cubic", "quart", "quint", "sine", "expo", "circ", "back", "elastic"} and easing_mode in mode_to_preset:
                    easing = mode_to_preset[easing_mode]
                    if easing_type not in {"quad"}:
                        warnings.append(
                            f"动效 {recipe_id} 的缓动曲线族 {easing_type}/{easing_mode} 超出 FilmRuntime 四种预设；"
                            f"保留方向并近似为 {easing}"
                        )
                else:
                    warnings.append(
                        f"动效 {recipe_id} 的缓动 {easing_type}/{easing_mode} 不支持，改用线性"
                    )
                    easing = "linear"
            elif easing not in {"linear", "ease_in", "ease_out", "ease_in_out"}:
                warnings.append(f"动效 {recipe_id} 的 easing 格式无效，改用线性")
                easing = "linear"

            at = start_offset + float(keyframe.at) * motion_duration
            points.append({"at": round(at, 6), "value": value, "easing": easing})

        if bad_channel or not points:
            continue
        points.sort(key=lambda item: item["at"])
        if start_offset > 0:
            # Hold the initial value before a delayed entrance starts.
            initial = dict(points[0])
            initial["at"] = 0.0
            points.insert(0, initial)
        mapped_channels.append({"property": target_property, "keyframes": points})

    if start_offset + motion_duration > clip_duration + 0.001:
        warnings.append(
            f"动效 {recipe_id} 结束于 {start_offset + motion_duration:.3f}s，"
            f"超过片段时长 {clip_duration:.3f}s；超出部分不会显示"
        )
    ignored_parameters = {
        name for name, value in parameters.items()
        if abs(value - float(parameter_defs[name].get("default", value))) > 1e-9
        and name not in {"offsetPx", "fromScale", "overshoot"}
    }
    if ignored_parameters:
        warnings.append(
            f"动效 {recipe_id} 的参数 {sorted(ignored_parameters)} 未影响已映射关键帧；"
            "原始参数仍保存在 data-motion-instance"
        )
    if recipe.motion_type == "kinetic_text":
        warnings.append(
            f"动效 {recipe_id} 属于 kinetic_text；逐词/级联语义不能作用于单个媒体片段，"
            "本次只迁移可表示的整体属性关键帧"
        )
    return mapped_channels, list(dict.fromkeys(warnings))


def _film_volume_envelope(raw_tracks: list, duration: float) -> tuple[list[dict], list[str]]:
    """Convert volume keyframes and preserve all runtime-supported easing curves."""
    if not isinstance(raw_tracks, list):
        return [], ["volume keyframes 格式无效"]
    mapped: list[dict[str, Any]] = []
    warnings: list[str] = []
    found = False
    for track in raw_tracks:
        if not isinstance(track, dict):
            warnings.append("volume keyframes 项格式无效")
            continue
        prop = str(track.get("property") or "")
        if prop != "volume":
            warnings.append(f"非 volume 关键帧属性 {prop or 'unknown'} 不适用于音量包络")
            continue
        found = True
        points = track.get("keyframes") or []
        if not isinstance(points, list):
            warnings.append("volume keyframes 列表格式无效")
            continue
        prior_valid_time = None
        for point in points:
            try:
                at = _number(point.get("at"), "volume keyframe.at", 0)
                value = _number(point.get("value"), "volume keyframe.value", 0, 1)
            except (AttributeError, FilmError):
                warnings.append("volume 关键帧含非数值或越界值（允许范围 0–1）")
                continue
            if at > duration + 0.001:
                warnings.append(f"volume@{_fmt(at)}s 超出片段时长")
                continue
            if at > 600:
                warnings.append(f"volume@{_fmt(at)}s 超出 Runtime 音量包络 600s 的限制")
                continue
            easing = str(point.get("easing") or "linear")
            if easing not in {"linear", "ease_in", "ease_out", "ease_in_out"}:
                warnings.append(f"volume@{_fmt(at)}s 缓动 {easing} 无法映射；该关键帧按 linear 执行")
                easing = "linear"
            item = {"t": at, "v": value}
            if prior_valid_time is not None and at > prior_valid_time and easing != "linear":
                item["easing"] = easing
            mapped.append(item)
            prior_valid_time = at
    if not found:
        return [], list(dict.fromkeys(warnings))
    mapped.sort(key=lambda point: point["t"])
    normalized: list[dict[str, Any]] = []
    for point in mapped:
        if normalized and abs(normalized[-1]["t"] - point["t"]) <= 1e-9:
            normalized[-1] = point
            warnings.append(f"volume 在 {_fmt(point['t'])}s 有重复关键帧；迁移保留最后一个")
        else:
            normalized.append(point)
    if len(normalized) > 128:
        warnings.append(f"volume 关键帧数量 {len(normalized)} 超出 Runtime 的 128 个限制；音量包络未写入")
        return [], list(dict.fromkeys(warnings))
    if not normalized:
        warnings.append("volume 关键帧没有可迁移的有效点")
        return [], list(dict.fromkeys(warnings))
    if len(normalized) == 1:
        gain = normalized[0]["v"]
        end = min(max(0.001, float(duration)), 600.0)
        normalized = [{"t": 0.0, "v": gain}, {"t": end, "v": gain}]
        warnings.append("volume 只有一个有效关键帧；按恒定音量补齐 0s 与片段末端")
    return normalized, list(dict.fromkeys(warnings))



def _film_mask_keyframes(raw_tracks: list, duration: float) -> tuple[list[dict], list[str]]:
    """Convert mask_path keyframes containing normalized polygon vertices."""
    if not isinstance(raw_tracks, list):
        return [], ["mask_path keyframes 格式无效"]
    mapped: list[dict] = []
    warnings: list[str] = []
    found = False
    for track in raw_tracks:
        if not isinstance(track, dict):
            warnings.append("mask_path keyframe track 格式无效")
            continue
        prop = str(track.get("property") or "")
        if prop != "mask_path":
            warnings.append(f"蒙版关键帧属性 {prop or 'unknown'} 尚未迁移")
            continue
        found = True
        points = track.get("keyframes") or []
        if not isinstance(points, list):
            warnings.append("mask_path keyframes 必须是数组")
            continue
        track_points: list[dict] = []
        for point in points:
            try:
                at = _number(point.get("at"), "mask_path keyframe.at", 0)
            except (AttributeError, FilmError) as exc:
                warnings.append(f"mask_path keyframe 时间无效：{exc}")
                continue
            value = point.get("value") if isinstance(point, dict) else None
            if isinstance(value, dict):
                value = value.get("geometry") or value.get("points")
            if not isinstance(value, list) or not 3 <= len(value) <= 64:
                warnings.append(f"mask_path@{_fmt(at)}s 顶点数必须在 3–64 之间")
                continue
            vertices: list[list[float]] = []
            valid = True
            for vertex in value:
                try:
                    if not isinstance(vertex, (list, tuple)) or len(vertex) != 2:
                        raise FilmError("INVALID_MASK_KEYFRAME", "顶点必须是 [x,y]")
                    vx = _number(vertex[0], "mask_path.x", 0, 1)
                    vy = _number(vertex[1], "mask_path.y", 0, 1)
                except FilmError as exc:
                    warnings.append(f"mask_path@{_fmt(at)}s 顶点无效：{exc}")
                    valid = False
                    break
                vertices.append([vx, vy])
            if not valid:
                continue
            if at > duration + 0.001:
                warnings.append(f"mask_path@{_fmt(at)}s 超出片段时长")
                continue
            if at > 600:
                warnings.append(f"mask_path@{_fmt(at)}s 超出 Runtime 600s 限制")
                continue
            easing = str(point.get("easing") or "linear")
            if easing not in {"linear", "ease_in", "ease_out", "ease_in_out"}:
                warnings.append(f"mask_path@{_fmt(at)}s 缓动 {easing} 不受支持，改用线性插值")
                easing = "linear"
            track_points.append({"at": at, "value": vertices, "easing": easing})
        if track_points:
            mapped.extend(track_points)

    if not found:
        return [], list(dict.fromkeys(warnings))
    mapped.sort(key=lambda point: point["at"])
    normalized: list[dict] = []
    for point in mapped:
        if normalized and abs(normalized[-1]["at"] - point["at"]) <= 1e-9:
            normalized[-1] = point
            warnings.append(f"mask_path 在 {_fmt(point['at'])}s 有重复关键帧；保留最后一个")
        else:
            normalized.append(point)
    if normalized:
        vertex_count = len(normalized[0]["value"])
        if any(len(point["value"]) != vertex_count for point in normalized):
            warnings.append("mask_path 各关键帧顶点数量不同，不能逐点插值；动态蒙版未写入")
            return [], list(dict.fromkeys(warnings))
    if len(normalized) > 128:
        warnings.append("mask_path 关键帧数量超出 Runtime 的 128 个限制；动态蒙版未写入")
        return [], list(dict.fromkeys(warnings))
    if not normalized:
        warnings.append("mask_path 没有可迁移的有效关键帧")
    return normalized, list(dict.fromkeys(warnings))



def _motion_keyframes(motion: str | None, duration: float, transform: dict,
                      channels: list[dict], motion_intensity: float = 1.08) -> tuple[list[dict], str | None]:
    """Map supported legacy zoom/pan presets into the frame(t) keyframe contract."""
    if not motion:
        return channels, None
    existing = {channel.get("property") for channel in channels}
    x, scale = float(transform["x"]), float(transform["scale"])
    intensity = _number(motion_intensity, "legacy motion intensity", 1.0, 1.5)
    if motion == "slow_zoom_in":
        prop = "scale"
        points = [{"at": 0.0, "value": scale, "easing": "linear"},
                  {"at": duration, "value": min(5.0, scale * intensity), "easing": "ease_in_out"}]
    elif motion == "slow_zoom_out":
        prop = "scale"
        points = [{"at": 0.0, "value": min(5.0, scale * intensity), "easing": "ease_in_out"},
                  {"at": duration, "value": scale, "easing": "linear"}]
    elif motion == "pan_left":
        prop = "x"
        points = [{"at": 0.0, "value": min(1.0, x + 0.02), "easing": "linear"},
                  {"at": duration, "value": max(0.0, x - 0.02), "easing": "ease_in_out"}]
    elif motion == "pan_right":
        prop = "x"
        points = [{"at": 0.0, "value": max(0.0, x - 0.02), "easing": "linear"},
                  {"at": duration, "value": min(1.0, x + 0.02), "easing": "ease_in_out"}]
    else:
        return channels, f"motion {motion} 尚不支持 2D 映射"
    if prop in existing:
        return channels, f"motion {motion} 与显式 {prop} 关键帧冲突；保留显式关键帧"
    channels.append({"property": prop, "keyframes": points})
    return channels, None


def _apply_film_transform(attrs: dict, transform: dict, channels: list[dict],
                          fit_mode: str | None = None) -> None:
    attrs["data-film-transform"] = json.dumps(transform, ensure_ascii=False, separators=(",", ":"))
    attrs["style"] = _film_transform_css(transform, fit_mode)
    if channels:
        attrs["data-film-keyframes"] = json.dumps(channels, ensure_ascii=False, separators=(",", ":"))




def _film_mask_clip_path(raw_mask: dict | None, allow_empty_path: bool = False) -> tuple[str | None, list[str]]:
    """Convert only CSS-representable mask geometry; report alpha/feather/inversion loss."""
    if not isinstance(raw_mask, dict):
        return None, ["蒙版格式无效"]
    warnings: list[str] = []
    shape = str(raw_mask.get("shape") or "rectangle")
    try:
        x = _number(raw_mask.get("x", 0.5), "mask.x", 0, 1)
        y = _number(raw_mask.get("y", 0.5), "mask.y", 0, 1)
        width = _number(raw_mask.get("width", 0.5), "mask.width", 0, 1)
        height = _number(raw_mask.get("height", 0.5), "mask.height", 0, 1)
        feather = _number(raw_mask.get("feather", 0), "mask.feather", 0)
        opacity = _number(raw_mask.get("opacity", 1), "mask.opacity", 0, 1)
    except FilmError as exc:
        return None, [f"蒙版几何参数无效：{exc}"]

    if raw_mask.get("inverted"):
        warnings.append("inverted 反向蒙版不能用 CSS clip-path 无损表达")
        return None, warnings
    if feather > 0:
        warnings.append("feather 羽化未映射（CSS clip-path 不支持该羽化语义）")
    if opacity < 1:
        warnings.append("蒙版独立 opacity 未映射；片段本身的 opacity 不变")
    if shape == "rectangle":
        top = (y - height / 2) * 100
        right = (1 - x - width / 2) * 100
        bottom = (1 - y - height / 2) * 100
        left = (x - width / 2) * 100
        return f"inset({_fmt(top)}% {_fmt(right)}% {_fmt(bottom)}% {_fmt(left)}%)", warnings
    if shape == "ellipse":
        return (
            f"ellipse({_fmt(width * 50)}% {_fmt(height * 50)}% at {_fmt(x * 100)}% {_fmt(y * 100)}%)",
            warnings,
        )
    if shape in {"polygon", "path"}:
        # CompositionIR's Mask.geometry stores normalized [x,y] vertices for
        # both polygon and path; it does not carry Bezier commands or open-path
        # stroke data. Preserve the polygonal path; flag that semantic boundary.
        points = raw_mask.get("geometry") or []
        if not isinstance(points, list) or len(points) < 3:
            if allow_empty_path and shape in {"polygon", "path"} and not points:
                return None, warnings
            return None, warnings + [f"{shape} geometry 少于三个顶点，不能迁移"]
        mapped_points = []
        try:
            for point in points:
                if not isinstance(point, (list, tuple)) or len(point) != 2:
                    raise FilmError("INVALID_MASK_GEOMETRY", f"{shape} 顶点必须是 [x,y]")
                px = _number(point[0], "mask.geometry.x", 0, 1)
                py = _number(point[1], "mask.geometry.y", 0, 1)
                mapped_points.append(f"{_fmt(px * 100)}% {_fmt(py * 100)}%")
        except FilmError as exc:
            return None, warnings + [f"{shape} 顶点无效：{exc}"]
        if shape == "path":
            warnings.append(
                "path 蒙版按 IR 中保存的归一顶点转换为闭合多边形；Bezier/开放路径语义未进入当前 schema"
            )
        return "polygon(" + ", ".join(mapped_points) + ")", warnings
    if shape == "rounded_rect":
        return None, warnings + ["rounded_rect 未提供明确圆角半径，不能无损映射"]
    if shape == "path":
        return None, warnings + ["path 蒙版的路径数据不是 CSS polygon，可编辑路径尚未迁移"]
    return None, warnings + [f"蒙版形状 {shape} 尚未映射"]






def _film_camera_channels(raw_tracks: list, clip_start: float, clip_duration: float) -> tuple[list[dict], list[str]]:
    """Map only an explicitly supported, top-down orthographic CameraTrack to frame-driven 2D channels.

    Perspective projection, follow targets, constraints, non-linear easing and camera rotation
    require semantics that the current 2D Runtime cannot reproduce. They remain in the source
    snapshot and produce a warning instead of being silently approximated.
    """
    if not raw_tracks:
        return [], []
    if not isinstance(raw_tracks, list):
        return [], ["camera_tracks 格式无效"]
    if len(raw_tracks) != 1:
        return [], [f"camera_tracks 有 {len(raw_tracks)} 条 CameraTrack，未提供活动轨道标识，无法安全合并"]
    track = raw_tracks[0]
    if not isinstance(track, dict):
        return [], ["camera_tracks 中存在无效 CameraTrack"]
    track_id = str(track.get("id") or "unknown")
    projection = str(track.get("projection") or "perspective").lower()
    if projection != "orthographic":
        return [], [f"camera_tracks {track_id} 的 projection={projection}；透视投影不能由 2D FilmRuntime 无损表达"]
    if track.get("follow_target") or track.get("constraints"):
        return [], [f"camera_tracks {track_id} 含 follow_target/constraints，不能转换为独立 2D 摄影机运动"]

    raw_keyframes = track.get("keyframes") or []
    if not isinstance(raw_keyframes, list) or not raw_keyframes:
        return [], [f"camera_tracks {track_id} 没有可迁移的摄影机关键帧"]

    keyframes, fixed_direction = [], None
    for frame in raw_keyframes:
        if not isinstance(frame, dict):
            return [], [f"camera_tracks {track_id} 含无效关键帧"]
        try:
            at = _number(frame.get("at"), f"camera_tracks {track_id}.at", 0)
            position, target = frame.get("position"), frame.get("target")
            if not isinstance(position, list) or not isinstance(target, list) or len(position) != 3 or len(target) != 3:
                raise FilmError("INVALID_CAMERA_KEYFRAME", "position/target 必须是三个坐标")
            position = [float(value) for value in position]
            target = [float(value) for value in target]
            if not all(math.isfinite(value) for value in position + target):
                raise FilmError("INVALID_CAMERA_KEYFRAME", "position/target 必须是有限数值")
        except (TypeError, ValueError, FilmError) as exc:
            return [], [f"camera_tracks {track_id} 含无效 position/target：{exc}"]

        if not all(0.0 <= value <= 1.0 for value in position[:2] + target[:2]):
            return [], [f"camera_tracks {track_id} 的 x/y 不是 [0,1] 归一坐标，未猜测坐标单位"]
        direction = tuple(round(position[index] - target[index], 8) for index in range(3))
        # Only fixed top-down direction can be represented as a 2D pan without faking rotation.
        if abs(direction[0]) > 1e-6 or abs(direction[1]) > 1e-6 or abs(direction[2]) <= 1e-6:
            return [], [f"camera_tracks {track_id} 不是固定俯视方向；摄像机旋转/3D 语义尚不能无损转换"]
        if fixed_direction is None:
            fixed_direction = direction
        elif any(abs(direction[i] - fixed_direction[i]) > 1e-6 for i in range(3)):
            return [], [f"camera_tracks {track_id} 的 position-target 方向变化，需要 3D 摄影机求解"]

        easing = frame.get("easing", "linear")
        easing = str(getattr(easing, "value", easing))
        if easing != "linear":
            return [], [f"camera_tracks {track_id} 使用 {easing} 缓动；当前摄像机迁移仅支持 linear"]

        keyframes.append({"at": at, "x": target[0], "y": target[1]})
    keyframes.sort(key=lambda item: item["at"])
    for left, right in zip(keyframes, keyframes[1:]):
        if right["at"] <= left["at"]:
            return [], [f"camera_tracks {track_id} 含重复或逆序关键帧时间"]

    clip_start = _number(clip_start, "camera clip start", 0)
    clip_duration = _number(clip_duration, "camera clip duration", 0.001)
    clip_end = clip_start + clip_duration
    if clip_end < keyframes[0]["at"] - 1e-6:
        return [], []

    def sample(global_time: float, axis: str) -> float:
        if global_time < keyframes[0]["at"]:
            return 0.5
        if global_time >= keyframes[-1]["at"]:
            return float(keyframes[-1][axis])
        for left, right in zip(keyframes, keyframes[1:]):
            if left["at"] <= global_time <= right["at"]:
                span = right["at"] - left["at"]
                ratio = 1.0 if span <= 0 else (global_time - left["at"]) / span
                return float(left[axis]) + (float(right[axis]) - float(left[axis])) * ratio
        return float(keyframes[-1][axis])

    camera_x, camera_y = [], []
    if clip_start >= keyframes[0]["at"] - 1e-6:
        camera_x.append({"at": 0.0, "value": sample(clip_start, "x"), "easing": "linear"})
        camera_y.append({"at": 0.0, "value": sample(clip_start, "y"), "easing": "linear"})

    for frame in keyframes:
        if frame["at"] < clip_start - 1e-6 or frame["at"] > clip_end + 1e-6:
            continue
        local_at = max(0.0, frame["at"] - clip_start)
        point_x = {"at": local_at, "value": frame["x"], "easing": "linear"}
        point_y = {"at": local_at, "value": frame["y"], "easing": "linear"}
        if not camera_x or abs(camera_x[-1]["at"] - local_at) > 1e-6:
            camera_x.append(point_x)
        if not camera_y or abs(camera_y[-1]["at"] - local_at) > 1e-6:
            camera_y.append(point_y)

    # Preserve the original linear curve when a clip starts/ends between camera keys.
    if clip_end >= keyframes[0]["at"] - 1e-6 and clip_end < keyframes[-1]["at"] - 1e-6:
        if not camera_x or abs(camera_x[-1]["at"] - clip_duration) > 1e-6:
            camera_x.append({"at": clip_duration, "value": sample(clip_end, "x"), "easing": "linear"})
        if not camera_y or abs(camera_y[-1]["at"] - clip_duration) > 1e-6:
            camera_y.append({"at": clip_duration, "value": sample(clip_end, "y"), "easing": "linear"})

    if not camera_x and clip_start > keyframes[-1]["at"]:
        camera_x = [{"at": 0.0, "value": keyframes[-1]["x"], "easing": "linear"}]
        camera_y = [{"at": 0.0, "value": keyframes[-1]["y"], "easing": "linear"}]

    channels = []
    if camera_x:
        channels.append({"property": "camera_x", "keyframes": camera_x})
    if camera_y:
        channels.append({"property": "camera_y", "keyframes": camera_y})
    return channels, []


def _collect_unmodeled_source_fields(source: Any, model: Any, prefix: str = "CompositionIR") -> list[str]:
    """Locate future/unknown keys before Pydantic's default extra-field filtering hides them."""
    if not isinstance(source, dict):
        return []
    fields = getattr(type(model), "model_fields", None)
    if not isinstance(fields, dict):
        return []
    unknown = [
        f"{prefix}.{key}" for key in sorted(source)
        if key not in fields
        and not (prefix.endswith(".transform") and key in _FILM_SUPPORTED_SOURCE_TRANSFORM_EXTENSIONS)
    ]
    for key, raw_value in source.items():
        if key not in fields:
            continue
        child_model = getattr(model, key, None)
        child_fields = getattr(type(child_model), "model_fields", None)
        child_prefix = f"{prefix}.{key}"
        if isinstance(raw_value, dict) and isinstance(child_fields, dict):
            unknown.extend(_collect_unmodeled_source_fields(raw_value, child_model, child_prefix))
        elif isinstance(raw_value, list) and isinstance(child_model, list):
            for index, (raw_child, model_child) in enumerate(zip(raw_value, child_model)):
                if isinstance(raw_child, dict) and isinstance(getattr(type(model_child), "model_fields", None), dict):
                    unknown.extend(_collect_unmodeled_source_fields(raw_child, model_child, f"{child_prefix}[{index}]"))
    return unknown


_FILM_SUPPORTED_SOURCE_TRANSFORM_EXTENSIONS = {"scale_x", "scale_y"}


def _merge_supported_source_extensions(source: Any, normalized: Any, parent_key: str = "") -> Any:
    """Reapply allowlisted legacy fields filtered by Pydantic; arbitrary extras stay inert."""
    if isinstance(source, dict) and isinstance(normalized, dict):
        merged = copy.deepcopy(normalized)
        for key, value in source.items():
            if key in merged:
                merged[key] = _merge_supported_source_extensions(value, merged[key], key)
            elif parent_key == "transform" and key in _FILM_SUPPORTED_SOURCE_TRANSFORM_EXTENSIONS:
                merged[key] = copy.deepcopy(value)
        return merged
    if isinstance(source, list) and isinstance(normalized, list):
        return [
            _merge_supported_source_extensions(value, normalized[index], parent_key)
            if index < len(normalized) else copy.deepcopy(value)
            for index, value in enumerate(source)
        ]
    return copy.deepcopy(normalized)


def _source_composition_archive(project_id: str, ir: Any, typed_ir: dict) -> tuple[dict, list[str]]:
    """Archive the exact persisted JSON while proving its typed fields match the converted IR."""
    source_path = config.project_dir(project_id) / "plans" / "composition.json"
    if not source_path.is_file():
        return typed_ir, []
    try:
        source = json.loads(source_path.read_text(encoding="utf-8"))
        normalized = type(ir).model_validate(source).model_dump(mode="json")
        current = ir.model_dump(mode="json")
    except Exception as exc:
        raise FilmError(
            "COMPOSITION_SOURCE_CHANGED",
            f"无法确认磁盘 composition.json 与当前迁移对象一致；请重新载入迁移预览：{exc}",
            409,
        ) from exc
    if normalized != current:
        raise FilmError(
            "COMPOSITION_SOURCE_CHANGED",
            "磁盘 composition.json 已与当前迁移对象不同；为避免归档和成片来自不同版本，请重新载入。",
            409,
        )
    unmodeled = _collect_unmodeled_source_fields(source, ir)
    diagnostics = []
    if unmodeled:
        shown = ", ".join(unmodeled[:20])
        suffix = f" 等另外 {len(unmodeled) - 20} 项" if len(unmodeled) > 20 else ""
        diagnostics.append(
            f"旧 composition.json 含 {len(unmodeled)} 个当前 schema 未建模字段（{shown}{suffix}）；"
            "完整原始值已归档，但这些字段不会被猜测为可执行的 film.html 语义。"
        )
    return source, diagnostics

def build_film_from_composition(project_id: str, ir, selected_variant_id: str | None = None) -> dict:
    """Convert supported video/image/audio/subtitle content; report non-lossless fields."""
    pid = validate_project_id(project_id)
    raw_ir = json.loads(ir.model_dump_json())
    source_archive_ir, source_archive_warnings = _source_composition_archive(pid, ir, raw_ir)
    # Rehydrate only explicitly supported legacy transform extensions from the exact
    # source snapshot. Unknown schema extras remain archived and are never executed.
    raw_ir = _merge_supported_source_extensions(source_archive_ir, raw_ir)
    root = _project_root(pid)
    project_spec = raw_ir.get("project") or {}
    stage = {"width": int(project_spec.get("width", 1080)),
             "height": int(project_spec.get("height", 1920))}
    declared_duration = _number(project_spec.get("duration", 1), "project duration", 0.001)
    duration = declared_duration
    variants = raw_ir.get("variants") or []
    selected_variant = None
    requested_variant = selected_variant_id
    if requested_variant is None:
        requested_variant = raw_ir.get("active_variant_id")
    if requested_variant is not None:
        requested_variant = str(requested_variant).strip() or None
    if requested_variant:
        selected_variant = next((variant for variant in variants
                                 if str(variant.get("id")) == str(requested_variant)), None)
        if selected_variant is None:
            raise FilmError("ACTIVE_VARIANT_NOT_FOUND",
                            f"所选 variant_id {requested_variant!r} 未匹配到 Composition 变体，拒绝静默回退", 422)
    elif len(variants) == 1:
        selected_variant = variants[0]
    elif len(variants) > 1:
        available = ", ".join(str(variant.get("id") or "<missing-id>") for variant in variants[:20])
        suffix = f" 等另外 {len(variants) - 20} 个" if len(variants) > 20 else ""
        raise FilmError(
            "ACTIVE_VARIANT_REQUIRED",
            f"Composition 有 {len(variants)} 个候选变体但没有 active_variant_id；请在迁移预览中明确选择一个版本（{available}{suffix}）。",
            409,
        )

    # Resolve known legacy style IDs into executable FilmDocument values. Unknown
    # styles stay archived as metadata; arbitrary parameter objects are never
    # interpreted as CSS or as render instructions.
    variant_style = (selected_variant or {}).get("style") or {}
    variant_style_id = str(variant_style.get("style_id") or "") if isinstance(variant_style, dict) else ""
    style_contract_source = raw_ir.get("style_contract") or {}
    style_contract_palette = style_contract_source.get("palette") or {}
    style_contract_typography = style_contract_source.get("typography") or {}
    requested_style_id = (
        variant_style_id
        or str(style_contract_source.get("style_id") or "")
        or str(raw_ir.get("style_id") or "")
    )
    normalized_style_id = requested_style_id.removeprefix("style.")
    builtin_style = None
    if normalized_style_id:
        try:
            from video_director import style as legacy_style_registry
            builtin_style = legacy_style_registry.get_style(normalized_style_id)
        except (ImportError, AttributeError):
            builtin_style = None
    style_parameters = (
        variant_style.get("parameters") if isinstance(variant_style, dict) else None
    )
    if not isinstance(style_parameters, dict):
        style_parameters = {}
    migrated_style = {
        "subtitle_position": getattr(builtin_style, "subtitle_position", None),
        "subtitle_font_size": getattr(builtin_style, "subtitle_font_size", None),
        "subtitle_max_lines": getattr(builtin_style, "subtitle_max_lines", None),
        "image_motion_intensity": getattr(builtin_style, "image_motion_intensity", None),
        "transition_budget": getattr(builtin_style, "transition_budget", None),
        "bgm_volume": getattr(builtin_style, "bgm_volume", None),
        "sfx_density": getattr(builtin_style, "sfx_density", None),
    }
    style_parameter_warnings = []
    style_parameter_applied: set[str] = set()
    # Safe, explicitly named parameters can be translated even when the style ID
    # is project-local/unregistered. Unknown keys are archived, never interpreted.
    if "subtitle_position" in style_parameters:
        value = str(style_parameters["subtitle_position"])
        if value in {"top", "center", "bottom"}:
            migrated_style["subtitle_position"] = value
            style_parameter_applied.add("subtitle_position")
        else:
            style_parameter_warnings.append("subtitle_position 参数无效，未应用该参数")
    if "subtitle_font_size" in style_parameters:
        try:
            value = _number(style_parameters["subtitle_font_size"], "style subtitle_font_size", 12, 160)
            migrated_style["subtitle_font_size"] = int(round(value))
            style_parameter_applied.add("subtitle_font_size")
        except FilmError:
            style_parameter_warnings.append("subtitle_font_size 参数越界，未应用该参数")
    if "subtitle_max_lines" in style_parameters:
        try:
            value = _number(style_parameters["subtitle_max_lines"], "style subtitle_max_lines", 1, 4)
            if not value.is_integer():
                raise FilmError("INVALID_SUBTITLE_MAX_LINES", "subtitle_max_lines 必须是整数", 422)
            migrated_style["subtitle_max_lines"] = int(value)
            style_parameter_applied.add("subtitle_max_lines")
        except FilmError:
            style_parameter_warnings.append("subtitle_max_lines 必须是 1–4 的整数，未应用该参数")
    if "image_motion_intensity" in style_parameters:
        try:
            migrated_style["image_motion_intensity"] = _number(
                style_parameters["image_motion_intensity"], "style image_motion_intensity", 1.0, 1.5
            )
            style_parameter_applied.add("image_motion_intensity")
        except FilmError:
            style_parameter_warnings.append("image_motion_intensity 参数越界，未应用该参数")
    if "bgm_volume" in style_parameters:
        try:
            migrated_style["bgm_volume"] = _number(style_parameters["bgm_volume"], "style bgm_volume", 0, 2)
            style_parameter_applied.add("bgm_volume")
        except FilmError:
            style_parameter_warnings.append("bgm_volume 必须在 0–2 范围内，未应用该参数")
    unsupported_parameters = sorted(
        set(style_parameters) - {"subtitle_position", "subtitle_font_size", "subtitle_max_lines", "image_motion_intensity", "bgm_volume"}
    )
    if unsupported_parameters:
        style_parameter_warnings.append(
            "这些风格参数尚未映射为 Film Runtime 行为：" + ", ".join(unsupported_parameters)
        )
    contract_motion_temper = str(style_contract_source.get("motion_temper") or "")
    if migrated_style["image_motion_intensity"] is None:
        migrated_style["image_motion_intensity"] = {
            "calm": 1.08, "energetic": 1.18, "cinematic": 1.06,
        }.get(contract_motion_temper, 1.08)
    legacy_motion_intensity = float(migrated_style["image_motion_intensity"])
    style_motion_enabled = (
        builtin_style is not None
        or contract_motion_temper in {"calm", "energetic", "cinematic"}
        or "image_motion_intensity" in style_parameter_applied
    )
    source_scenes = list((selected_variant or {}).get("scenes") or raw_ir.get("scenes") or [])
    source_audio = list((selected_variant or {}).get("tracks") or raw_ir.get("audio") or [])
    beat_migration_warnings = []
    source_audio_entries = []
    beat_audio_by_source_id: dict[str, list[dict]] = {}

    def _audio_content_signature(audio_value: dict) -> str:
        # track_id is lane placement, not the audio content. CompositionIR's
        # validator fills a default track_id on top-level audio but can leave an
        # otherwise identical Beat.audio entry without one; including it would
        # duplicate the same explicit source clip.
        comparable = dict(audio_value)
        comparable.pop("track_id", None)
        return json.dumps(comparable, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)

    # Model fields_set distinguishes a real user-authored volume from the
    # AudioTrack default (1.0). Style BGM gain may replace only that default.
    selected_variant_model = next(
        (variant_model for variant_model in (getattr(ir, "variants", []) or [])
         if selected_variant and str(getattr(variant_model, "id", "")) == str(selected_variant.get("id"))),
        None,
    )
    source_audio_models = (
        list(getattr(selected_variant_model, "tracks", []) or [])
        if selected_variant_model is not None and getattr(selected_variant_model, "tracks", [])
        else list(getattr(ir, "audio", []) or [])
    )
    source_scene_models = (
        list(getattr(selected_variant_model, "scenes", []) or [])
        if selected_variant_model is not None and getattr(selected_variant_model, "scenes", [])
        else list(getattr(ir, "scenes", []) or [])
    )
    source_audio_models = list(source_audio_models)
    for source_scene_model in source_scene_models:
        for beat_model in (getattr(source_scene_model, "beats", []) or []):
            source_audio_models.extend(getattr(beat_model, "audio", []) or [])
    explicit_audio_volume_signatures = set()
    for audio_model in source_audio_models:
        if "volume" not in set(getattr(audio_model, "model_fields_set", set())):
            continue
        try:
            explicit_audio_volume_signatures.add(
                _audio_content_signature(audio_model.model_dump(mode="json"))
            )
        except (AttributeError, TypeError, ValueError):
            # Unknown object shape: conservatively preserve its serialized gain.
            continue

    # Beat has no separate timeline origin. AudioTrack.start remains the
    # composition-time coordinate, matching CompositionIR.audio.
    for audio_item in source_audio:
        if not isinstance(audio_item, dict):
            beat_migration_warnings.append("Composition 音频项格式无效；该项没有被猜测转换")
            continue
        original_id = str(audio_item.get("id") or "")
        signature = _audio_content_signature(audio_item)
        entry = {
            "audio": dict(audio_item), "source_id": original_id, "signature": signature,
            "volume_explicit": signature in explicit_audio_volume_signatures,
            "beat_ids": [], "beat_roles": [], "semantic_anchors": [],
        }
        source_audio_entries.append(entry)
        if original_id:
            beat_audio_by_source_id.setdefault(original_id, []).append(entry)

    for source_scene in source_scenes:
        for beat in source_scene.get("beats") or []:
            if not isinstance(beat, dict):
                beat_migration_warnings.append(
                    f"场景 {source_scene.get('id') or 'unknown'} 含无效 Beat；其分层内容没有被猜测转换"
                )
                continue
            beat_id = str(beat.get("id") or "")
            beat_role = str(beat.get("role") or "")
            beat_anchors = [
                anchor for anchor in (beat.get("semantic_anchors") or [])
                if isinstance(anchor, dict)
            ]
            for beat_audio in beat.get("audio") or []:
                if not isinstance(beat_audio, dict):
                    beat_migration_warnings.append(
                        f"Beat {beat_id or 'unknown'} 含无效音频项；该项没有被转换"
                    )
                    continue
                original_id = str(beat_audio.get("id") or "")
                signature = _audio_content_signature(beat_audio)
                candidates = beat_audio_by_source_id.get(original_id, []) if original_id else []
                existing = next((candidate for candidate in candidates if candidate["signature"] == signature), None)
                if existing is not None:
                    if beat_id and beat_id not in existing["beat_ids"]:
                        existing["beat_ids"].append(beat_id)
                    if beat_role and beat_role not in existing["beat_roles"]:
                        existing["beat_roles"].append(beat_role)
                    for anchor in beat_anchors:
                        if anchor not in existing["semantic_anchors"]:
                            existing["semantic_anchors"].append(anchor)
                    continue

                audio_export = dict(beat_audio)
                if original_id and candidates:
                    # Same source id but different timing/parameters is not the
                    # same clip. Preserve both with a deterministic unique ID.
                    suffix = len(candidates) + 1
                    audio_export["id"] = f"beat-{beat_id or 'unknown'}-{original_id}-{suffix}"
                    beat_migration_warnings.append(
                        f"Beat {beat_id or 'unknown'} 音频 ID {original_id} 与现有音轨 ID 冲突但内容不同；"
                        f"已保留为独立片段 {audio_export['id']}"
                    )
                elif not original_id:
                    beat_migration_warnings.append(
                        f"Beat {beat_id or 'unknown'} 音频没有稳定 ID；已按独立音频片段保留，不能自动与其它音频去重"
                    )
                entry = {
                    "audio": audio_export, "source_id": original_id,
                    "signature": signature,
                    "volume_explicit": signature in explicit_audio_volume_signatures,
                    "beat_ids": [beat_id] if beat_id else [],
                    "beat_roles": [beat_role] if beat_role else [],
                    "semantic_anchors": list(beat_anchors),
                }
                source_audio_entries.append(entry)
                if original_id:
                    beat_audio_by_source_id.setdefault(original_id, []).append(entry)

    source_audio = [entry["audio"] for entry in source_audio_entries]
    variant_scene_end = max(
        (float(scene.get("start", 0)) + float(scene.get("duration", 0)) for scene in source_scenes),
        default=0.0,
    )
    variant_audio_end = max(
        (float(audio.get("start", 0)) + float(audio.get("duration", 0))
         for audio in source_audio if isinstance(audio, dict)),
        default=0.0,
    )
    variant_duration = max(variant_scene_end, variant_audio_end)
    variant_warnings = []
    if selected_variant and variant_duration > 0:
        if abs(variant_duration - declared_duration) > 0.05:
            variant_warnings.append(
                f"所选变体 {selected_variant.get('id')} 最晚画面/音轨结束于 {variant_duration:.3f}s，"
                f"与旧 project.duration {declared_duration:.3f}s 不同；迁移按画面与音轨的较晚结束时间定时长"
            )
        duration = variant_duration
    manifest_path = root / "assets" / "manifest.json"
    manifest = []
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise FilmError("MANIFEST_CORRUPT", "项目 assets/manifest.json 损坏，无法安全迁移", 422)
    by_id = {str(a.get("id")): a for a in manifest if isinstance(a, dict) and a.get("id")}
    for asset in raw_ir.get("assets", []) or []:
        if isinstance(asset, dict) and asset.get("id"):
            by_id.setdefault(str(asset["id"]), asset)

    source_assets_by_id = {
        str(asset.get("id")): asset
        for asset in (raw_ir.get("assets") or [])
        if isinstance(asset, dict) and asset.get("id")
    }

    def _source_asset_metadata(asset_id: str | None) -> str | None:
        if not asset_id:
            return None
        # Store useful source-provenance fields beside a clip without copying
        # raw filesystem paths. Composition AssetRef wins; manifest is fallback.
        raw_asset = source_assets_by_id.get(str(asset_id), {})
        catalog_asset = by_id.get(str(asset_id), {})
        fields = (
            "type", "duration", "width", "height", "fps", "prompt", "description",
            "keywords", "source", "license_note", "provenance", "rights_status",
        )
        metadata = {}
        for field in fields:
            value = raw_asset.get(field)
            if value in (None, "", [], {}):
                value = catalog_asset.get(field)
            if value not in (None, "", [], {}):
                metadata[field] = value
        if not metadata:
            return None
        return json.dumps(metadata, ensure_ascii=False, separators=(",", ":"), sort_keys=True)

    def asset_uri(asset_id):
        if not asset_id:
            raise FilmError("ASSET_ID_MISSING", "片段缺少 asset_id，无法生成素材引用", 422)
        item = by_id.get(str(asset_id), {})
        file_value = item.get("file") or ""
        if not file_value:
            try:
                from video_director import asset_catalog
                file_value = (asset_catalog.get_asset(str(asset_id)) or {}).get("file") or ""
            except Exception:
                pass
        if not file_value:
            try:
                from video_director import audio as vd_audio
                obj = vd_audio.scan_library().get(str(asset_id))
                file_value = getattr(obj, "file", "") if obj else ""
            except Exception:
                pass
        return _safe_storage_uri(pid, file_value)

    clips, tracks, pages, warnings = [], [], {}, []
    warnings.extend(variant_warnings)
    warnings.extend(source_archive_warnings)
    warnings.extend(beat_migration_warnings)
    warnings.extend(f"Style Registry：{warning}" for warning in style_parameter_warnings)
    if variants:
        if selected_variant:
            alternatives = [str(item.get("id")) for item in variants
                           if str(item.get("id")) != str(selected_variant.get("id"))]
            warnings.append(
                f"本次迁移选择变体 {selected_variant.get('id')}；film.html 是单条最终时间线，"
                f"其它 variants {alternatives or '无'} 不会被并入成片"
            )
            if selected_variant.get("style"):
                if builtin_style and variant_style_id:
                    warnings.append(
                        f"变体 {selected_variant.get('id')} 的注册风格 {normalized_style_id} 已执行字幕位置/字号"
                        "和旧式 zoom 动效映射；bgm_volume 仅作为未显式设置音量的 BGM 片段默认值；"
                        "transition_budget、sfx_density 尚未由 Film Runtime 执行。"
                        "完整原始 variant.style 仍保存在 data-source-variant-style"
                    )
                elif style_parameter_applied:
                    warnings.append(
                        f"变体 {selected_variant.get('id')} 的自定义 variant.style 已应用受支持参数："
                        + ", ".join(sorted(style_parameter_applied))
                        + "；其它参数已保留在 data-source-variant-style，未被猜测执行"
                    )
                else:
                    warnings.append(
                        f"变体 {selected_variant.get('id')} 的 variant.style 已保存在最终轨道的 "
                        "data-source-variant-style，但未匹配到可执行的内置风格；自定义参数不会被猜测执行"
                    )
            if selected_variant.get("metadata"):
                warnings.append(
                    f"变体 {selected_variant.get('id')} 的 metadata 已保存在最终轨道的 "
                    "data-source-variant-metadata，未被当作渲染指令执行"
                )
            if not selected_variant.get("scenes"):
                warnings.append(f"变体 {selected_variant.get('id')} 没有独立 scenes，当前使用顶层 scenes")
            if not selected_variant.get("tracks"):
                warnings.append(f"变体 {selected_variant.get('id')} 没有独立 tracks，当前使用顶层 audio")
        else:
            warnings.append(
                f"Composition 有 {len(variants)} 个 variants 但没有有效 active_variant_id；"
                "按顶层 scenes/audio 迁移，未隐式合并候选变体"
            )
    if raw_ir.get("origin_template_id") or raw_ir.get("origin_template_version"):
        warnings.append(
            "模板来源 lineage 已保存在最终轨道的 data-source-origin-template-id / "
            "data-source-origin-template-version；迁移不会反向修改模板"
        )
    source_fps = project_spec.get("fps", config.DEFAULT_FPS)
    if isinstance(source_fps, bool) or not isinstance(source_fps, int) or not 1 <= source_fps <= 60:
        raise FilmError("INVALID_FPS", f"旧项目帧率 {source_fps!r} 不在支持的 1–60 范围内，拒绝静默限制。", 422)
    if raw_ir.get("style_id"):
        if builtin_style and not variant_style_id and normalized_style_id == str(raw_ir.get("style_id")).removeprefix("style."):
            warnings.append(
                f"已执行注册风格 {normalized_style_id} 的字幕位置/字号和旧式 zoom 动效；"
                "bgm_volume 仅作为未显式设置音量的 BGM 片段默认值；transition_budget、sfx_density 尚未由 Film Runtime 执行"
            )
        elif not builtin_style:
            warnings.append(
                "style_id 已保存在最终轨道的 data-source-style-id；不会自动应用 Style Registry："
                "未匹配到内置风格，自定义视觉样式不会被猜测执行"
            )
    if raw_ir.get("style_contract"):
        mapped_contract_parts = []
        if contract_motion_temper in {"calm", "energetic", "cinematic"}:
            mapped_contract_parts.append("motion_temper")
        if "safe_zone" in style_contract_source:
            mapped_contract_parts.append("safe_zone subtitle margins")
        if not raw_ir.get("subtitle_style"):
            if isinstance(style_contract_palette, dict) and any(
                isinstance(style_contract_palette.get(key), str)
                and re.fullmatch(r"#[0-9a-fA-F]{6}", style_contract_palette.get(key) or "")
                for key in ("subtitle", "text", "foreground")
            ):
                mapped_contract_parts.append("palette subtitle/text/foreground")
            if isinstance(style_contract_typography, dict) and any(
                style_contract_typography.get(key) for key in ("font_family", "font", "font_size", "subtitle_font_size")
            ):
                mapped_contract_parts.append("typography font/size")
        warnings.append(
            "style_contract 已保存在最终轨道的 data-source-style-contract；"
            + ("已应用 " + ", ".join(mapped_contract_parts) + "；" if mapped_contract_parts else "")
            + "未识别的调色板/字体字段仍未编译为实际 CSS"
        )
    if raw_ir.get("continuity_links"):
        warnings.append(
            "continuity_links 已保存在最终轨道的 data-source-continuity-links；carry/morph 等动作尚未编译为播放行为"
        )
    references = raw_ir.get("references") or {}
    if references.get("references"):
        warnings.append(
            "ReferenceGraph 已保存在最终轨道的 data-source-reference-graph；引用图不会自动生成或插入未在时间线中的素材"
        )
    referenced_asset_ids = set()
    for scene_item in source_scenes:
        if not isinstance(scene_item, dict):
            continue
        for layer_item in scene_item.get("layers") or []:
            if isinstance(layer_item, dict) and layer_item.get("asset_id"):
                referenced_asset_ids.add(str(layer_item["asset_id"]))
        for beat_item in scene_item.get("beats") or []:
            if not isinstance(beat_item, dict):
                continue
            for layer_item in beat_item.get("layers") or []:
                if isinstance(layer_item, dict) and layer_item.get("asset_id"):
                    referenced_asset_ids.add(str(layer_item["asset_id"]))
    for audio_item in source_audio:
        if isinstance(audio_item, dict) and audio_item.get("asset_id"):
            referenced_asset_ids.add(str(audio_item["asset_id"]))
    for overlay_item in raw_ir.get("visual_overlays") or []:
        if isinstance(overlay_item, dict) and overlay_item.get("asset_id"):
            referenced_asset_ids.add(str(overlay_item["asset_id"]))
    for watermark_item in raw_ir.get("watermarks") or []:
        if isinstance(watermark_item, dict) and watermark_item.get("asset_id"):
            referenced_asset_ids.add(str(watermark_item["asset_id"]))
    unreferenced_assets_with_provenance = [
        asset for asset in (raw_ir.get("assets") or [])
        if isinstance(asset, dict) and asset.get("id")
        and str(asset["id"]) not in referenced_asset_ids
        and (
            asset.get("prompt") or asset.get("description") or asset.get("keywords")
            or asset.get("license_note") or asset.get("provenance") or asset.get("rights_status")
            or asset.get("source") not in (None, "", "uploaded", "local")
        )
    ]
    if unreferenced_assets_with_provenance:
        warnings.append(
            f"{len(unreferenced_assets_with_provenance)} 个未被选定时间线引用的素材带有来源/版权/提示词/描述元数据；"
            "完整原始值保存在 migration/source-composition.json，未附加到成片片段"
        )

    audio_lanes_by_id = {
        str(lane.get("id")): lane for lane in (raw_ir.get("audio_tracks") or [])
        if isinstance(lane, dict) and lane.get("id")
    }
    audio_lane_usage = {}
    for audio_item in source_audio:
        lane_id = str(audio_item.get("track_id") or "")
        if lane_id:
            audio_lane_usage[lane_id] = audio_lane_usage.get(lane_id, 0) + 1
    for lane_id, lane in audio_lanes_by_id.items():
        if lane.get("hidden"):
            warnings.append(
                f"旧音轨 {lane.get('name') or lane_id} hidden 表示时间线折叠；"
                "来源状态保存在 data-source-track-hidden，原分组折叠交互尚未迁移"
            )
        if audio_lane_usage.get(lane_id, 0) > 1:
            warnings.append(
                f"旧音轨 {lane.get('name') or lane_id} 含多个片段；片段会拆成独立 Film 轨道，"
                "只保留轨道标签，不保留原始分组关系"
            )

    subtitle_style = dict(raw_ir.get("subtitle_style") or {})
    if not raw_ir.get("subtitle_style") and (
        builtin_style
        or migrated_style.get("subtitle_font_size") is not None
        or migrated_style.get("subtitle_position") in {"top", "center", "bottom"}
        or migrated_style.get("subtitle_max_lines") is not None
    ):
        # SubtitleTrack rendering consumes absolute font_size and position.
        # Apply the built-in registered style only when no explicit subtitle
        # style was authored; explicit user styling always wins.
        if migrated_style.get("subtitle_font_size") is not None:
            subtitle_style["font_size"] = int(migrated_style["subtitle_font_size"])
        if migrated_style.get("subtitle_position") in {"top", "center", "bottom"}:
            subtitle_style["position"] = migrated_style["subtitle_position"]
        if migrated_style.get("subtitle_max_lines") is not None:
            subtitle_style["max_lines"] = int(migrated_style["subtitle_max_lines"])
    if "safe_zone" in style_contract_source:
        try:
            subtitle_style["safe_zone"] = _number(
                style_contract_source["safe_zone"], "style_contract safe_zone", 0.5, 1.0
            )
        except FilmError:
            style_parameter_warnings.append("style_contract safe_zone 越界，未应用")
    if not raw_ir.get("subtitle_style") and not builtin_style:
        if isinstance(style_contract_palette, dict):
            for key in ("subtitle", "text", "foreground"):
                value = style_contract_palette.get(key)
                if isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", value):
                    subtitle_style["color"] = value
                    break
        if isinstance(style_contract_typography, dict):
            font_name = style_contract_typography.get("font_family") or style_contract_typography.get("font")
            if isinstance(font_name, str) and re.fullmatch(r"[A-Za-z0-9 _-]{1,80}", font_name):
                subtitle_style["font"] = font_name
            font_size = style_contract_typography.get("subtitle_font_size") or style_contract_typography.get("font_size")
            if font_size not in (None, ""):
                try:
                    subtitle_style["font_size"] = int(round(_number(font_size, "style_contract font_size", 12, 160)))
                except FilmError:
                    style_parameter_warnings.append("style_contract typography.font_size 越界，未应用")
    unsupported_subtitle_style = []
    if subtitle_style.get("font"):
        font_name = str(subtitle_style.get("font"))
        if re.fullmatch(r"[A-Za-z0-9 _-]{1,80}", font_name):
            # _subtitle_page writes this font-family reference into the generated
            # HTML. The font file itself is not bundled, so remote machines may
            # fall back to the next family; report availability, not mapping loss.
            warnings.append(
                f"字幕 font-family={font_name!r} 已映射到字幕 HTML；"
                "字体文件未随迁移打包，目标系统未安装时会回退到后备字体"
            )
        else:
            unsupported_subtitle_style.append(
                "font（不符合 CSS 字体名白名单，已回退为系统后备字体）"
            )
    rendered_size = float(subtitle_style.get("font_size", subtitle_style.get("fontSize", float(subtitle_style.get("size", 1.0) or 1.0) * 54)) or 54)
    if rendered_size < 12 or rendered_size > 160:
        unsupported_subtitle_style.append("size（换算后的字号超出 12–160px，将被限制）")
    for field_name in ("color", "stroke_color"):
        field_value = str(subtitle_style.get(field_name) or ("#FFFFFF" if field_name == "color" else "#000000"))
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", field_value):
            unsupported_subtitle_style.append(field_name + "（不是 #RRGGBB 颜色，已回退为默认色）")
    background = str(subtitle_style.get("background") or "")
    if background and not re.fullmatch(r"#[0-9a-fA-F]{6}(?:@[0-9]*\.?[0-9]+)?", background):
        unsupported_subtitle_style.append("background（格式无效，已回退为透明）")
    if unsupported_subtitle_style:
        warnings.append(
            "旧字幕样式字段 " + ", ".join(unsupported_subtitle_style)
            + " 含未映射或尚未验证的字段"
        )
    if subtitle_style.get("mode") not in (None, "", "sentence"):
        warnings.append(
            "旧 subtitle_style.mode 不参与字幕 cue 粒度控制；"
            "当前 Runtime 仍按每条 cue 自身时间与文本渲染"
        )
    subtitle_track = raw_ir.get("subtitle_track") or {}
    if subtitle_track.get("style_id"):
        warnings.append("旧 subtitle_track.style_id 样式注册表引用未解析")
    if subtitle_track.get("source") not in (None, "", "tts_word_boundary"):
        warnings.append("旧字幕对齐来源元数据未写入 film.html")
    if subtitle_track.get("mode") not in (None, "", "sentence"):
        warnings.append("旧字幕 mode 元数据未写入 film.html；仅保留 cue 时间与文本")

    visual_tracks = raw_ir.get("visual_tracks") or []
    visual_lanes_by_id = {
        str(lane.get("id")): lane for lane in visual_tracks
        if isinstance(lane, dict) and lane.get("id")
    }
    if any(lane.get("hidden") for lane in visual_tracks if isinstance(lane, dict)):
        warnings.append(
            "旧视觉轨道 hidden 表示时间线折叠而不是画面隐藏；来源状态保存在 data-source-track-hidden，"
            "原分组折叠交互尚未迁移"
        )
    overlay_lane_counts: dict[str, int] = {}
    for overlay in raw_ir.get("visual_overlays") or []:
        if not isinstance(overlay, dict):
            continue
        lane_id = str(overlay.get("track_id") or "overlay-main")
        overlay_lane_counts[lane_id] = overlay_lane_counts.get(lane_id, 0) + 1
    grouped_lanes = [
        lane_id for lane_id, count in overlay_lane_counts.items() if count > 1
    ]
    if grouped_lanes:
        warnings.append(
            "旧视觉轨道包含多片段分组 " + ", ".join(sorted(grouped_lanes))
            + "；FilmDocument 为允许不同片段重叠而拆成独立物理轨道，"
              "来源分组 ID/顺序保存在 data-source-track-*，组联动编辑尚未迁移"
        )

    for scene in source_scenes:
        scene_id = str(scene.get("id") or "unknown")
        scene_selections = [
            item for item in (scene.get("selections") or []) if isinstance(item, dict)
        ]
        matched_selection_ids: set[str] = set()
        if any(scene.get(name) for name in (
            "entrance_state", "exit_state", "continuity_in", "continuity_out"
        )):
            warnings.append(
                f"场景 {scene_id} 的入口/出口状态与 continuity link 已保存在 film.html 的 data-source-* 元数据；"
                "状态比较、carry/morph 等连续性动作尚未编译为播放行为"
            )
        scene_text = str(scene.get("text") or "").strip()
        # scene.text 现在会在下方自动合成为字幕 cue（见 cues 合成逻辑），
        # 不再产生「字幕未生成」警告。
        if scene.get("human_locked"):
            warnings.append(
                f"场景 {scene_id} 的 human_locked 是 AI 规划锁，不等同于 Film 图层编辑锁；"
                "该锁定语义尚未迁移，原值仅保存在 migration/source-composition.json"
            )
        scene_start = _number(scene.get("start", 0), "scene start", 0)

        # SceneIR.layers are the flattened scene composition. Beat.layers can
        # contain additional visual layers or repeat the same typed Layer.
        # Merge exact repeats into provenance tags; render distinct Beat layers.
        scene_layer_entries = []
        scene_layer_by_signature: dict[str, dict] = {}
        scene_layer_by_source_id: dict[str, list[dict]] = {}

        def _beat_layer_signature(value: dict) -> str:
            return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)

        def _attach_beat_layer_metadata(entry: dict, beat: dict) -> None:
            beat_id = str(beat.get("id") or "")
            beat_role = str(beat.get("role") or "")
            anchors = [anchor for anchor in (beat.get("semantic_anchors") or []) if isinstance(anchor, dict)]
            if beat_id and beat_id not in entry["beat_ids"]:
                entry["beat_ids"].append(beat_id)
            if beat_role and beat_role not in entry["beat_roles"]:
                entry["beat_roles"].append(beat_role)
            for anchor in anchors:
                if anchor not in entry["semantic_anchors"]:
                    entry["semantic_anchors"].append(anchor)

        for scene_layer in scene.get("layers") or []:
            entry = {
                "layer": scene_layer, "beat_ids": [], "beat_roles": [], "semantic_anchors": [],
                "beat_instance": False,
            }
            scene_layer_entries.append(entry)
            if not isinstance(scene_layer, dict):
                continue
            signature = _beat_layer_signature(scene_layer)
            scene_layer_by_signature.setdefault(signature, entry)
            source_id = str(scene_layer.get("id") or scene_layer.get("clip_id") or "")
            if source_id:
                scene_layer_by_source_id.setdefault(source_id, []).append(entry)

        semantic_only_beats = []
        for beat in scene.get("beats") or []:
            if not isinstance(beat, dict):
                continue
            beat_layers = [item for item in (beat.get("layers") or []) if isinstance(item, dict)]
            beat_audio = [item for item in (beat.get("audio") or []) if isinstance(item, dict)]
            matched_any = False
            for beat_layer in beat_layers:
                signature = _beat_layer_signature(beat_layer)
                existing = scene_layer_by_signature.get(signature)
                if existing is not None:
                    _attach_beat_layer_metadata(existing, beat)
                    matched_any = True
                    continue

                source_id = str(beat_layer.get("id") or beat_layer.get("clip_id") or "")
                collisions = scene_layer_by_source_id.get(source_id, []) if source_id else []
                if collisions:
                    warnings.append(
                        f"场景 {scene_id} 的 Beat 图层 ID {source_id} 与 scene.layers 内容不一致；"
                        "作为独立图层保留，不覆盖原始图层"
                    )
                entry = {
                    "layer": beat_layer, "beat_ids": [], "beat_roles": [],
                    "semantic_anchors": [], "beat_instance": True,
                }
                _attach_beat_layer_metadata(entry, beat)
                scene_layer_entries.append(entry)
                scene_layer_by_signature.setdefault(signature, entry)
                if source_id:
                    scene_layer_by_source_id.setdefault(source_id, []).append(entry)
                matched_any = True

            if not matched_any and not beat_audio and (beat.get("role") or beat.get("semantic_anchors")):
                semantic_only_beats.append(str(beat.get("id") or "unknown"))
        if semantic_only_beats:
            warnings.append(
                f"场景 {scene_id} 的 Beat {', '.join(semantic_only_beats)} 仅含 role/semantic_anchors；"
                "这些创作标签没有等价的渲染属性，完整值保存在 migration/source-composition.json"
            )

        # SceneIR.camera is scoped to the scene; unlike the composition-wide
        # camera_tracks collection, its keyframe times are scene-local.
        scene_camera_tracks = raw_ir.get("camera_tracks") or []
        scene_camera_failed = False
        raw_scene_camera = scene.get("camera")
        if raw_scene_camera:
            if not isinstance(raw_scene_camera, dict):
                warnings.append(f"场景 {scene_id} 的 scene.camera 格式无效，摄影机运动未迁移")
                scene_camera_tracks = []
                scene_camera_failed = True
            else:
                shifted_camera = dict(raw_scene_camera)
                shifted_frames = []
                try:
                    raw_frames = raw_scene_camera.get("keyframes") or []
                    if not isinstance(raw_frames, list):
                        raise FilmError("INVALID_SCENE_CAMERA", "keyframes 必须是数组")
                    for frame in raw_frames:
                        if not isinstance(frame, dict):
                            raise FilmError("INVALID_SCENE_CAMERA", "keyframe 必须是对象")
                        local_at = _number(
                            frame.get("at"), f"scene {scene_id}.camera.at", 0
                        )
                        shifted_frames.append({**frame, "at": scene_start + local_at})
                    shifted_camera["keyframes"] = shifted_frames
                    scene_camera_tracks = [shifted_camera]
                    if raw_ir.get("camera_tracks"):
                        warnings.append(
                            f"场景 {scene_id} 同时含 scene.camera 与全局 camera_tracks；"
                            "场景内图层优先使用 scene.camera，避免重复叠加摄影机变换"
                        )
                except FilmError as exc:
                    warnings.append(f"场景 {scene_id} 的 scene.camera 未迁移：{exc}")
                    scene_camera_tracks = []
                    scene_camera_failed = True
        elif raw_ir.get("camera_tracks"):
            scene_camera_tracks = raw_ir.get("camera_tracks") or []
        for idx, layer_entry in enumerate(scene_layer_entries):
            layer = layer_entry["layer"]
            kind = str(layer.get("type") or "") if isinstance(layer, dict) else ""
            if kind == "gap":
                gap_start = scene_start + _number(
                    layer.get("start", 0),
                    f"scene {scene_id} intentional gap start",
                    0,
                )
                gap_duration = _number(
                    layer.get("duration"),
                    f"scene {scene_id} intentional gap duration",
                    0.001,
                )
                source_layer_id = str(
                    layer.get("id") or layer.get("clip_id") or f"layer-{idx + 1}"
                )
                gap_id = _safe_id(f"gap-{scene_id}-{source_layer_id}-{idx + 1}", "gap")
                gap_clip = create_intentional_gap(
                    gap_duration, at=gap_start, clip_id=gap_id
                )
                gap_clip["attrs"].update({
                    "data-source-id": source_layer_id,
                    "data-source-scene-id": str(scene_id),
                    "data-source-track-id": str(layer.get("track_id") or ""),
                })
                if layer.get("locked"):
                    gap_clip["attrs"]["data-clip-locked"] = ""
                gap_end = clip_end(gap_clip)
                can_share_main_track = not clips or (
                    idx == 0 and gap_end is not None and all(
                        clip_end(existing) is not None
                        and (
                            clip_end(existing) <= gap_start + 0.001
                            or _number(existing["attrs"].get("at", 0), "existing clip at", 0) >= gap_end - 0.001
                        )
                        for existing in clips
                    )
                )
                if can_share_main_track:
                    clips.append(gap_clip)
                else:
                    gap_track_id = _safe_id("track-layer-" + gap_id, "track")
                    tracks.append({
                        "id": gap_track_id,
                        "attrs": {
                            "id": gap_track_id,
                            "data-label": f"有意留白 {scene_id}/{idx + 1}",
                            "data-render-z-index": str(max(0, idx)),
                            "style": f"z-index:{max(0, idx)}",
                        },
                        "clips": [gap_clip],
                    })
                continue
            if kind == "unmatched":
                unmatched_start = scene_start + _number(
                    layer.get("start", 0),
                    f"scene {scene_id} unmatched start",
                    0,
                )
                unmatched_duration = _number(
                    layer.get("duration"),
                    f"scene {scene_id} unmatched duration",
                    0.001,
                )
                requirement = str(
                    layer.get("text") or scene.get("text") or ""
                ).strip()
                if not requirement:
                    warnings.append(
                        f"场景 {scene_id} unmatched 图层缺少镜头需求，已跳过"
                    )
                    continue
                source_layer_id = str(
                    layer.get("id") or layer.get("clip_id") or f"layer-{idx + 1}"
                )
                slot_id = _safe_id(
                    f"unmatched-{scene_id}-{source_layer_id}-{idx + 1}", "unmatched"
                )
                slot = create_unmatched_slot(
                    requirement,
                    unmatched_duration,
                    at=unmatched_start,
                    reason=str(layer.get("unmatched_reason") or "UNMATCHED_IN_SOURCE_COMPOSITION"),
                    clip_id=slot_id,
                )
                slot["attrs"].update({
                    "data-source-id": source_layer_id,
                    "data-source-scene-id": str(scene_id),
                    "data-source-track-id": str(layer.get("track_id") or ""),
                })
                if layer.get("locked"):
                    slot["attrs"]["data-clip-locked"] = ""
                slot_end = clip_end(slot)
                can_share_main_track = not clips or (
                    idx == 0 and slot_end is not None and all(
                        clip_end(existing) is not None
                        and (
                            clip_end(existing) <= unmatched_start + 0.001
                            or _number(existing["attrs"].get("at", 0), "existing clip at", 0) >= slot_end - 0.001
                        )
                        for existing in clips
                    )
                )
                if can_share_main_track:
                    clips.append(slot)
                else:
                    slot_track_id = _safe_id("track-layer-" + slot_id, "track")
                    tracks.append({
                        "id": slot_track_id,
                        "attrs": {
                            "id": slot_track_id,
                            "data-label": f"未匹配镜头 {scene_id}/{idx + 1}",
                            "data-render-z-index": str(max(0, idx)),
                            "style": f"z-index:{max(0, idx)}",
                        },
                        "clips": [slot],
                    })
                continue
            if kind not in {"video", "image"}:
                warnings.append(f"场景 {scene.get('id')} 图层 {idx + 1} 类型 {kind} 尚不能无损迁移")
                continue
            if not str(layer.get("asset_id") or "").strip():
                # 历史脏数据（修复前的素材池幽灵引用）：该图层素材 id 为空，无法
                # 生成素材引用。跳过该图层并如实告知，不再一条坏数据炸掉整个迁移。
                warnings.append(
                    f"场景 {scene.get('id')} 图层 {idx + 1} 缺少 asset_id，已跳过（素材引用缺失）")
                continue
            uri = asset_uri(layer.get("asset_id"))
            d = _number(layer.get("duration"), "layer duration", 0.001)
            speed = _number(layer.get("speed", 1), "layer speed", 0.25, 4) if kind == "video" else 1.0
            src_in = _number(layer.get("source_in", 0), "source_in", 0) if kind == "video" else 0
            src_out = _number(layer.get("source_out") if kind == "video" and layer.get("source_out") is not None else src_in + d * speed, "source_out", src_in + 0.001)
            cid = _safe_id(f"main-{scene.get('id','scene')}-{idx + 1}", "clip")
            layer_timeline_start = scene_start + _number(layer.get("start", 0), "layer start", 0)
            attrs = {"id": cid, "src": f"{uri}#t={_fmt(src_in)},{_fmt(src_out)}", "at": _fmt(layer_timeline_start), "data-asset-id": str(layer.get("asset_id") or ""), "data-source-id": str(layer.get("id") or layer.get("clip_id") or ""), "data-source-scene-id": str(scene.get("id") or ""), "data-source-track-id": str(layer.get("track_id") or "")}
            asset_metadata = _source_asset_metadata(str(layer.get("asset_id") or ""))
            if asset_metadata:
                attrs["data-source-asset-metadata"] = asset_metadata
            scene_metadata_attrs = {
                "semantic_role": "data-source-scene-semantic-role",
                "intent": "data-source-scene-intent",
                "visual_intent": "data-source-scene-visual-intent",
                "selected_candidate_id": "data-source-selected-candidate-id",
                "origin_recipe_id": "data-source-origin-recipe-id",
                "origin_recipe_version": "data-source-origin-recipe-version",
            }
            for source_field, target_attr in scene_metadata_attrs.items():
                source_value = scene.get(source_field)
                if source_value not in (None, ""):
                    attrs[target_attr] = str(source_value)
            for source_field, target_attr in (
                ("entrance_state", "data-source-entrance-state"),
                ("exit_state", "data-source-exit-state"),
                ("continuity_in", "data-source-continuity-in"),
                ("continuity_out", "data-source-continuity-out"),
            ):
                source_value = scene.get(source_field)
                if source_value is not None:
                    attrs[target_attr] = json.dumps(
                        source_value, ensure_ascii=False, separators=(",", ":")
                    )
            clip_timeline_end = layer_timeline_start + d
            clip_selections = []
            for selection in scene_selections:
                selection_id = str(selection.get("id") or "")
                selection_start = _number(selection.get("start"), f"selection {selection_id}.start", 0)
                selection_end = _number(selection.get("end"), f"selection {selection_id}.end", selection_start + 0.001)
                if selection_end <= layer_timeline_start + 1e-6 or selection_start >= clip_timeline_end - 1e-6:
                    continue
                clip_selections.append({
                    "id": selection_id,
                    "text": str(selection.get("text") or ""),
                    "start": selection_start,
                    "end": selection_end,
                })
                if selection_id:
                    matched_selection_ids.add(selection_id)
            if clip_selections:
                attrs["data-source-selections"] = json.dumps(
                    clip_selections, ensure_ascii=False, separators=(",", ":")
                )
            if layer_entry["beat_ids"]:
                attrs["data-source-beat-ids"] = json.dumps(layer_entry["beat_ids"], ensure_ascii=False, separators=(",", ":"))
                attrs["data-source-beat-roles"] = json.dumps(layer_entry["beat_roles"], ensure_ascii=False, separators=(",", ":"))
                attrs["data-source-semantic-anchors"] = json.dumps(layer_entry["semantic_anchors"], ensure_ascii=False, separators=(",", ":"))
            if layer_entry["beat_instance"]:
                attrs["data-source-beat-layer"] = "true"
            if selected_variant:
                attrs["data-source-variant-id"] = str(selected_variant.get("id") or "")
                attrs["data-source-variant-version"] = str(selected_variant.get("version", 1))
            if kind == "video" and abs(speed - 1) > 1e-6:
                attrs["speed"] = _fmt(speed)
            unsupported_layer_fields = []
            raw_transform = layer.get("transform") or {}
            base_transform = _film_transform_metadata(
                raw_transform, stage["width"], stage["height"], stage["width"], stage["height"]
            )
            raw_layer_keyframes = layer.get("keyframes") or []
            volume_tracks = [
                track for track in raw_layer_keyframes
                if isinstance(track, dict) and str(track.get("property") or "") == "volume"
            ] if isinstance(raw_layer_keyframes, list) else []
            mask_layer_tracks = [
                track for track in raw_layer_keyframes
                if isinstance(track, dict) and str(track.get("property") or "") == "mask_path"
            ] if isinstance(raw_layer_keyframes, list) else []
            visual_keyframes = [
                track for track in raw_layer_keyframes
                if not isinstance(track, dict) or str(track.get("property") or "") not in {"volume", "mask_path"}
            ] if isinstance(raw_layer_keyframes, list) else raw_layer_keyframes
            channels, unsupported_keyframes = _film_keyframes(visual_keyframes, d)
            unsupported_layer_fields.extend(f"keyframes:{field}" for field in unsupported_keyframes)

            # CameraTrack is global to the Composition, so apply its supported
            # orthographic 2D projection to every scene layer, not only PiP
            # overlays. The same frame(t) contract then drives both preview
            # and offline rendering. Existing explicit camera channels win.
            camera_channels, camera_warnings = _film_camera_channels(
                scene_camera_tracks if not scene_camera_failed else [],
                layer_timeline_start, d
            )
            unsupported_layer_fields.extend(camera_warnings)
            current_properties = {
                str(channel.get("property") or "")
                for channel in channels if isinstance(channel, dict)
            }
            for camera_channel in camera_channels:
                camera_property = str(camera_channel.get("property") or "")
                if camera_property in current_properties:
                    unsupported_layer_fields.append(
                        f"CameraTrack 的 {camera_property} 与图层显式关键帧冲突；保留显式关键帧"
                    )
                    continue
                channels.append(camera_channel)
                current_properties.add(camera_property)

            if volume_tracks:
                if kind == "video":
                    volume_envelope, volume_warnings = _film_volume_envelope(volume_tracks, d)
                    if volume_envelope:
                        attrs["volume_envelope"] = json.dumps(
                            volume_envelope, ensure_ascii=False, separators=(",", ":")
                        )
                    unsupported_layer_fields.extend(f"音量包络迁移提示：{warning}" for warning in volume_warnings)
                else:
                    unsupported_layer_fields.append("图片层的 volume 关键帧无对应音轨，未迁移")
            explicit_channel_properties = {
                str(channel.get("property") or "") for channel in channels
                if isinstance(channel, dict)
            }
            channels, motion_warning = _motion_keyframes(layer.get("motion"), d, base_transform, channels, legacy_motion_intensity)
            if motion_warning:
                unsupported_layer_fields.append(motion_warning)
            # Registered StyleContract image-motion intensity also applies when
            # the old Layer had no explicit motion preset, matching the old
            # renderer's default image-motion behavior. Explicit scale channels,
            # transform recipe channels and non-image media keep their own rules.
            has_scale_channel = any(
                isinstance(channel, dict) and channel.get("property") == "scale"
                for channel in channels
            )
            if kind == "image" and style_motion_enabled and not layer.get("motion") and not has_scale_channel:
                channels, style_motion_warning = _motion_keyframes(
                    "slow_zoom_in", d, base_transform, channels, legacy_motion_intensity
                )
                if style_motion_warning:
                    unsupported_layer_fields.append(style_motion_warning)
            recipe_channels, recipe_warnings = _film_motion_recipe_keyframes(layer, d)
            current_channel_properties = {
                str(channel.get("property") or "") for channel in channels
                if isinstance(channel, dict)
            }
            for recipe_channel in recipe_channels:
                prop = str(recipe_channel.get("property") or "")
                if prop in explicit_channel_properties:
                    unsupported_layer_fields.append(
                        f"motion_recipe {layer.get('motion_recipe_id')} 的 {prop} 与显式关键帧冲突；保留显式关键帧"
                    )
                    continue
                # A pinned MotionRecipe takes precedence over the deprecated
                # shorthand motion preset when both write the same channel.
                if prop in current_channel_properties:
                    channels = [
                        channel for channel in channels
                        if channel.get("property") != prop
                    ]
                channels.append(recipe_channel)
                current_channel_properties.add(prop)
            unsupported_layer_fields.extend(
                f"motion recipe: {warning}" for warning in recipe_warnings
            )
            if layer.get("motion_recipe_id"):
                attrs["data-motion-recipe-id"] = str(layer.get("motion_recipe_id"))
                attrs["data-motion-recipe-version"] = str(layer.get("motion_version") or "")
                attrs["data-motion-instance"] = json.dumps(
                    layer.get("motion_instance") or {},
                    ensure_ascii=False, separators=(",", ":")
                )
            # CameraTrack selection and scene-local precedence were resolved above in
            # scene_camera_tracks. Do not re-apply the global track here: when a
            # scene has its own camera this would emit false conflict warnings and
            # could mix camera channels if their supported property sets diverge.
            fit_mode = str(layer.get("fit_mode") or "cover")
            if fit_mode not in {"cover", "contain", "fill", "none", "scale-down"}:
                unsupported_layer_fields.append(f"fit_mode:{fit_mode}")
                fit_mode = "cover"
            known_motion = layer.get("motion") in {"slow_zoom_in", "slow_zoom_out", "pan_left", "pan_right"}
            if raw_transform or channels or known_motion:
                _apply_film_transform(attrs, base_transform, channels, fit_mode)
            else:
                attrs["style"] = f"left:0px;top:0px;width:{stage['width']}px;height:{stage['height']}px;object-fit:{fit_mode}"
            if layer.get("animation"):
                unsupported_layer_fields.append("animation")
            raw_mask = layer.get("mask")
            mask_tracks = list(mask_layer_tracks)
            if isinstance(raw_mask, dict) and isinstance(raw_mask.get("keyframes"), list):
                mask_tracks.extend(raw_mask.get("keyframes") or [])
            mask_keyframes, mask_keyframe_warnings = _film_mask_keyframes(mask_tracks, d)
            unsupported_layer_fields.extend(f"mask:{warning}" for warning in mask_keyframe_warnings)
            if isinstance(raw_mask, dict) and raw_mask.get("inverted") and mask_keyframes:
                # The Runtime currently accepts only a positive polygon clip-path.
                # Applying these frames would turn an inverted mask into its opposite,
                # which is worse than explicitly leaving the source mask unapplied.
                unsupported_layer_fields.append(
                    "inverted 动态蒙版无法由当前 Runtime 无损表达；未应用正向关键帧，原始值保留于源副本"
                )
                mask_keyframes = []
            mask_clip_path = None
            if raw_mask:
                mask_clip_path, mask_warnings = _film_mask_clip_path(
                    raw_mask, allow_empty_path=bool(mask_keyframes)
                )
                unsupported_layer_fields.extend(f"mask:{warning}" for warning in mask_warnings)
                if raw_mask.get("animated") and not mask_keyframes:
                    unsupported_layer_fields.append("蒙版标记为 animated，但没有可迁移的 mask_path 关键帧")
            channels_affect_geometry = any(
                channel.get("property") in {
                    "x", "y", "scale", "rotation", "camera_x", "camera_y", "camera_scale",
                    # Offset channels use CSS translate; a stage-space mask must
                    # stay anchored to the composition rather than follow the clip.
                    "offset_x", "offset_y",
                }
                for channel in channels
            )
            transform_affects_geometry = bool(
                raw_transform
                and (
                    abs(float(base_transform["x"]) - 0.5) > 1e-6
                    or abs(float(base_transform["y"]) - 0.5) > 1e-6
                    or abs(float(base_transform["scale"]) - 1.0) > 1e-6
                    or abs(float(base_transform["rotation"])) > 1e-6
                    # Non-center anchors alter rendered geometry even when x/y/scale
                    # equal their defaults, so they must use the composition mask host.
                    or str(base_transform.get("anchor") or "center") != "center"
                )
            )
            mask_geometry_conflict = channels_affect_geometry or transform_affects_geometry or known_motion
            # CompositionIR mask coordinates belong to the composition stage. If
            # the media clip is transformed or animated, attach its mask to a
            # stage-sized wrapper instead of the transformed media's local box.
            # This preserves both the static mask and animated mask_path geometry.
            if mask_geometry_conflict and (mask_clip_path is not None or mask_keyframes):
                attrs["data-film-mask-space"] = "composition"
            if mask_keyframes:
                attrs["data-film-mask-keyframes"] = json.dumps(
                    mask_keyframes, ensure_ascii=False, separators=(",", ":")
                )
                if mask_clip_path is None:
                    first_polygon = mask_keyframes[0]["value"]
                    mask_clip_path = "polygon(" + ", ".join(
                        f"{_fmt(x * 100)}% {_fmt(y * 100)}%" for x, y in first_polygon
                    ) + ")"
            if mask_clip_path:
                attrs["style"] += ";clip-path:" + mask_clip_path
            if layer.get("locked"):
                attrs["data-clip-locked"] = ""
            clip_record = {"id": cid, "tag": "video" if kind == "video" else "img", "attrs": attrs}
            clip_at = _number(attrs.get("at", 0), "clip at", 0)
            clip_end_at = clip_end(clip_record)
            can_share_main_track = not clips or (
                idx == 0 and clip_end_at is not None and all(
                    clip_end(existing) is not None
                    and (
                        clip_end(existing) <= clip_at + 0.001
                        or _number(existing["attrs"].get("at", 0), "existing clip at", 0) >= clip_end_at - 0.001
                    )
                    for existing in clips
                )
            )
            if can_share_main_track:
                clips.append(clip_record)
            else:
                layer_track_id = _safe_id("track-layer-" + cid, "track")
                layer_track = {
                    "id": layer_track_id,
                    "attrs": {
                        "id": layer_track_id,
                        "data-label": f"图层 {scene_id}/{idx + 1}",
                        "data-render-z-index": str(max(0, idx)),
                        "style": f"z-index:{max(0, idx)}",
                    },
                    "clips": [clip_record],
                }
                tracks.append(layer_track)
            if kind == "image" and (
                abs(_number(layer.get("speed", 1), "image speed", 0.001) - 1) > 1e-6
                or _number(layer.get("source_in", 0), "image source_in", 0) > 0
                or layer.get("source_out") is not None
            ):
                unsupported_layer_fields.append("image source timing/speed")
            if unsupported_layer_fields:
                warnings.append(
                    f"片段 {cid} 字段 " + ", ".join(unsupported_layer_fields) + " 尚未无损迁移"
                )
        unmatched_selections = [
            selection for selection in scene_selections
            if str(selection.get("id") or "") not in matched_selection_ids
        ]
        if unmatched_selections:
            warnings.append(
                f"场景 {scene_id} 的 Selection 未与任何可渲染画面区间相交："
                + ", ".join(str(selection.get("id") or "unknown") for selection in unmatched_selections)
                + "；原始绝对时间与文本仍保存在 migration/source-composition.json"
            )
    # Put each overlapping overlay/audio item on its own physical section; OpenFilm tracks may not overlap internally.
    def one_clip_track(track_id, label, clip):
        return {"id": track_id, "attrs": {"id": track_id, "data-label": label}, "clips": [clip]}

    visual_overlay_items = list(raw_ir.get("visual_overlays") or [])
    visual_overlay_items.sort(key=lambda overlay: (
        int(visual_lanes_by_id.get(str(overlay.get("track_id") or ""), {}).get("order", 999)),
        _number(overlay.get("start", 0), "overlay start", 0),
        str(overlay.get("id") or ""),
    ))
    # Each overlay is lifted to its own physical Film track, so CSS z-index on
    # the clip itself cannot order it against another track. Reassign a compact
    # render z-index by (source track order, authored z_index), keeping every
    # overlay inside the overlay band below subtitles/watermarks.
    stack_order = sorted(
        enumerate(visual_overlay_items),
        key=lambda entry: (
            int(visual_lanes_by_id.get(str(entry[1].get("track_id") or ""), {}).get("order", 999)),
            int(_number(entry[1].get("z_index", 0), "overlay z_index", -100000, 100000)),
            str(entry[1].get("id") or ""),
            entry[0],
        ),
    )
    overlay_render_z_by_object = {
        id(overlay): 100001 + rank
        for rank, (_original_index, overlay) in enumerate(stack_order)
    }
    for idx, overlay in enumerate(visual_overlay_items):
        asset_item = by_id.get(str(overlay.get("asset_id") or ""), {})
        asset_file = str(asset_item.get("file") or "")
        suffix = Path(asset_file).suffix.lower()
        inferred_kind = "image" if suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"} else "video"
        kind = str(overlay.get("type") or overlay.get("kind") or asset_item.get("type") or inferred_kind).lower()
        if kind not in {"video", "image"}:
            warnings.append(f"叠加层 {overlay.get('id')} 类型 {kind} 尚不能无损迁移")
            continue
        if not str(overlay.get("asset_id") or "").strip():
            warnings.append(f"叠加层 {overlay.get('id')} 缺少 asset_id，已跳过（素材引用缺失）")
            continue
        uri = asset_uri(overlay.get("asset_id"))
        at, d = _number(overlay.get("start", 0), "overlay start", 0), _number(overlay.get("duration"), "overlay duration", 0.001)
        camera_channels, camera_warnings = _film_camera_channels(raw_ir.get("camera_tracks") or [], at, d)
        warnings.extend(camera_warnings)
        speed = _number(overlay.get("speed", 1), "overlay speed", 0.25, 4)
        src_in = _number(overlay.get("source_in", 0), "overlay source_in", 0)
        src_out = src_in + d * (speed if kind == "video" else 1)
        cid = _safe_id(f"overlay-{overlay.get('id') or idx + 1}", "clip")
        presentation = str(overlay.get("presentation_mode") or "picture_in_picture")
        opacity = _number(overlay.get("opacity", 1), f"overlay {cid} opacity", 0, 1)
        z_index = int(_number(overlay.get("z_index", 0), f"overlay {cid} z_index", -100000, 100000))
        if presentation == "full_frame":
            x, y, w, h = 0.0, 0.0, float(stage["width"]), float(stage["height"])
        else:
            x = _number(overlay.get("x", 0.65), "overlay x", 0, 1) * stage["width"]
            y = _number(overlay.get("y", 0.1), "overlay y", 0, 1) * stage["height"]
            w = _number(overlay.get("width", 0.3), "overlay width", 0.001, 1) * stage["width"]
            h = _number(overlay.get("height", 0.3), "overlay height", 0.001, 1) * stage["height"]
        fit = "contain" if overlay.get("fit_mode") == "contain" else "cover"
        attrs = {"id": cid, "src": f"{uri}#t={_fmt(src_in)},{_fmt(src_out)}", "at": _fmt(at),
                 "data-asset-id": str(overlay.get("asset_id") or ""), "data-source-id": str(overlay.get("id") or ""), "opacity": _fmt(opacity)}
        asset_metadata = _source_asset_metadata(str(overlay.get("asset_id") or ""))
        if asset_metadata:
            attrs["data-source-asset-metadata"] = asset_metadata
        if selected_variant:
            attrs["data-source-variant-id"] = str(selected_variant.get("id") or "")
            attrs["data-source-variant-version"] = str(selected_variant.get("version", 1))
        source_lane_id = str(overlay.get("track_id") or "")
        source_lane = visual_lanes_by_id.get(source_lane_id, {})
        if source_lane_id:
            attrs["data-source-track-id"] = source_lane_id
            attrs["data-source-track-order"] = str(int(source_lane.get("order", 0)))
            attrs["data-source-track-name"] = str(source_lane.get("name") or source_lane_id)
        if source_lane.get("hidden"):
            attrs["data-source-track-hidden"] = "true"
        raw_overlay_transform = overlay.get("transform")
        if raw_overlay_transform:
            overlay_transform = _film_transform_metadata(
                raw_overlay_transform, stage["width"], stage["height"], w, h
            )
            overlay_transform["opacity"] = float(overlay_transform["opacity"]) * opacity
            _apply_film_transform(attrs, overlay_transform, camera_channels, fit)
        elif camera_channels:
            overlay_transform = _film_transform_metadata({
                "x": (x + w / 2) / stage["width"],
                "y": (y + h / 2) / stage["height"],
                "scale": 1, "rotation": 0, "opacity": opacity, "anchor": "center",
            }, stage["width"], stage["height"], w, h)
            _apply_film_transform(attrs, overlay_transform, camera_channels, fit)
        else:
            style = f"left:{_fmt(x)}px;top:{_fmt(y)}px;width:{_fmt(w)}px;height:{_fmt(h)}px;opacity:{_fmt(opacity)};object-fit:{fit}"
            attrs["style"] = style
        attrs["style"] += f";z-index:{z_index}"
        if kind == "video" and abs(speed - 1) > 1e-6:
            attrs["speed"] = _fmt(speed)
        source_audio_enabled = bool(overlay.get("source_audio_enabled"))
        source_audio_volume = _number(overlay.get("source_audio_volume", 1), "overlay source audio volume", 0, 2)
        if kind == "video":
            if source_audio_enabled:
                attrs["volume"] = _fmt(source_audio_volume)
            else:
                attrs["muted"] = ""
        elif source_audio_enabled or abs(source_audio_volume - 1) > 1e-6:
            warnings.append(f"叠加层 {cid} 是静态图片，source_audio_enabled/source_audio_volume 无适用音轨")
        tid = _safe_id("track-" + cid, "track")
        source_label = str(source_lane.get("name") or "叠加画面")
        overlay_track = one_clip_track(tid, source_label, {"id": cid, "tag": kind, "attrs": attrs})
        # Track-level stacking decides overlay order across independent CSS contexts.
        # The clip's own z-index remains authored metadata within that track.
        render_z_index = overlay_render_z_by_object[id(overlay)]
        overlay_track["attrs"]["data-render-z-index"] = str(render_z_index)
        overlay_track["attrs"]["style"] = f"z-index:{render_z_index}"
        if source_lane.get("locked"):
            overlay_track["attrs"]["locked"] = ""
        if source_lane.get("hidden"):
            # Source "hidden" folds a timeline lane; FilmDocument "hidden" suppresses rendering.
            # Preserve it as metadata instead of muting the picture.
            overlay_track["attrs"]["data-source-track-hidden"] = "true"
        if source_lane_id:
            overlay_track["attrs"]["data-source-track-id"] = source_lane_id
            overlay_track["attrs"]["data-source-track-order"] = str(int(source_lane.get("order", 0)))
        tracks.append(overlay_track)

    subtitle = subtitle_track
    cues = subtitle.get("cues") or []
    # 旁白文案在 scenes 里（text + start + duration），即使上游没有生成显式
    # subtitle_track.cues，也应合成字幕轨——否则生成的视频没有字幕。
    # 这是基本功能，不是可选增强。
    if not cues:
        synthesized = []
        for scene in source_scenes:
            scene_text = str(scene.get("text") or "").strip()
            if not scene_text:
                continue
            start = _number(scene.get("start", 0), "scene start", 0)
            scene_duration = _number(scene.get("duration", 0), "scene duration", 0)
            if scene_duration <= 0:
                continue
            synthesized.append({
                "start": start,
                "end": start + scene_duration,
                "text": scene_text,
            })
        if synthesized:
            cues = synthesized
    if cues:
        pages["scenes/subtitles.html"] = _subtitle_page(stage["width"], stage["height"], duration, cues, subtitle_style)
        cid = "subtitle-page"
        subtitle_track_film = one_clip_track("track-subtitles", "字幕", {"id": cid, "tag": "iframe",
            "attrs": {"id": cid, "src": f"scenes/subtitles.html#t=0,{_fmt(duration)}", "at": "0",
                      "data-source-track-id": str(subtitle_track.get("id") or ""),
                      "style": f"left:0px;top:0px;width:{stage['width']}px;height:{stage['height']}px"}})
        subtitle_track_film["attrs"]["data-render-z-index"] = "200002"
        subtitle_track_film["attrs"]["style"] = "z-index:200002"
        tracks.append(subtitle_track_film)

    audio_items = list(source_audio_entries)
    audio_items.sort(key=lambda item: (
        int(audio_lanes_by_id.get(str(item["audio"].get("track_id") or ""), {}).get("order", 999)),
        _number(item["audio"].get("start", 0), "audio start", 0),
        str(item["audio"].get("id") or ""),
    ))
    for idx, audio_entry in enumerate(audio_items):
        audio = audio_entry["audio"]
        _audio_type = str(audio.get("type") or "").lower()
        # 配音是导演链合成产物（项目 audio/narration.mp3），本来就不入素材库、
        # 没有 asset_id。此前被空 asset_id 跳过逻辑挡掉，导致「AI 导演生成后
        # 进 studio 没配音」——配音应随项目一起迁移，不在 studio 重新生成。
        _narration_uri = None
        if _audio_type == "narration" and not str(audio.get("asset_id") or "").strip():
            for _cand_name in ("narration.mp3", "narration.wav"):
                _cand = root / "audio" / _cand_name
                if _cand.is_file():
                    _narration_uri = _safe_storage_uri(pid, _cand)
                    break
            if _narration_uri is None:
                warnings.append("配音轨的 narration.mp3 不存在，配音未迁移")
                continue
        elif not str(audio.get("asset_id") or "").strip():
            warnings.append(f"音频 {audio.get('id')} 缺少 asset_id，已跳过（素材引用缺失）")
            continue
        uri = _narration_uri or asset_uri(audio.get("asset_id"))
        start, d = _number(audio.get("start", 0), "audio start", 0), _number(audio.get("duration"), "audio duration", 0.001)
        src_in = _number(audio.get("source_in", 0), "audio source_in", 0)
        speed = _number(audio.get("speed", 1), "audio speed", 0.25, 4)
        src_out = _number(audio.get("source_out") if audio.get("source_out") is not None else src_in + d * speed, "audio source_out", src_in + 0.001)
        cid = _safe_id(f"audio-{audio.get('id') or idx + 1}", "clip")
        lane = audio_lanes_by_id.get(str(audio.get("track_id") or ""), {})
        volume_value = _number(audio.get("volume", 1), "audio volume", 0, 2)
        if (
            str(audio.get("type") or "").lower() == "bgm"
            and migrated_style.get("bgm_volume") is not None
            and not audio_entry.get("volume_explicit", False)
        ):
            volume_value = _number(migrated_style["bgm_volume"], "style bgm_volume", 0, 2)
        attrs = {"id": cid, "src": f"{uri}#t={_fmt(src_in)},{_fmt(src_out)}", "at": _fmt(start),
                 "volume": _fmt(volume_value), "data-role": str(audio.get("type") or "audio"), "data-source-id": str(audio_entry.get("source_id") or ""), "data-source-track-id": str(audio.get("track_id") or "")}
        # Project-generated narration is a local file dependency, not a Catalog
        # asset. Omit the identity attribute entirely unless the source supplied
        # a real asset_id; an empty or synthetic attribute would invent an
        # unregistered business identity.
        _source_asset_id = audio.get("asset_id")
        if isinstance(_source_asset_id, str) and _source_asset_id.strip():
            attrs["data-asset-id"] = _source_asset_id
        asset_metadata = _source_asset_metadata(str(audio.get("asset_id") or ""))
        if asset_metadata:
            attrs["data-source-asset-metadata"] = asset_metadata
        if audio_entry.get("beat_ids"):
            attrs["data-source-beat-ids"] = json.dumps(audio_entry["beat_ids"], ensure_ascii=False, separators=(",", ":"))
            attrs["data-source-beat-roles"] = json.dumps(audio_entry["beat_roles"], ensure_ascii=False, separators=(",", ":"))
            attrs["data-source-semantic-anchors"] = json.dumps(audio_entry["semantic_anchors"], ensure_ascii=False, separators=(",", ":"))
        if selected_variant:
            attrs["data-source-variant-id"] = str(selected_variant.get("id") or "")
            attrs["data-source-variant-version"] = str(selected_variant.get("version", 1))
        if abs(speed - 1) > 1e-6:
            attrs["speed"] = _fmt(speed)
        if audio.get("muted") or lane.get("muted"):
            attrs["muted"] = ""
        fade_in = _number(audio.get("fadeIn", 0), "audio fadeIn", 0, 60)
        fade_out = _number(audio.get("fadeOut", 0), "audio fadeOut", 0, 60)
        if fade_in + fade_out <= d + 0.001:
            if fade_in > 0 or fade_out > 0:
                attrs["fade"] = f"{_fmt(fade_in)},{_fmt(fade_out)}"
        elif fade_in > 0 or fade_out > 0:
            warnings.append(f"音频片段 {cid} 的 fadeIn/fadeOut 之和超过片段时长，淡入淡出未迁移")
        if audio.get("ducking"):
            warnings.append(f"音频片段 {cid} 的 ducking 自动压低未迁移")
        if audio.get("keyframes"):
            mapped_volume, volume_warnings = _film_volume_envelope(audio.get("keyframes") or [], d)
            if mapped_volume:
                attrs["volume_envelope"] = json.dumps(
                    mapped_volume, ensure_ascii=False, separators=(",", ":")
                )
            if volume_warnings:
                warnings.append(f"音频片段 {cid} 的 keyframes 未完全映射：" + ", ".join(volume_warnings))
        if audio.get("linked_visual_overlay_id") or audio.get("follows_scene_video") is False:
            warnings.append(f"音频片段 {cid} 的原声关联/跟随视频关系未迁移")
        tid = _safe_id("track-" + cid, "track")
        label = str(lane.get("name") or audio.get("type") or "音频")
        audio_timeline_track = one_clip_track(tid, label, {"id": cid, "tag": "audio", "attrs": attrs})
        # Preserve the source lane order on the physical Film track. The final
        # migration ordering pass runs after clip generation and must not
        # replace AudioTrack.order with a lexical clip/track ID order.
        audio_timeline_track["attrs"]["data-source-track-order"] = str(
            int(lane.get("order", 999))
        )
        if lane.get("locked"):
            audio_timeline_track["attrs"]["locked"] = ""
        if lane.get("hidden"):
            audio_timeline_track["attrs"]["data-source-track-hidden"] = "true"
        tracks.append(audio_timeline_track)

    watermarks = raw_ir.get("watermarks") or []
    for idx, watermark in enumerate(watermarks):
        watermark_id = str(watermark.get("id") or f"wm-{idx + 1}")
        watermark_clip_id = _safe_id(f"watermark-{watermark_id}-{idx + 1}", "clip")
        anchor = str(watermark.get("anchor") or "bottom_right")
        if anchor not in _FILM_ANCHORS:
            warnings.append(f"水印 {watermark_id} 的 anchor {anchor} 不支持，水印未迁移")
            continue
        start = _number(watermark.get("start", 0), f"水印 {watermark_id} start", 0)
        if start >= duration:
            warnings.append(f"水印 {watermark_id} 的 start 超出影片时长，水印未迁移")
            continue
        raw_duration = watermark.get("duration")
        requested_duration = duration - start if raw_duration is None else _number(
            raw_duration, f"水印 {watermark_id} duration", 0.001
        )
        watermark_duration = min(requested_duration, duration - start)
        if requested_duration > watermark_duration + 0.001:
            warnings.append(f"水印 {watermark_id} 的显示区间超出影片时长，已截短到片尾")
        scale = _number(watermark.get("scale", 1), f"水印 {watermark_id} scale", 0.000001)
        if scale > 10:
            warnings.append(f"水印 {watermark_id} 的 scale 超出可稳定显示范围，已限制为 10")
            watermark["scale"] = 10
        kind = str(watermark.get("kind") or "text")
        media_src = None
        if kind in {"image", "logo", "svg"}:
            if not watermark.get("asset_id"):
                warnings.append(f"图片水印 {watermark_id} 缺少 asset_id，水印未迁移")
                continue
            source_uri = asset_uri(watermark.get("asset_id"))
            media_src = (
                "/api/editor/film/media?project_id=" + quote(pid, safe="")
                + "&src=" + quote(unquote(source_uri), safe="")
            )
        elif kind != "text":
            warnings.append(f"水印 {watermark_id} 的类型 {kind} 暂不支持，水印未迁移")
            continue
        page_name = f"scenes/{watermark_clip_id}.html"
        pages[page_name] = _watermark_page(stage["width"], stage["height"], watermark_duration, watermark, media_src)
        watermark_attrs = {
            "id": watermark_clip_id,
            "src": f"{page_name}#t=0,{_fmt(watermark_duration)}",
            "at": _fmt(start),
            "style": f"left:0px;top:0px;width:{stage['width']}px;height:{stage['height']}px;pointer-events:none",
            "data-source-watermark-id": watermark_id,
            "data-source-watermark-contract": json.dumps(
                watermark, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            ),
        }
        if watermark.get("asset_id"):
            asset_metadata = _source_asset_metadata(str(watermark.get("asset_id")))
            if asset_metadata:
                watermark_attrs["data-source-asset-metadata"] = asset_metadata
        watermark_track = {
            "id": _safe_id("track-" + watermark_clip_id, "track"),
            "attrs": {"id": _safe_id("track-" + watermark_clip_id, "track"),
                      "data-label": "水印 " + watermark_id,
                      "style": "z-index:100000;pointer-events:none"},
            "clips": [{"id": watermark_clip_id, "tag": "iframe", "attrs": watermark_attrs}],
        }
        tracks.append(watermark_track)
        if kind == "text":
            warnings.append(
                f"文本水印 {watermark_id} 的 scale 采用 24px 基准字号迁移；旧字段未提供绝对字号，需复核视觉尺寸"
            )
    declared_duration = duration
    mapped_end = max(
        [float(clip["attrs"].get("at", 0)) + (clip_duration(clip) or 0.0)
         for track in tracks + ([{"clips": clips}] if clips else []) for clip in track.get("clips", [])]
        or [0.0]
    )
    if declared_duration - mapped_end > 0.05:
        warnings.append(
            f"旧项目总时长为 {declared_duration:.3f}s，但可迁移片段仅到 {mapped_end:.3f}s；"
            "尾部空白/gap 未变成显式片段，film.html 导出时长会缩短"
        )
    for scene in source_scenes:
        transition_spec = scene.get("transition_out") or {}
        if not isinstance(transition_spec, dict):
            warnings.append(
                f"场景 {scene.get('id')} 的 transition_out 格式无效；未生成 Film 转场，"
                "原值保留于迁移源副本"
            )
            continue
        transition = str(transition_spec.get("type") or "cut")
        try:
            transition_duration = _number(
                transition_spec.get("duration", 0),
                f"scene {scene.get('id')} transition duration", 0
            )
        except FilmError:
            warnings.append(
                f"场景 {scene.get('id')} 的 transition_out.duration 无效；未生成 Film 转场，"
                "原值保留于迁移源副本"
            )
            continue
        if transition in {"cut", "none", ""} or transition_duration <= 0.001:
            continue
        # 编译 crossfade/fade 为 Film 转场：下一场景首个视觉片段提前 transition_duration
        # 秒开始并淡入该时长（视觉重叠要求前段 fade_out=0，后段 fade_in=重叠时长，
        # 与 _clip_overlap_is_valid 的视觉规则一致）。音频轨不位移——只编译画面转场。
        compiled = _compile_scene_transition(
            scene, source_scenes, clips, tracks, transition, transition_duration
        )
        if compiled:
            warnings.append(
                f"场景 {scene.get('id')} 的 transition_out ({transition}, "
                f"{transition_duration:.3f}s) 已编译为 Film 转场："
                "下一场景画面提前重叠并交叉淡化"
            )
        else:
            warnings.append(
                f"场景 {scene.get('id')} 的 transition_out ({transition}, "
                f"{transition_duration:.3f}s) 无法编译为 Film 转场"
                "（下一场景无可迁移画面片段）；原值保留于迁移源副本"
            )
    if clips:
        tracks.append({"id": "track-main",
                       "attrs": {"id": "track-main", "data-label": "主画面",
                                 "data-render-z-index": "0", "style": "z-index:0"},
                       "clips": clips})
    # Keep project-level source contracts in the authoritative film.html. The
    # attrs below preserve metadata; they do not pretend to compile it into style.
    metadata_track = next((track for track in tracks if track.get("id") == "track-main"), None)
    if metadata_track is None and tracks:
        metadata_track = tracks[0]
    if metadata_track is not None:
        metadata_attrs = metadata_track.setdefault("attrs", {})
        if raw_ir.get("style_id"):
            metadata_attrs["data-source-style-id"] = str(raw_ir["style_id"])
        if raw_ir.get("style_contract"):
            metadata_attrs["data-source-style-contract"] = json.dumps(
                raw_ir["style_contract"], ensure_ascii=False, separators=(",", ":"), sort_keys=True
            )
        if raw_ir.get("origin_template_id"):
            metadata_attrs["data-source-origin-template-id"] = str(raw_ir["origin_template_id"])
        if raw_ir.get("origin_template_version"):
            metadata_attrs["data-source-origin-template-version"] = str(raw_ir["origin_template_version"])
        if raw_ir.get("continuity_links"):
            metadata_attrs["data-source-continuity-links"] = json.dumps(
                raw_ir["continuity_links"], ensure_ascii=False, separators=(",", ":"), sort_keys=True
            )
        if references.get("references"):
            metadata_attrs["data-source-reference-graph"] = json.dumps(
                references, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            )
        if selected_variant and selected_variant.get("style"):
            metadata_attrs["data-source-variant-style"] = json.dumps(
                selected_variant["style"], ensure_ascii=False, separators=(",", ":"), sort_keys=True
            )
        if selected_variant and selected_variant.get("metadata"):
            metadata_attrs["data-source-variant-metadata"] = json.dumps(
                selected_variant["metadata"], ensure_ascii=False, separators=(",", ":"), sort_keys=True
            )
    # Keep a stable semantic ordering in the serialized document: overlay sections
    # remain before the base picture (for callers that enumerate tracks), the main
    # picture comes next, extra/locked visual layers follow it, and audio/utility
    # tracks stay after the visual stack. Compositing remains governed by z-index.
    def _migration_track_order(track: dict) -> tuple[int, int, str]:
        track_id = str(track.get("id") or "")
        if track_id.startswith("track-overlay-"):
            group = 0
        elif track_id == "track-main":
            group = 1
        elif track_id.startswith("track-layer-"):
            group = 2
        elif track_id.startswith("track-audio-"):
            group = 4
        else:
            group = 3
        attrs = track.get("attrs") if isinstance(track.get("attrs"), dict) else {}
        source_order = (
            int(attrs.get("data-source-track-order", 999))
            if group == 4 else 0
        )
        return group, source_order, track_id

    tracks.sort(key=_migration_track_order)
    if not tracks:
        raise FilmError("NO_SUPPORTED_CLIPS", "当前 Composition 没有可迁移的视频、图片、字幕或音频片段", 422)
    warnings = list(dict.fromkeys(warnings))
    # Keep the complete validated source IR next to the migration record. This
    # preserves non-rendered variants/lineage/references for later recovery and audit.
    # It is an archive, not a claim that unsupported semantics were rendered.
    source_snapshot_path = "migration/source-composition.json"
    pages[source_snapshot_path] = json.dumps(
        source_archive_ir, ensure_ascii=False, indent=2, sort_keys=True
    ) + "\n"
    source_snapshot_sha256 = hashlib.sha256(
        pages[source_snapshot_path].encode("utf-8")
    ).hexdigest()
    head = f'<head><meta charset="utf-8"><meta name="viewport" content="width={stage["width"]},height={stage["height"]}"><style>html,body{{margin:0;width:100%;height:100%;overflow:hidden;background:#000}}section{{position:absolute;inset:0}}</style></head>'
    document = {"stage": stage, "fps": source_fps, "head_html": head, "tracks": tracks}
    _validate_doc(document)
    return {"document": document, "pages": pages, "warnings": warnings, "duration": duration,
            "track_count": len(tracks), "clip_count": sum(len(t["clips"]) for t in tracks),
            "selected_variant_id": str(selected_variant.get("id")) if selected_variant else None,
            "source_archive": {
                "path": source_snapshot_path,
                "sha256": source_snapshot_sha256,
                "status": "pending_initialization",
            }}


def _read_composition_source_snapshot(project_id: str) -> tuple[bytes, str]:
    """Read plans/composition.json with the census tool's safe-read contract.

    A migration commit must not trust a path that became a link or NTFS
    reparse point after preview, or bytes that changed while being read.
    """
    from tools.audit_film_project_migrations import _read_snapshot

    snapshot = _read_snapshot(_project_root(project_id), "plans/composition.json")
    state = snapshot.get("state")
    if state == "REGULAR" and isinstance(snapshot.get("data"), bytes):
        return snapshot["data"], str(snapshot.get("sha256") or "")
    if state == "ABSENT":
        raise FilmError("SOURCE_COMPOSITION_MISSING", "迁移源 Composition 不存在", 409)
    if state == "UNSAFE_PATH":
        raise FilmError(
            "SOURCE_COMPOSITION_UNSAFE",
            "迁移源 Composition 是链接、reparse point 或非普通文件", 409)
    raise FilmError(
        "SOURCE_COMPOSITION_UNVERIFIED",
        f"迁移源 Composition 无法稳定读取：{snapshot.get('code') or state}", 409)


def initialize_project_film(project_id: str, document: dict, pages: dict[str, str], source_version: int, warnings: list[str], selected_variant_id: str | None = None,
                            *, expected_source_sha256: str | None = None,
                            raw_source_bytes: bytes | None = None,
                            batch_id: str | None = None) -> dict:
    pid = validate_project_id(project_id)
    with project_lock(pid):
        return _initialize_project_film_locked(
            pid, document, pages, source_version, warnings,
            selected_variant_id=selected_variant_id,
            expected_source_sha256=expected_source_sha256,
            raw_source_bytes=raw_source_bytes,
            batch_id=batch_id)


def _initialize_project_film_locked(
        pid: str, document: dict, pages: dict[str, str], source_version: int,
        warnings: list[str], *, selected_variant_id: str | None = None,
        expected_source_sha256: str | None = None,
        raw_source_bytes: bytes | None = None,
        batch_id: str | None = None) -> dict:
    """Initialize one project film. The caller must already hold project_lock."""
    text = serialize_film(document)
    parse_film(text)
    _recover_film_transaction(pid)
    path = _film_path(pid)
    try:
        path.lstat()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise FilmError("PROJECT_AUTHORITY_UNKNOWN", f"无法确认 film.html 状态：{exc}", 503) from exc
    else:
        raise FilmError("FILM_ALREADY_INITIALIZED", "film.html 路径已存在，不会覆盖已有影片文档", 409)
    # This initialization transaction already owns project_lock. Calling
    # the public composition_version() would re-enter the non-reentrant lock;
    # read the version through the lock-aware internal helper instead.
    from video_director.editor import _read_legacy_composition_version
    if _read_legacy_composition_version(pid) != int(source_version):
        raise FilmError("COMPOSITION_CHANGED", "初始化期间旧 Composition 已变化，请重新载入迁移预览", 409)
    if expected_source_sha256 is not None:
        _source_bytes, source_sha256 = _read_composition_source_snapshot(pid)
        if source_sha256 != expected_source_sha256:
            raise FilmError(
                "SOURCE_COMPOSITION_CHANGED",
                "迁移预览后原始 Composition 字节已变化；拒绝提交旧预览", 409)
    if raw_source_bytes is not None and not isinstance(raw_source_bytes, (bytes, bytearray)):
        raise FilmError("INVALID_SOURCE_ARCHIVE", "原始 Composition 归档必须是字节", 422)
    root = _project_root(pid)
    for relative, page in pages.items():
        if raw_source_bytes is not None and relative == "migration/source-composition.json":
            continue
        dest = (root / relative).resolve()
        try:
            dest.relative_to(root)
        except ValueError:
            raise FilmError("INVALID_PAGE_PATH", f"生成页面路径非法：{relative}", 422) from None
        _write_atomic(dest, page)
    source_snapshot = pages.get("migration/source-composition.json")
    migration = {"format": "video-director-film-migration/1", "source_composition_version": int(source_version),
                 "selected_variant_id": selected_variant_id,
                 "warnings": list(warnings), "document_revision": revision_of(text)}
    if batch_id is not None:
        migration["batch"] = str(batch_id)
    if raw_source_bytes is not None:
        archive_bytes = bytes(raw_source_bytes)
        archive_path = root / "migration" / "source-composition.json"
        _write_atomic_bytes(archive_path, archive_bytes)
        source_snapshot_sha256 = hashlib.sha256(archive_bytes).hexdigest()
        migration["source_snapshot_path"] = "migration/source-composition.json"
        migration["source_snapshot_sha256"] = source_snapshot_sha256
        migration["source_archive"] = {
            "path": "migration/source-composition.json",
            "sha256": source_snapshot_sha256,
            "status": "written",
            "raw_bytes": True,
        }
    elif isinstance(source_snapshot, str):
        source_snapshot_sha256 = hashlib.sha256(source_snapshot.encode("utf-8")).hexdigest()
        migration["source_snapshot_path"] = "migration/source-composition.json"
        migration["source_snapshot_sha256"] = source_snapshot_sha256
        migration["source_archive"] = {
            "path": "migration/source-composition.json",
            "sha256": source_snapshot_sha256,
            "status": "written",
        }
    _write_atomic(root / MIGRATION_NAME, json.dumps(migration, ensure_ascii=False, indent=2))
    _write_atomic(path, text)
    _history_write(pid, {"past": [], "future": []})
    return {"ok": True, "project_id": pid, "rev": revision_of(text), "document": parse_film(text), "warnings": warnings, "migration": migration}


def film_payload(project_id: str, state: dict) -> dict:
    if not state.get("exists"):
        return {"ok": True, "exists": False, "project_id": project_id, "rev": state.get("rev")}
    doc = copy.deepcopy(state["doc"])
    lut_files: dict[str, dict] = {}
    try:
        from video_director import project_manifest as manifest_mod
        for manifest_entry in manifest_mod.read_project_manifest(project_id):
            if (isinstance(manifest_entry, dict)
                    and isinstance(manifest_entry.get("id"), str)
                    and isinstance(manifest_entry.get("file"), str)):
                lut_files[manifest_entry["id"]] = manifest_entry
    except Exception:  # noqa: BLE001 - a missing manifest must fail the LUT, not the film
        lut_files = {}
    tracks = []
    for track in doc["tracks"]:
        clips = []
        for clip in track["clips"]:
            attrs, src = clip["attrs"], str(clip["attrs"].get("src") or "")
            path = src.split("#", 1)[0]
            media_url = "/api/editor/film/media?project_id=" + quote(project_id, safe="") + "&src=" + quote(path, safe="")
            if "#" in src:
                media_url += "#" + src.split("#", 1)[1]
            source_less = clip.get("tag") in {"gap", "unmatched"}
            src_in, src_out = (None, None) if source_less else _source_range(src)
            grade_lut_url = None
            grade_lut_sha256 = None
            grade_lut_data = None
            grade_text = attrs.get("data-film-grade")
            if grade_text:
                try:
                    grade_data = json.loads(str(grade_text))
                except (TypeError, json.JSONDecodeError):
                    grade_data = {}
                lut = grade_data.get("lut") if isinstance(grade_data, dict) else None
                if isinstance(lut, dict):
                    lut_entry = lut_files.get(str(lut.get("asset_id") or ""))
                    lut_file = str(lut_entry.get("file") or "") if lut_entry else ""
                    if lut_file:
                        grade_lut_url = (
                            "/api/editor/film/media?project_id=" + quote(project_id, safe="")
                            + "&src=" + quote(lut_file, safe="")
                        )
                        grade_lut_sha256 = str(lut_entry.get("sha256") or "") or None
                        if grade_lut_sha256:
                            try:
                                lut_path = _project_root(project_id) / lut_file
                                if (lut_path.is_file() and not lut_path.is_symlink()
                                        and lut_path.stat().st_size <= 4 * 1024 * 1024):
                                    lut_bytes = lut_path.read_bytes()
                                    if hashlib.sha256(lut_bytes).hexdigest() == grade_lut_sha256:
                                        grade_lut_data = lut_bytes.decode("utf-8")
                            except (OSError, UnicodeDecodeError, ValueError):
                                grade_lut_data = None
                    else:
                        grade_lut_url = ""
            clips.append({"id": clip["id"], "tag": clip["tag"], "attrs": attrs, "at": float(attrs.get("at", 0) or 0),
                          "duration": clip_duration(clip), "end": clip_end(clip), "src_in": src_in,
                          "src_out": src_out, "media_url": None if source_less else media_url,
                          "grade_lut_url": grade_lut_url,
                          "grade_lut_sha256": grade_lut_sha256,
                          "grade_lut_data": grade_lut_data})
        tracks.append({"id": track["id"], "attrs": track["attrs"], "clips": clips})
    metadata_path = _project_root(project_id) / MIGRATION_NAME
    migration = None
    if metadata_path.is_file():
        try:
            migration = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            migration = {"warnings": ["film-migration.json 无法读取"]}
    head_html = doc.get("head_html", "")
    style_blocks = re.findall(r"<style\b[^>]*>(.*?)</style\s*>", head_html, re.I | re.S)
    render_css = "\n".join(style_blocks)
    if re.search(r"@import\b|@keyframes\b|\banimation(?:-name)?\s*:|\btransition\s*:|url\s*\(|https?://|file:|javascript:|expression\s*\(|-moz-binding", render_css, re.I):
        raise FilmError("UNSAFE_FILM_STYLE", "film.html head CSS 含外部资源、动画或可执行 CSS；请先移除后再载入。", 422)
    markers = list(doc.get("markers") or [])
    timeline_end = max(
        [c.get("end") or 0 for track in tracks for c in track["clips"]] or [0]
    )
    return {"ok": True, "exists": True, "project_id": project_id, "rev": state["rev"], "stage": doc["stage"],
            "fps": doc.get("fps", config.DEFAULT_FPS),
            "head_html": head_html, "render_css": render_css, "tracks": tracks, "markers": markers,
            "warnings": list(doc.get("warnings") or []), "duration": timeline_end, "migration": migration}


def plan_film_command(llm, state: dict, message: str, selected_clip_id: str = "",
                      summary_out: dict | None = None, selected_element: dict | None = None,
                      on_token=None, on_stream_open=None, cancel_event=None,
                      review_evidence: dict | None = None) -> list[dict]:
    if not isinstance(message, str) or not message.strip() or len(message) > 4000:
        raise FilmError("INVALID_MESSAGE", "指令不能为空且不能超过 4000 个字符")
    if not state.get("exists") or not state.get("doc"):
        raise FilmError("FILM_NOT_INITIALIZED", "影片文档尚未初始化", 409)
    doc = state["doc"]
    review_metadata = None
    if review_evidence is not None:
        def _invalid_review_evidence(detail: str):
            raise FilmError("REVIEW_EVIDENCE_INVALID", f"审看证据无效：{detail}", 422)

        if not isinstance(review_evidence, dict):
            _invalid_review_evidence("证据包必须是对象")
        evidence_project_id = review_evidence.get("project_id")
        if not isinstance(evidence_project_id, str) or not evidence_project_id.strip():
            _invalid_review_evidence("project_id 缺失或不合法")
        state_project_id = state.get("project_id")
        if state_project_id is not None and evidence_project_id != state_project_id:
            _invalid_review_evidence("project_id 与当前项目不一致")
        evidence_revision = review_evidence.get("film_revision")
        if (not isinstance(evidence_revision, str) or not evidence_revision
                or evidence_revision != state.get("rev")):
            _invalid_review_evidence("film_revision 与当前影片修订不一致")
        review_item_id = review_evidence.get("review_item_id")
        if not isinstance(review_item_id, str) or not review_item_id.strip():
            _invalid_review_evidence("review_item_id 缺失或不合法")
        review_item_id = review_item_id.strip()
        clip_id = review_evidence.get("clip_id")
        if not isinstance(clip_id, str) or not clip_id.strip():
            _invalid_review_evidence("clip_id 缺失或不合法")
        clip_id = clip_id.strip()
        target_clip = None
        for track in doc["tracks"]:
            for clip in track["clips"]:
                if clip["id"] == clip_id:
                    target_clip = clip
                    break
            if target_clip is not None:
                break
        if target_clip is None:
            _invalid_review_evidence("clip_id 不存在于当前影片")
        if target_clip.get("tag") not in {"video", "img", "iframe"}:
            _invalid_review_evidence("clip_id 必须是当前影片中的视觉片段")
        frame_time = review_evidence.get("frame_time")
        if isinstance(frame_time, bool) or not isinstance(frame_time, (int, float)):
            _invalid_review_evidence("frame_time 必须是有限数字")
        try:
            frame_time_value = float(frame_time)
        except (OverflowError, ValueError):
            _invalid_review_evidence("frame_time 必须是有限数字")
        if not math.isfinite(frame_time_value):
            _invalid_review_evidence("frame_time 必须是有限数字")
        try:
            clip_at = _number(target_clip["attrs"].get("at", 0), "at", 0)
            clip_stop = clip_end(target_clip)
        except (FilmError, KeyError, TypeError, ValueError):
            _invalid_review_evidence("片段的时间范围不合法")
        if clip_stop is None or not (clip_at <= frame_time_value < clip_stop):
            _invalid_review_evidence("frame_time 不在该片段时间范围内")
        geometry = review_evidence.get("geometry")
        if not isinstance(geometry, dict):
            _invalid_review_evidence("geometry 必须是对象")
        png_bytes = review_evidence.get("png_bytes")
        if not isinstance(png_bytes, bytes) or not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            _invalid_review_evidence("png_bytes 必须是有效 PNG 字节")
        screenshot = review_evidence.get("screenshot")
        screenshot_sha256 = None
        if screenshot is not None:
            if not isinstance(screenshot, dict):
                _invalid_review_evidence("screenshot 必须是对象")
            if "sha256" in screenshot:
                raw_sha = screenshot.get("sha256")
                if not isinstance(raw_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", raw_sha):
                    _invalid_review_evidence("screenshot.sha256 必须是 64 位十六进制字符串")
                screenshot_sha256 = raw_sha
        resource_snapshot = review_evidence.get("resource_snapshot")
        if not isinstance(resource_snapshot, dict):
            _invalid_review_evidence("resource_snapshot 必须是对象")
        try:
            geometry_json = json.dumps(geometry, ensure_ascii=False, separators=(",", ":"))
            resource_snapshot_json = json.dumps(resource_snapshot, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            _invalid_review_evidence("geometry 或 resource_snapshot 不是有效 JSON 数据")
        review_metadata = {
            "review_item_id": review_item_id, "clip_id": clip_id, "frame_time": frame_time,
            "film_revision": evidence_revision, "geometry_json": geometry_json,
            "screenshot_sha256": screenshot_sha256,
            "resource_snapshot_json": resource_snapshot_json, "png_bytes": png_bytes,
        }
    track_order = {track["id"]: index for index, track in enumerate(doc["tracks"])}
    timeline_clips = [(track, clip) for track in doc["tracks"] for clip in track["clips"]]
    visual_clips = sorted(
        [(track, clip) for track, clip in timeline_clips if clip["tag"] != "audio"],
        key=lambda item: (_number(item[1]["attrs"].get("at", 0), "at", 0),
                          track_order[item[0]["id"]], item[1]["id"]),
    )
    visual_index = {clip["id"]: index + 1 for index, (_track, clip) in enumerate(visual_clips)}
    clips = []
    for track in doc["tracks"]:
        label = str((track.get("attrs") or {}).get("data-label") or track["id"])
        ordered = sorted(track["clips"], key=lambda clip: _number(clip["attrs"].get("at", 0), "at", 0))
        for clip_index, clip in enumerate(ordered, 1):
            attrs = clip["attrs"]
            source_in, source_out = _source_range(str(attrs.get("src") or ""))
            clips.append({
                "id": clip["id"], "tag": clip["tag"], "track_id": track["id"],
                "track_label": label, "track_index": track_order[track["id"]] + 1,
                "clip_index": clip_index, "visual_index": visual_index.get(clip["id"]),
                "at": _number(attrs.get("at", 0), "at", 0), "end": clip_end(clip),
                "duration": clip_duration(clip), "src": attrs.get("src", ""),
                "source_in": source_in, "source_out": source_out,
                "speed": attrs.get("speed", "1"), "volume": attrs.get("volume", "1"),
                "muted": "muted" in attrs, "volume_envelope": attrs.get("volume_envelope", ""), "fade": attrs.get("fade", "0,0"), "style": attrs.get("style", ""),
                "title": attrs.get("title", ""),
                "film_keyframes": attrs.get("data-film-keyframes", ""),
            })
    prompt = (
        "你是视频时间线编辑规划器。只输出 JSON：{"
        '"summary":"简短自然语言说明","operations":[...]}。'
        "可用 set 操作: {op:'set',clip:准确片段ID,field:'at'|'speed'|'volume'|'volume_envelope'|'fade'|'muted'|'style'|'class'|'title'|'data-film-keyframes',value:...}; "
        "可用 move 操作: {op:'move',clip:准确ID,track_id:现有轨道ID,at:非负秒}; "
        "可用 slip 操作: {op:'slip',clip:准确视频/音频片段ID,delta_source:素材源时间偏移秒}。滑移只改变 #t 入出点，不改变时间线位置和长度；仅在用户明确要求保持时间线位置但更换素材源区间时使用。 " "可用 slide 操作: {op:'slide',clip:中间视频/音频片段ID,delta:时间线秒}。滑移式修剪会移动中间片段，同时修剪左右相邻片段以保持三段总时长与外侧边界不变；当前仅支持同源连续、同类型、等速且无 fade 的三段。只在用户明确要求 slide trim 时使用。 "
        "可用 split 操作: {op:'split',clip:准确ID,at:片段内部时间秒}; " "可用 join 操作: {op:'join',clip:左片段ID,other_clip:右片段ID}。只在用户明确要求愈合切口/合并同源切开片段时使用；需要同轨相邻、源区间连续、属性一致。" "可用 roll 操作: {op:'roll',clip:左片段ID,other_clip:右片段ID,delta:秒}。只在用户明确要求滚动修剪切口时使用；仅允许同源连续切口；正数延长左段并缩短右段，负数相反，总时长不变。"
        "可用 trim 操作: {op:'trim',clip:准确ID,edge:'start',at:新的时间线入点} 或 {op:'trim',clip:准确ID,edge:'end',end:新的时间线出点}; "
        "可用 remove 操作: {op:'remove',clip:明确要删除的片段ID}。删除可撤销，只在用户明确要求删除时使用。"
        "可用 track_add 操作: {op:'track_add',track_id:新的稳定轨道ID,label:轨道名称,kind:'video'|'audio',index:整数位置}。只在用户明确要求新增轨道或需要把已有片段移到新轨道时使用；必须先新增轨道，再用 move 移动当前已存在的片段。不得通过 AI 新建/插入素材，也不得修改 src。"
        "可用 track_remove 操作: {op:'track_remove',track_id:当前已存在的空轨道ID}。仅允许删除当前没有片段、且不是最后一条轨道的轨道；只在用户明确要求删除空轨道时使用。不能先删除其中片段再借此删除轨道。"
        "可用 ripple_delete 操作: {op:'ripple_delete',clip:准确片段ID,scope:'all'}。仅当用户明确要求波纹删除或删除并收拢时间线时使用；会影响全部轨道，并切分跨越删除区间的片段。"
        "可用 element_set 操作: {op:'element_set',clip:当前选中 HTML 镜头 ID,selector:当前选中元素的精确 selector,text?:字符串,style?:{color:'色值',backgroundColor:'色值',fontSize:'32px',left:'20px',top:'20px',width:'300px',height:'100px',rotate:'10deg',...}}。只允许修改系统提供的当前选中元素；不能猜测其他 selector；仅当用户明确要求修改该画面元素时使用。style 仅允许 color/backgroundColor/fontSize/fontWeight/textAlign/lineHeight/letterSpacing/left/top/width/height/position/opacity/transform/borderRadius/rotate，CSS 值会经过服务端安全校验。不要通过 set 直接修改 overrides。"
        "visual_index 是按时间排序的视觉片段序号且不包含音频；track_index 是影片文档轨道顺序；clip_index 是轨道内按时间排序的片段序号。"
        "“第 N 段/第 N 个镜头”优先按 visual_index 定位；轨道内描述按 track_index/clip_index 定位；“这个/选中片段”使用当前选择 ID。"
        "不要编造 ID；修剪只能缩短当前源区间并保留正时长。目标不明确时返回空 operations，并在 summary 提出简短澄清问题。"
        "volume_envelope 是剪辑相对时间的音量倍率关键帧 JSON 数组，形如 [{t:0,v:1},{t:2,v:0.2}]；t 为秒，v 在 0–1；只有用户明确要求自动化音量时才修改。film_keyframes 是当前片段 data-film-keyframes 的完整通用视觉通道；set data-film-keyframes 会覆盖整组通道，因此修改时必须保留所有未被用户要求变更的现有 property 通道及其关键帧，不得静默清空其他动画。data-film-keyframes 是仅用于 video/img/iframe 视觉片段的通用属性关键帧数组，形如 [{property:'opacity',keyframes:[{at:0,value:0,easing:'ease_in'},{at:1,value:1,easing:'ease_out'}]}]；audio 片段不能写此字段，音频自动化必须使用 volume_envelope；at 是剪辑相对秒数，属性仅限 x/y（0–1）、scale/scale_x/scale_y/camera_scale（0.1–5）、rotation（-3600–3600）、opacity（0–1）、blur（0–100）、camera_x/camera_y（0–1）、offset_x/offset_y（-10000–10000）；easing 支持 linear/ease_in/ease_out/ease_in_out、三次贝塞尔 {type:'bezier',x1,y1,x2,y2}（控制值 0–1 且 x1<=x2），以及裁剪保真分段 {type:'window',preset,start,end} 或 {type:'window',curve:{type:'bezier',x1,y1,x2,y2},start,end}。切入/切出 eased segment 时，后端可能生成 window 曲线对象；未要求改变曲线时必须原样保留。仅在用户明确要求视觉属性关键帧时修改，不要把关键帧时间当成全局时间。fade 是以秒表示的淡入/淡出对，形如 '0.3,0.5'；只在用户明确要求淡化时修改，合计不能超过片段时长。不允许素材插入、付费动作及源码修改；新增素材必须由 Studio 素材池选择。"
        f"\n当前选择片段 ID：{selected_clip_id or '无'}"
        f"\n当前选中画布元素（只可操作这一项）：{json.dumps(selected_element, ensure_ascii=False, separators=(',', ':')) if selected_element else '无；不得使用 element_set'}"
        f"\n当前片段：{json.dumps(clips, ensure_ascii=False, separators=(',', ':'))}"
        f"\n用户指令：{message}"
    )
    if review_metadata is not None:
        prompt += (
            "\n审看证据（服务端已校验，只读）："
            f"\nreview_item_id：{review_metadata['review_item_id']}"
            f"\nclip_id：{review_metadata['clip_id']}"
            f"\nframe_time：{review_metadata['frame_time']}"
            f"\nfilm_revision：{review_metadata['film_revision']}"
            f"\ngeometry：{review_metadata['geometry_json']}"
            f"\nscreenshot_sha256：{review_metadata['screenshot_sha256'] or '未提供'}"
            f"\nresource_snapshot：{review_metadata['resource_snapshot_json']}"
            "\n审看截图已作为多模态图片输入（images=[PNG bytes]）直接提供；截图路径或 SHA 摘要只是元数据，"
            "不能替代图片本身，请基于实际图片内容规划操作。"
        )
    if review_metadata is not None:
        vision_method = getattr(llm, "generate_with_images", None)
        if not callable(vision_method):
            raise FilmError("VISION_INPUT_UNSUPPORTED",
                            "当前模型/Provider 不支持图片输入；未执行纯文本降级。", 422)
        image_kwargs = {}
        if callable(on_token) or on_stream_open is not None or cancel_event is not None:
            image_kwargs = {
                "on_delta": on_token, "on_stream_open": on_stream_open,
                "cancel_event": cancel_event,
            }
        try:
            output = str(vision_method(
                prompt, images=[review_metadata["png_bytes"]], **image_kwargs,
            ) or "").strip()
        except Exception as exc:
            if (getattr(exc, "code", None) == "VISION_INPUT_UNSUPPORTED"
                    or type(exc).__name__ == "VisionInputUnsupportedError"):
                raise FilmError(
                    "VISION_INPUT_UNSUPPORTED",
                    f"当前模型或供应商不支持视觉输入：{exc}", 422,
                ) from exc
            raise FilmError("LLM_PLAN_FAILED", f"AI 规划失败：{exc}", 502) from exc
    else:
        try:
            stream_method = getattr(llm, "generate_stream", None) if callable(on_token) else None
            if callable(stream_method):
                if getattr(llm, "supports_stream_cancellation", False):
                    output = str(stream_method(
                        prompt, on_delta=on_token, on_stream_open=on_stream_open,
                        cancel_event=cancel_event,
                    ) or "").strip()
                else:
                    output = str(stream_method(prompt, on_delta=on_token) or "").strip()
            else:
                output = str(llm.generate(prompt) or "").strip()
                if callable(on_token) and output:
                    on_token(output)
        except Exception as exc:
            raise FilmError("LLM_PLAN_FAILED", f"AI 规划失败：{exc}", 502) from exc
    fence = chr(96) * 3
    if output.startswith(fence):
        output = re.sub(r"^" + re.escape(fence) + r"(?:json)?\s*", "", output, flags=re.I)
        output = re.sub(r"\s*" + re.escape(fence) + r"$", "", output)
    try:
        result = json.loads(output)
    except json.JSONDecodeError as exc:
        raise FilmError("LLM_INVALID_PLAN", f"AI 没有返回有效 JSON（{exc.msg}）", 502) from exc
    if not isinstance(result, dict) or not isinstance(result.get("operations", []), list):
        raise FilmError("LLM_INVALID_PLAN", "AI 返回的计划缺少 operations 数组", 502)
    assistant_summary = str(result.get("summary") or "").strip()
    if summary_out is not None:
        summary_out["summary"] = assistant_summary[:500]
    operations = result.get("operations") or []
    if len(operations) > 40:
        raise FilmError("LLM_INVALID_PLAN", "AI 计划超过 40 项操作上限", 422)
    valid_ids = {c["id"] for t in doc["tracks"] for c in t["clips"]}
    original_tracks = {str(track["id"]): track for track in doc["tracks"]}
    valid_tracks = set(original_tracks)
    added_track_ids = set()
    allowed_operations = {
        "set", "move", "split", "trim", "remove", "ripple_delete", "slip",
        "join", "roll", "slide", "element_set", "track_add", "track_remove",
    }
    for op in operations:
        if not isinstance(op, dict) or op.get("op") not in allowed_operations:
            raise FilmError("LLM_INVALID_PLAN", "AI 计划包含不允许的操作", 422)
        operation_kind = op["op"]
        if operation_kind == "track_add":
            track_id = str(op.get("track_id") or "").strip()
            label = op.get("label", "新轨道")
            raw_index = op.get("index", 0)
            kind = op.get("kind")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", track_id):
                raise FilmError("LLM_INVALID_PLAN", "AI 新增轨道必须使用安全稳定的 ID", 422)
            if track_id in valid_tracks:
                raise FilmError("LLM_INVALID_PLAN", f"AI 新增轨道 ID 已存在：{track_id}", 422)
            if not isinstance(label, str) or len(label.strip()) > 120:
                raise FilmError("LLM_INVALID_PLAN", "AI 轨道名称必须是最多 120 字符的文本", 422)
            if isinstance(raw_index, bool) or not isinstance(raw_index, int) or not 0 <= raw_index <= len(valid_tracks):
                raise FilmError("LLM_INVALID_PLAN", "AI 新增轨道 index 必须是当前轨道范围内的整数", 422)
            if kind is not None and kind not in {"video", "audio"}:
                raise FilmError("LLM_INVALID_PLAN", "AI 轨道 kind 只允许 video 或 audio", 422)
            valid_tracks.add(track_id)
            added_track_ids.add(track_id)
            continue
        if operation_kind == "track_remove":
            track_id = str(op.get("track_id") or "").strip()
            if track_id not in valid_tracks or track_id in added_track_ids:
                raise FilmError("LLM_INVALID_PLAN", f"AI 删除轨道必须指定原有轨道：{track_id or '缺少 ID'}", 422)
            track = original_tracks.get(track_id)
            if track is None or (track.get("clips") or []):
                raise FilmError("LLM_INVALID_PLAN", "AI 只允许删除预先为空的轨道；不允许通过先删除片段来绕过此限制", 422)
            if len(valid_tracks) <= 1:
                raise FilmError("LLM_INVALID_PLAN", "AI 不能删除最后一条轨道", 422)
            valid_tracks.remove(track_id)
            continue
        if op["op"] == "element_set":
            target = next((clip for track in doc["tracks"] for clip in track["clips"]
                           if clip["id"] == op.get("clip")), None)
            if (not selected_element or not isinstance(selected_element, dict)
                    or op.get("clip") != selected_element.get("clip_id")
                    or op.get("clip") != selected_clip_id
                    or op.get("selector") != selected_element.get("selector")
                    or target is None or target.get("tag") != "iframe"):
                raise FilmError("LLM_INVALID_ELEMENT_TARGET",
                                "AI 只能修改当前选中的 HTML 镜头内、且 selector 精确匹配的元素", 422)
            # Reuse the same server-side style/text validator used by edit execution.
            if "text" in op and selected_element.get("textEditable") is False:
                raise FilmError("ELEMENT_TEXT_NOT_EDITABLE",
                                "当前选中元素包含子元素；为避免破坏内部结构，不允许整体替换其文本", 422)
            _normalize_element_override(op.get("selector"), op.get("text"),
                                        "text" in op, op.get("style"))
        if op["op"] == "join" and (op.get("clip") not in valid_ids or op.get("other_clip") not in valid_ids):
            raise FilmError("LLM_INVALID_PLAN", "AI 愈合切口操作必须指定两个已存在的片段 ID", 422)
        if op["op"] == "roll":
            if (op.get("clip") not in valid_ids or op.get("other_clip") not in valid_ids
                    or isinstance(op.get("delta"), bool) or not isinstance(op.get("delta"), (int, float))):
                raise FilmError("LLM_INVALID_PLAN", "AI 滚动修剪操作必须指定左右片段 ID 和数字 delta", 422)
        if op["op"] == "slide":
            if (op.get("clip") not in valid_ids
                    or isinstance(op.get("delta"), bool) or not isinstance(op.get("delta"), (int, float))):
                raise FilmError("LLM_INVALID_PLAN", "AI 滑移式修剪操作必须指定中间片段 ID 和数字 delta", 422)
            target_clip = next(clip for track in doc["tracks"] for clip in track["clips"] if clip["id"] == op["clip"])
            if target_clip["tag"] not in {"video", "audio"}:
                raise FilmError("LLM_INVALID_PLAN", "AI 滑移式修剪只支持视频/音频片段", 422)
        if op["op"] == "slip":
            if op.get("clip") not in valid_ids or not isinstance(op.get("delta_source"), (int, float)):
                raise FilmError("LLM_INVALID_PLAN", "AI 滑移操作必须包含有效片段 ID 和数字 delta_source", 422)
            target_clip = next(clip for track in doc["tracks"] for clip in track["clips"] if clip["id"] == op["clip"])
            if target_clip["tag"] not in {"video", "audio"}:
                raise FilmError("LLM_INVALID_PLAN", "AI 只能对视频/音频片段执行源区间滑移", 422)
        if op["op"] == "trim" and (op.get("edge") not in {"start", "end"} or
                                   (op.get("edge") == "start" and "at" not in op) or
                                   (op.get("edge") == "end" and "end" not in op)):
            raise FilmError("LLM_INVALID_PLAN", "AI 修剪操作缺少有效 edge/时间值", 422)
        if op["op"] == "set" and op.get("field") not in AI_SETTABLE_FIELDS:
            raise FilmError("LLM_INVALID_PLAN", f"AI 使用了不允许的片段字段：{op.get('field')}", 422)
        if op.get("clip") not in valid_ids:
            raise FilmError("LLM_INVALID_PLAN", f"AI 使用了未知片段 ID：{op.get('clip')}", 422)
        if op["op"] == "move" and op.get("track_id") not in valid_tracks:
            raise FilmError("LLM_INVALID_PLAN", f"AI 使用了未知轨道 ID 或移动到了尚未声明的新轨道：{op.get('track_id')}", 422)
    return operations
