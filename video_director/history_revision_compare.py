"""Read-only A/B comparison preflight for saved Project History versions.

This module answers exactly one question: *can two saved revisions be compared
at the same instant because their visible timeline mapping is identical?*  It
does not capture frames, render anything, write History, migrate a format,
touch the live project or expose absolute user paths.

The two versions are read through :mod:`history_read_service` only.  Each
``film.html`` must come from that version's pinned content-addressed snapshot,
its recomputed ``revision_of``/SHA-256 must agree with the manifest, and it
must pass the strict FilmDocument parser.  Any failure to establish that trust
raises :class:`RevisionCompareError` (fail closed); a trusted version whose
mapping cannot match is reported as ``NOT_COMPARABLE`` instead.

Mapping identity is deliberately narrow.  It follows ``at <= t < end`` like
FilmDocument/Look and compares clip ID, track identity/order, render order,
same-track paint order, tag, source path, source range, timing and speed.
Grade, LUT, filter, transform, opacity, mask, keyframes, fades, volume, class
and overrides are visual differences for the later A/B display; they never
make two versions incomparable.  Audio-only changes are reported separately
and never fail the visual mapping.

Mapping order
-------------
Deterministic: ``render_rank``, ``track_id``, ``at``, ``clip_id``.
``render_rank`` is one global effective stack position per distinct visible
active track: tracks are ordered by ``(render_z_index, document track_index)``
and ranked 0..n-1, so a track with several active clips (legal crossfade) gets
exactly one rank.  ``render_z_index`` mirrors the browser runtime (strict
JavaScript ``Number`` grammar, integer, clamped to +/-1,000,000, else document
index) and is informational/diagnostic output only.  Order-preserving z
renumbering (for example 1/5 -> 10/50) is therefore not a mapping change;
only the resulting relative stack order is compared.

Paint order (same track)
------------------------
``film-runtime.js`` appends every track's clips to its lane in document order
and applies only the inline ``style`` ``z-index`` accepted by ``safeStyle``
(integer, ``|z| <= 100000``; anything else stays ``auto``).  The lane's own
integer z-index already isolates stacking, so within one lane the effective
paint order of the active clips is: negative z ascending, then ``auto``/``0``
in document order, then positive z ascending.  ``paint_order`` is each active
clip's position in that sequence and only a change to the sequence (what is
actually painted on top) is a ``PAINT_ORDER_CHANGED`` blocker.  Swapping DOM
order when explicit z already fixes the stack, or renumbering z without
changing the order, stays ``COMPARABLE``.  Geometry/overlap, like every other
visual style, is not tested here.

Hidden tracks
-------------
A track carrying the HTML ``hidden`` attribute is not rendered by the browser
runtime, so its active slots are reported in ``hidden_active_clips`` and never
take part in the visible mapping.  ``data-source-track-hidden`` is *not*
consulted: FilmDocument records it as timeline-collapse metadata, explicitly
not picture visibility.  A track hidden in one version and visible in the
other therefore changes the visible mapping and is reported, never silently
dropped.

Gap/unmatched slots
-------------------
``gap`` is an intentional opaque-black interval (not a media frame) and
``unmatched`` is an unresolved shot placeholder.  They are reported in
``gap_active_clips``/``unmatched_active_clips`` and produce explicit
``GAP_ACTIVE``/``UNMATCHED_ACTIVE`` blockers.  They are never mapping entries.

Policy: an empty visible mapping is never ``COMPARABLE``.  That includes
all-gap, all-unmatched, all-hidden and genuinely no-clip instants by design,
not as an accident of list emptiness: there is no common frame to compare.
"""
from __future__ import annotations

import hashlib
import math
import posixpath
import re
from urllib.parse import unquote

from video_director import film_document as fd
from video_director import history_read_service as read_service

STATUS_COMPARABLE = "COMPARABLE"
STATUS_NOT_COMPARABLE = "NOT_COMPARABLE"
_UNSAFE_SOURCE = "<redacted>"
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")

