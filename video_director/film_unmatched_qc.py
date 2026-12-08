"""Pure QC rules for first-class FilmDocument UNMATCHED slots.

This module deliberately does not run a render, mutate FilmDocument, or decide
whether a placeholder export was user-authorized. It creates deterministic,
location-rich blockers for the QC and export layers to consume.
"""
from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping
from typing import Any


_UNMATCHED_TAG = "unmatched"
_MAX_REQUIREMENT_CHARS = 2000


def _finite_number(value: Any) -> float | None:
    """Parse a finite numeric value without accepting booleans."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _non_empty_string(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def build_unmatched_qc_issues(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return one blocking QC issue for each valid unresolved slot.

    Malformed slots produce ``UNMATCHED_SLOT_INVALID`` instead of the normal
    unresolved-slot blocker. Both issue types are blocking. Clips with any other
    tag, including intentional ``gap`` clips, are ignored.

    Output order follows document track/clip order. No source path, source URL,
    or asset identifier is copied into the issue payload.
    """
    if not isinstance(document, Mapping):
        raise TypeError("document must be a mapping")

    tracks = document.get("tracks")
    if not isinstance(tracks, list):
        raise TypeError("document.tracks must be a list")

    slots: list[tuple[Mapping[str, Any], Mapping[str, Any], int, int]] = []
    id_counts: Counter[str] = Counter()
    for track_index, track in enumerate(tracks):
        if not isinstance(track, Mapping):
            raise TypeError(f"document.tracks[{track_index}] must be a mapping")
        clips = track.get("clips")
        if not isinstance(clips, list):
            raise TypeError(f"document.tracks[{track_index}].clips must be a list")
        for clip_index, clip in enumerate(clips):
            if not isinstance(clip, Mapping):
                raise TypeError(
                    f"document.tracks[{track_index}].clips[{clip_index}] must be a mapping"
                )
            # IDs are document-wide, not unique only among unmatched slots.
            # A slot colliding with an ordinary media clip is still invalid.
            clip_id = _non_empty_string(clip.get("id"))
            if clip_id:
                id_counts[clip_id] += 1
            if clip.get("tag") != _UNMATCHED_TAG:
                continue
            track_map: Mapping[str, Any] = track
            clip_map: Mapping[str, Any] = clip
            slots.append((track_map, clip_map, track_index, clip_index))

    issues: list[dict[str, Any]] = []
    for track, clip, track_index, clip_index in slots:
        attrs_raw = clip.get("attrs")
        attrs = attrs_raw if isinstance(attrs_raw, Mapping) else {}
        clip_id = _non_empty_string(clip.get("id"))
        track_id = _non_empty_string(track.get("id"))
        at = _finite_number(attrs.get("at"))
        duration = _finite_number(attrs.get("data-unmatched-duration"))
        requirement_raw = attrs.get("data-unmatched-requirement")
        requirement = _non_empty_string(requirement_raw)
        reason_raw = attrs.get("data-unmatched-reason", "UNSPECIFIED")
        reason = _non_empty_string(reason_raw) if isinstance(reason_raw, str) else None
        reason = reason or ("UNSPECIFIED" if reason_raw is None or reason_raw == "" else None)

        invalid_fields: list[str] = []
        if not clip_id:
            invalid_fields.append("clip.id")
        elif id_counts[clip_id] > 1:
            invalid_fields.append("clip.id:duplicate")
        if not track_id:
            invalid_fields.append("track.id")
        if not isinstance(attrs_raw, Mapping):
            invalid_fields.append("clip.attrs")
        if at is None or at < 0:
            invalid_fields.append("attrs.at")
        if duration is None or duration <= 0:
            invalid_fields.append("attrs.data-unmatched-duration")
        if not requirement:
            invalid_fields.append("attrs.data-unmatched-requirement")
        elif len(requirement) > _MAX_REQUIREMENT_CHARS:
            invalid_fields.append("attrs.data-unmatched-requirement:max_length")
        if reason is None:
            invalid_fields.append("attrs.data-unmatched-reason")
        if "src" in attrs:
            invalid_fields.append("attrs.src:forbidden")
        if "data-asset-id" in attrs:
            invalid_fields.append("attrs.data-asset-id:forbidden")

        common = {
            "clip_id": clip_id,
            "track_id": track_id,
            "at": at,
            "duration": duration,
            "requirement": requirement,
            "reason": reason or "UNSPECIFIED",
            "track_index": track_index,
            "clip_index": clip_index,
            "blocking": True,
        }
        if invalid_fields:
            issues.append({
                "code": "UNMATCHED_SLOT_INVALID",
                "severity": "ERROR",
                **common,
                "invalid_fields": invalid_fields,
            })
        else:
            issues.append({
                "code": "UNMATCHED_SLOT_PRESENT",
                "severity": "BLOCKING",
                **common,
            })

    return issues