_VERSION_ID = re.compile(r"[0-9a-f]{40}")
_Z_LIMIT = 1_000_000
_CLIP_Z_LIMIT = 100_000
_CLIP_Z_INDEX = re.compile(r"-?\d{1,6}")
_JS_DECIMAL = re.compile(
    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_JS_RADIX = re.compile(r"0[xX][0-9a-fA-F]+|0[bB][01]+|0[oO][0-7]+")
_MAPPING_ORDER = ("render_rank", "track_id", "at", "clip_id")
_VISUAL_CLIP_TAGS = frozenset({"video", "img", "iframe"})
_VISUAL_SLOT_TAGS = _VISUAL_CLIP_TAGS | {"gap", "unmatched"}
_IDENTITY_FIELDS = (
    "track_id",
    "render_rank",
    "paint_order",
    "tag",
    "source",
    "source_in",
    "source_out",
    "at",
    "end",
    "duration",
    "speed",
)
_FIELD_REASON = {
    "track_id": "TRACK_ID_CHANGED",
    "render_rank": "RENDER_ORDER_CHANGED",
    "paint_order": "PAINT_ORDER_CHANGED",
    "tag": "TAG_CHANGED",
    "source": "SOURCE_CHANGED",
    "source_in": "SOURCE_RANGE_CHANGED",
    "source_out": "SOURCE_RANGE_CHANGED",
    "at": "TIMING_CHANGED",
    "end": "TIMING_CHANGED",
    "duration": "TIMING_CHANGED",
    "speed": "SPEED_CHANGED",
}


class RevisionCompareError(Exception):
    """Invalid caller input, or a requested version that cannot be trusted."""


# ------------------------------------------------------------------ validation


def _validate_project(project_id: object) -> str:
    try:
        return fd.validate_project_id(project_id)
    except (TypeError, ValueError):
        raise RevisionCompareError("项目编号格式无效") from None


def _validate_version(version_id: object, label: str) -> str:
    if not isinstance(version_id, str) or not _VERSION_ID.fullmatch(version_id):
        raise RevisionCompareError(f"{label} 必须是 40 位十六进制提交 ID")
    return version_id


def _validate_time(time_seconds: object) -> float:
    if isinstance(time_seconds, bool) or not isinstance(time_seconds, (int, float)):
        raise RevisionCompareError("time_seconds 必须是有限数字")
    try:
        value = float(time_seconds)
    except (TypeError, ValueError, OverflowError):
        # A huge Python int (e.g. 10**400) overflows the float conversion.
        raise RevisionCompareError("time_seconds 必须是有限数字") from None
    if not math.isfinite(value):
        raise RevisionCompareError("time_seconds 必须是有限数字")
    if value < 0:
        raise RevisionCompareError("time_seconds 不能为负数")
    return value


# ------------------------------------------------------------------ version read


def _load_version(project_id: str, version_id: str) -> tuple[dict, dict]:
    """Read one pinned version and strictly parse its authoritative film.html."""
    try:
        manifest = read_service.read_manifest(project_id, version_id)
    except read_service.HistoryReadError:
        raise RevisionCompareError(
            f"历史版本不可读取：{version_id}") from None

    film_revision = manifest.get("film_revision")
    if not isinstance(film_revision, str) or not film_revision:
        raise RevisionCompareError(
            f"历史版本缺少 film_revision：{version_id}")

    try:
        film_file = read_service.read_version_file(
            project_id, version_id, fd.FILM_NAME)
    except read_service.HistoryReadError:
        raise RevisionCompareError(
            f"历史版本缺少 film.html：{version_id}") from None

    data = film_file["data"]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise RevisionCompareError(
            f"历史版本 film.html 不是有效 UTF-8：{version_id}") from None

    # ``load_existing`` only cross-checks manifest/tree/CAS pointers; it does
    # not prove the bytes still describe the recorded revision.  Recompute both
    # identities from the historical bytes here.
    if fd.revision_of(text) != film_revision:
        raise RevisionCompareError(
            f"历史版本 film.html 与记录的 film_revision 不一致：{version_id}")
    actual_sha = hashlib.sha256(data).hexdigest()
    if actual_sha != film_file["sha256"]:
        raise RevisionCompareError(
            f"历史版本 film.html 内容摘要与内容存储不一致：{version_id}")
    if "film_sha256" in manifest:
        recorded_sha = manifest.get("film_sha256")
        if not isinstance(recorded_sha, str) or recorded_sha != actual_sha:
            raise RevisionCompareError(
                f"历史版本 film.html 与记录的 film_sha256 不一致：{version_id}")

    try:
        document = fd.parse_film(text)
    except fd.FilmError:
        raise RevisionCompareError(
            f"历史版本 film.html 无法严格解析：{version_id}") from None
    return manifest, document


# --------------------------------------------------------------------- mapping


def _timeline_duration(document: dict) -> float | None:
    """The full timeline end: the maximum authoritative ``clip_end``."""
    ends = []
    for track in document.get("tracks") or []:
        for clip in track.get("clips") or []:
            end = fd.clip_end(clip)
            if end is not None and math.isfinite(float(end)):
                ends.append(float(end))
    return max(ends) if ends else None


def _js_number(raw: object) -> float:
    """Parse a string exactly like the runtime's ``Number(value)``.

    Accepts trimmed empty (0), signed decimal/exponent, and unsigned
    ``0x``/``0b``/``0o`` integers.  Rejects underscores, Unicode digits, NaN,
    Infinity, and anything else, returning ``math.nan`` so the caller falls
    back to the document index.
    """
    if raw is None:
        return 0.0
    text = str(raw).strip()
    if text == "":
        return 0.0
    if _JS_RADIX.fullmatch(text):
        base = {"x": 16, "b": 2, "o": 8}[text[1].lower()]
        try:
            return float(int(text, base))
        except (ValueError, OverflowError):
            return math.nan
    if not _JS_DECIMAL.fullmatch(text):
        return math.nan
    try:
        return float(text)
    except (ValueError, OverflowError):
        return math.nan


def _render_order(track: dict, track_index: int) -> int:
    """Effective stacking order, mirroring ``webui/static/js/film-runtime.js``.

    ``Number("")`` is 0 in JavaScript, so a valueless ``data-render-z-index``
    resolves to 0 there; a non-numeric or non-integer value (including
    ``1_000`` and overflowed values) falls back to the track's document index.
    An accepted value is clamped to +/-1,000,000.
    """
    attrs = track.get("attrs") or {}
    if "data-render-z-index" not in attrs:
        return track_index
    number = _js_number(attrs.get("data-render-z-index"))
    if math.isfinite(number) and number.is_integer():
        return max(-_Z_LIMIT, min(_Z_LIMIT, int(number)))
    return track_index


def _clip_z_index(attrs: dict) -> int | None:
    """Clip stacking value accepted by ``safeStyle``; ``None`` means ``auto``.

    The runtime splits the inline style on ``;`` and applies every valid
    ``z-index`` declaration in order, so the last accepted one wins.  Anything
    the runtime would ignore (non-integer, out of range) stays ``auto``.
    """
    style = attrs.get("style")
    if not isinstance(style, str):
        return None
    value: int | None = None
    for part in style.split(";"):
        colon = part.find(":")
        if colon < 1:
            continue
        if part[:colon].strip().lower() != "z-index":
            continue
        raw = part[colon + 1:].strip()
        if not raw or _CLIP_Z_INDEX.fullmatch(raw) is None:
            continue
        number = int(raw)
        if abs(number) <= _CLIP_Z_LIMIT:
            value = number
    return value


def _paint_sort_key(entry: dict) -> tuple[int, int, int]:
    """Effective within-lane paint position, mirroring the browser runtime.

    The lane is a stacking context (absolute + integer z-index), so clip order
    inside it is: negative z ascending, then ``auto``/``0`` in document order,
    then positive z ascending.  Equal explicit z also falls back to document
    order.
    """
    z = entry["clip_z_index"]
    if z is None or z == 0:
        return (1, 0, entry["clip_index"])
    if z < 0:
        return (0, z, entry["clip_index"])
    return (2, z, entry["clip_index"])


def _premerge_source_key(raw: str) -> str:
    """Temporary pre-merge spelling of the shared canonical source key.

    Once ``film_resource_references`` is present (B1/#483 merges), the shared
    ``source_key`` below is used instead; this branch-local fallback only keeps
    the independent PR testable while B1 is still unmerged.
    """
    cut = len(raw)
    for separator in ("?", "#"):
        index = raw.find(separator)
        if index != -1 and index < cut:
            cut = index
    decoded = unquote(raw[:cut])
    if not decoded:
        return ""
    if "\\" in decoded or decoded.startswith("//"):
        return decoded
    normalized = posixpath.normpath(decoded)
    return "" if normalized == "." else normalized


def _canonical_source_key(src: str) -> str:
    raw = str(src or "").strip()
    try:
        from video_director.film_resource_references import source_key as shared_key
    except ImportError:
        shared_key = None
    if shared_key is not None:
        return shared_key(raw)
    return _premerge_source_key(raw)


def _is_safe_local_key(key: str) -> bool:
    if not isinstance(key, str) or not key:
        return False
    if "\\" in key or ":" in key:
        return False
    if key.startswith("/"):
        return False
    if _DRIVE_PREFIX.match(key) or _SCHEME.match(key):
        return False
    return all(part not in ("", ".", "..") for part in key.split("/"))


def _source_ref(src: str) -> str:
    """Canonical project-relative source key; unsafe refs use a safe marker."""
    key = _canonical_source_key(src)
    if not _is_safe_local_key(key):
        return _UNSAFE_SOURCE
    return key


def _clip_at(clip: dict) -> float:
    attrs = clip.get("attrs") or {}
    raw = attrs.get("at")
    return 0.0 if raw in (None, "") else float(raw)


def _clip_speed(tag: str, attrs: dict) -> float:
    if tag not in {"video", "audio"}:
        return 1.0
    raw = attrs.get("speed")
    return 1.0 if raw in (None, "") else float(raw)


def _safe_volume(raw: object) -> float | None:
    """Informational volume only: invalid input becomes None, never an error."""
    if raw in (None, ""):
        return 1.0
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _slot_entry(track: dict, track_index: int, render_z: int,
                clip: dict, clip_index: int, at: float, end: float) -> dict:
    attrs = clip.get("attrs") or {}
    tag = str(clip.get("tag") or "")
    if tag in _VISUAL_CLIP_TAGS:
        src = str(attrs.get("src") or "")
        source = _source_ref(src)
        source_in, source_out = fd._source_range(src)
        speed = _clip_speed(tag, attrs)
        clip_z = _clip_z_index(attrs)
    else:
        # gap/unmatched carry no source and are never styled by the runtime;
        # they are report-only slots.
        source, source_in, source_out, speed = None, None, None, 1.0
        clip_z = None
    return {
        "clip_id": str(clip.get("id") or ""),
        "tag": tag,
        "track_id": str(track.get("id") or ""),
        "track_index": track_index,
        "clip_index": clip_index,
        "render_z_index": render_z,
        "clip_z_index": clip_z,
        "render_rank": None,
        "paint_order": None,
        "source": source,
        "source_in": source_in,
        "source_out": source_out,
        "at": at,
        "end": end,
        "duration": fd.clip_duration(clip),
        "speed": speed,
        "hidden": False,
    }


def _sort_key(entry: dict) -> tuple:
    rank = entry.get("render_rank")
    if rank is None:  # hidden/gap/unmatched: document position orders the report
        rank = entry["track_index"]
    return (
        rank,
        entry["track_id"],
        entry["at"],
        entry["clip_id"],
    )


def _active_slots(document: dict, time_seconds: float) -> dict[str, list[dict]]:
    """Active visual clips, hidden slots, gaps and unmatched placeholders."""
    result: dict[str, list[dict]] = {
        "visible": [], "hidden": [], "gap": [], "unmatched": [],
    }
    for track_index, track in enumerate(document.get("tracks") or []):
        attrs = track.get("attrs") or {}
        track_hidden = "hidden" in attrs
        render_z = _render_order(track, track_index)
        for clip_index, clip in enumerate(track.get("clips") or []):
            tag = clip.get("tag")
            if tag not in _VISUAL_SLOT_TAGS:
                continue
            at = _clip_at(clip)
            end = fd.clip_end(clip)
            if end is None or not (at <= time_seconds < float(end)):
                continue
            entry = _slot_entry(
                track, track_index, render_z, clip, clip_index, at, float(end))
            if track_hidden:
                entry["hidden"] = True
                result["hidden"].append(entry)
            elif tag in _VISUAL_CLIP_TAGS:
                result["visible"].append(entry)
            elif tag == "gap":
                result["gap"].append(entry)
            else:
                result["unmatched"].append(entry)

    # One global effective stack position per distinct visible active track.
    # Sorting is by (effective z, document index, track_id); a track with several
    # active clips (legal crossfade) receives exactly one rank.  Only this rank
    # is compared: order-preserving z renumbering is not a mapping change.
    track_stack: dict[str, tuple[int, int]] = {}
    for entry in result["visible"]:
        track_stack.setdefault(
            entry["track_id"], (entry["render_z_index"], entry["track_index"]))
    ordered = sorted(
        track_stack,
        key=lambda track_id: (
            track_stack[track_id][0], track_stack[track_id][1], track_id))
    rank_by_track = {
        track_id: position for position, track_id in enumerate(ordered)}
    for entry in result["visible"]:
        entry["render_rank"] = rank_by_track[entry["track_id"]]

    # Within-lane paint order.  A lane carries an integer z-index and is its own
    # stacking context, so a clip's position only competes with clips on the
    # same track.  Positions are per active clip, not an absolute stack index.
    by_lane: dict[int, list[dict]] = {}
    for entry in result["visible"]:
        by_lane.setdefault(entry["track_index"], []).append(entry)
    for lane_entries in by_lane.values():
        lane_entries.sort(key=_paint_sort_key)
        for position, entry in enumerate(lane_entries):
            entry["paint_order"] = position

    for entries in result.values():
        entries.sort(key=_sort_key)
    return result


def _active_audio_clips(document: dict, time_seconds: float) -> list[dict]:
    """Active audio clips, reported informationally and never mapping failures.

    Mirrors ``film_render._audio_specs``: hidden/muted tracks and muted clips do
    not contribute audio.  Volume/envelope differences belong to the later A/B
    display, not to visual-mapping comparability.
    """
    entries: list[dict] = []
    for track_index, track in enumerate(document.get("tracks") or []):
        track_attrs = track.get("attrs") or {}
        if "hidden" in track_attrs or "muted" in track_attrs:
            continue
        for clip in track.get("clips") or []:
            if clip.get("tag") != "audio":
                continue
            clip_attrs = clip.get("attrs") or {}
            if "muted" in clip_attrs:
                continue
            at = _clip_at(clip)
            end = fd.clip_end(clip)
            if end is None or not (at <= time_seconds < float(end)):
                continue
            src = str(clip_attrs.get("src") or "")
            source_in, source_out = fd._source_range(src)
            entries.append({
                "clip_id": str(clip.get("id") or ""),
                "track_id": str(track.get("id") or ""),
                "track_index": track_index,
                "source": _source_ref(src),
                "source_in": source_in,
                "source_out": source_out,
                "at": at,
                "end": float(end),
                "duration": fd.clip_duration(clip),
                "speed": _clip_speed("audio", clip_attrs),
                "volume": _safe_volume(clip_attrs.get("volume")),
            })
    entries.sort(key=lambda entry: (
        entry["track_index"], entry["track_id"], entry["at"], entry["clip_id"]))
    return entries


# ------------------------------------------------------------------ comparison


def _pair_mapping(base_entries: list[dict],
                  target_entries: list[dict]) -> tuple[list[dict], list[dict]]:
    """Pair by clip ID only; never by position when IDs differ."""
    base_by_id = {entry["clip_id"]: entry for entry in base_entries}
    target_by_id = {entry["clip_id"]: entry for entry in target_entries}
    ordered_ids = [entry["clip_id"] for entry in base_entries]
    ordered_ids.extend(
        entry["clip_id"] for entry in target_entries
        if entry["clip_id"] not in base_by_id
    )

    pairs: list[dict] = []
    reasons: list[dict] = []
    for clip_id in ordered_ids:
        left = base_by_id.get(clip_id)
        right = target_by_id.get(clip_id)
        if left is None:
            pairs.append({
                "clip_id": clip_id, "base": None, "target": right,
                "match": False, "differences": ["CLIP_ONLY_IN_TARGET"],
            })
            reasons.append({
                "code": "CLIP_ONLY_IN_TARGET", "side": "target",
                "clip_id": clip_id,
                "message": f"片段 {clip_id} 只存在于 target 版本",
            })
            continue
        if right is None:
            pairs.append({
                "clip_id": clip_id, "base": left, "target": None,
                "match": False, "differences": ["CLIP_ONLY_IN_BASE"],
            })
            reasons.append({
                "code": "CLIP_ONLY_IN_BASE", "side": "base",
                "clip_id": clip_id,
                "message": f"片段 {clip_id} 只存在于 base 版本",
            })
            continue

        changed_by_code: dict[str, list[str]] = {}
        for field in _IDENTITY_FIELDS:
            if left[field] != right[field]:
                code = _FIELD_REASON[field]
                changed_by_code.setdefault(code, []).append(field)
        differences = list(changed_by_code)
        for code, fields in changed_by_code.items():
            reasons.append({
                "code": code,
                "clip_id": clip_id,
                "fields": fields,
                "message": f"片段 {clip_id} 的映射不一致：{', '.join(fields)}",
            })
        pairs.append({
            "clip_id": clip_id, "base": left, "target": right,
            "match": not differences, "differences": differences,
        })
    return pairs, reasons


def _verify_sources(project_id: str, version_id: str, manifest: dict,
                    entries: list[dict], side: str, reasons: list[dict]) -> None:
    """Each visible source must be recorded and readable from that version's CAS."""
    recorded = {entry.get("ref") for entry in manifest.get("entries") or []}
    for ref in sorted({entry["source"] for entry in entries if entry.get("source")}):
        if ref == _UNSAFE_SOURCE:
            reasons.append({
                "code": "SOURCE_UNSAFE", "side": side, "source": _UNSAFE_SOURCE,
                "message": "active clip source is unsafe or escapes the project root",
            })
            continue
        if ref not in recorded:
            reasons.append({
                "code": "SOURCE_NOT_IN_VERSION", "side": side, "source": ref,
                "message": f"{ref} 未记录在该版本清单中",
            })
            continue
        try:
            # Historical CAS read only: never the live project working file.
            read_service.read_version_file(project_id, version_id, ref)
        except read_service.HistoryReadError:
            reasons.append({
                "code": "SOURCE_UNREADABLE", "side": side, "source": ref,
                "message": f"{ref} 无法从该版本的内容存储中读取",
            })


def _version_info(manifest: dict, document: dict, duration: float | None,
                  slots: dict[str, list[dict]], audio: list[dict]) -> dict:
    stage = document.get("stage") or {}
    return {
        "version_id": manifest.get("version_id"),
        "film_revision": manifest.get("film_revision"),
        "stage": {
            "width": int(stage.get("width", 0)),
            "height": int(stage.get("height", 0)),
        },
        "fps": int(document.get("fps", 0)),
        "duration": duration,
        "active_clips": slots["visible"],
        "hidden_active_clips": slots["hidden"],
        "gap_active_clips": slots["gap"],
        "unmatched_active_clips": slots["unmatched"],
        "audio_active_clips": audio,
    }


_EMPTY_SLOTS: dict[str, list[dict]] = {
    "visible": [], "hidden": [], "gap": [], "unmatched": [],
}


def _result(*, project_id: str, time_seconds: float,
            base_info: dict, target_info: dict,
            mapping: list[dict], reasons: list[dict]) -> dict:
    comparable = not reasons
    return {
        "status": STATUS_COMPARABLE if comparable else STATUS_NOT_COMPARABLE,
        "comparable": comparable,
        "project_id": project_id,
        "time_seconds": time_seconds,
        "base": base_info,
        "target": target_info,
        "mapping": mapping,
        "reasons": reasons,
        "ordering": {
            "mapping": list(_MAPPING_ORDER),
            "informational": [
                "render_z_index", "clip_index", "clip_z_index", "track_index"],
            "time_convention": "at <= t < end",
        },
    }


# ------------------------------------------------------------------ public API


def plan_revision_comparison(project_id: str, version_a: str, version_b: str,
                             time_seconds: float) -> dict:
    """Plan a read-only same-instant A/B comparison of two saved versions.

    Raises :class:`RevisionCompareError` for invalid caller input or a version
    that cannot be trusted (unknown/unpinned/corrupt manifest, non-UTF-8 or
    malformed film.html, recorded revision/SHA mismatch).  Trusted versions
    that cannot map at ``time_seconds`` return ``NOT_COMPARABLE`` with
    machine-readable ``reasons``.
    """
    pid = _validate_project(project_id)
    a = _validate_version(version_a, "version_a")
    b = _validate_version(version_b, "version_b")
    moment = _validate_time(time_seconds)

    base_manifest, base_document = _load_version(pid, a)
    target_manifest, target_document = _load_version(pid, b)
    base_duration = _timeline_duration(base_document)
    target_duration = _timeline_duration(target_document)

    reasons: list[dict] = []
    time_in_range = True
    for side, duration in (("base", base_duration), ("target", target_duration)):
        if duration is None:
            time_in_range = False
            reasons.append({
                "code": "TIME_OUT_OF_RANGE", "side": side, "duration": None,
                "time_seconds": moment,
                "message": f"{side} 版本没有可测量的时间线，无法定位比较时刻",
            })
        elif not (0.0 <= moment < duration):
            time_in_range = False
            reasons.append({
                "code": "TIME_OUT_OF_RANGE", "side": side, "duration": duration,
                "time_seconds": moment,
                "message": f"{moment} 超出 {side} 版本时间线 [0, {duration})",
            })

    if not time_in_range:
        return _result(
            project_id=pid, time_seconds=moment,
            base_info=_version_info(
                base_manifest, base_document, base_duration, _EMPTY_SLOTS, []),
            target_info=_version_info(
                target_manifest, target_document, target_duration, _EMPTY_SLOTS, []),
            mapping=[], reasons=reasons,
        )

    base_slots = _active_slots(base_document, moment)
    target_slots = _active_slots(target_document, moment)
    base_audio = _active_audio_clips(base_document, moment)
    target_audio = _active_audio_clips(target_document, moment)

    base_stage = _version_info(
        base_manifest, base_document, base_duration, _EMPTY_SLOTS, [])["stage"]
    target_stage = _version_info(
        target_manifest, target_document, target_duration, _EMPTY_SLOTS, [])["stage"]
    if base_stage != target_stage:
        reasons.append({
            "code": "STAGE_MISMATCH", "base": base_stage, "target": target_stage,
            "message": f"舞台尺寸不一致：{base_stage} != {target_stage}",
        })
    base_fps = int(base_document.get("fps", 0))
    target_fps = int(target_document.get("fps", 0))
    if base_fps != target_fps:
        reasons.append({
            "code": "FPS_MISMATCH", "base": base_fps, "target": target_fps,
            "message": f"帧率不一致：{base_fps} != {target_fps}",
        })

    for side, slots in (("base", base_slots), ("target", target_slots)):
        if not slots["visible"]:
            reasons.append({
                "code": "NO_ACTIVE_VISUAL_MAPPING", "side": side,
                "message": f"{side} 版本在该时刻没有可见画面片段",
            })
        if slots["gap"]:
            reasons.append({
                "code": "GAP_ACTIVE", "side": side,
                "clip_ids": [entry["clip_id"] for entry in slots["gap"]],
                "message": f"{side} 版本在该时刻处于有意留白区间，不能作为画面比较",
            })
        if slots["unmatched"]:
            reasons.append({
                "code": "UNMATCHED_ACTIVE", "side": side,
                "clip_ids": [entry["clip_id"] for entry in slots["unmatched"]],
                "message": f"{side} 版本在该时刻是未匹配占位，不能作为画面比较",
            })

    mapping, mapping_reasons = _pair_mapping(
        base_slots["visible"], target_slots["visible"])
    reasons.extend(mapping_reasons)

    _verify_sources(
        pid, a, base_manifest, base_slots["visible"], "base", reasons)
    _verify_sources(
        pid, b, target_manifest, target_slots["visible"], "target", reasons)

    return _result(
        project_id=pid, time_seconds=moment,
        base_info=_version_info(
            base_manifest, base_document, base_duration, base_slots, base_audio),
        target_info=_version_info(
            target_manifest, target_document, target_duration, target_slots, target_audio),
        mapping=mapping, reasons=reasons,
    )


__all__ = [
    "STATUS_COMPARABLE",
    "STATUS_NOT_COMPARABLE",
    "RevisionCompareError",
    "plan_revision_comparison",
]
