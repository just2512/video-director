"""Read-only source-range checks against real media duration for ``film validate``.

The check reuses ``film_document`` source-range parsing and ``prober.probe_media``
(FFprobe with ffmpeg-stderr fallback).  It never edits ``film.html``, History,
clip ``src`` values, or media files.  Each physical media file is probed at most
once per validation, even when several video/audio clips reference it.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from loguru import logger

from video_director import film_document as fd
from video_director import prober

SOURCE_RANGE_DURATION_TOLERANCE = 0.05
SOURCE_RANGE_OUT_OF_BOUNDS = "SOURCE_RANGE_OUT_OF_BOUNDS"
SOURCE_RANGE_REQUIRED = "SOURCE_RANGE_REQUIRED"
MEDIA_PROBE_FAILED = "MEDIA_PROBE_FAILED"
MEDIA_DURATION_UNKNOWN = "MEDIA_DURATION_UNKNOWN"


def _media_identity(path: Path) -> tuple:
    """Stable per-validation key for one physical media file."""
    try:
        stat = os.stat(path)
    except OSError:
        return ("path", os.path.normcase(str(path.resolve())))
    if stat.st_ino:
        return ("file", int(stat.st_dev), int(stat.st_ino))
    return ("path", os.path.normcase(str(path.resolve())))


def _issue(
    code: str,
    clip_id: str,
    src: str,
    source_range: list | None,
    actual_duration: float | None,
    message: str,
) -> dict[str, Any]:
    return {
        "code": code,
        "clip": clip_id,
        "src": src,
        "source_range": source_range,
        "actual_duration": actual_duration,
        "message": message,
    }


def collect_source_range_issues(
    project_id: str,
    doc: Mapping[str, Any],
    resolved_media: Mapping[str, Path] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Return ``(issues, probed_count)`` for video/audio source ranges.

    ``resolved_media`` may supply paths already resolved by the caller's asset
    existence check, keyed by clip ID.  Missing or invalid paths are left to
    that existing check and skipped here.  A media probe failure or an unknown
    duration is reported explicitly instead of being treated as passing.
    """
    issues: list[dict[str, Any]] = []
    probe_results: dict[tuple, prober.ProbeResult | Exception] = {}
    probed_count = 0

    for track in doc.get("tracks", []):
        for clip in track.get("clips", []):
            if clip.get("tag") not in {"video", "audio"}:
                continue
            clip_id = str(clip.get("id") or "")
            attrs = clip.get("attrs") or {}
            src = str(attrs.get("src") or "")
            try:
                src_in, src_out = fd._source_range(src)
            except fd.FilmError as exc:
                issues.append(_issue(
                    exc.code, clip_id, src, None, None, str(exc),
                ))
                continue
            if src_out is None:
                issues.append(_issue(
                    SOURCE_RANGE_REQUIRED,
                    clip_id,
                    src,
                    [src_in, None],
                    None,
                    f"片段 {clip_id} 缺少 #t=in,out 源区间，无法校验真实媒体时长。",
                ))
                continue

            if resolved_media is not None:
                path = resolved_media.get(clip_id)
            else:
                try:
                    path = fd.media_path_for_src(project_id, src)
                except fd.FilmError:
                    continue
            if path is None:
                continue

            identity = _media_identity(Path(path))
            if identity not in probe_results:
                probed_count += 1
                try:
                    probe_results[identity] = prober.probe_media(str(path))
                except Exception as exc:  # noqa: BLE001 - media probing must not crash validation
                    logger.warning(
                        "film validate media probe failed for clip {}: {}",
                        clip_id,
                        type(exc).__name__,
                    )
                    probe_results[identity] = exc
            probe = probe_results[identity]
            source_range = [src_in, src_out]
            if isinstance(probe, Exception) or probe is None:
                issues.append(_issue(
                    MEDIA_PROBE_FAILED,
                    clip_id,
                    src,
                    source_range,
                    None,
                    f"片段 {clip_id} 的媒体探测失败，无法确认源区间与真实时长。",
                ))
                continue

            raw_duration = probe.duration
            try:
                duration = float(raw_duration) if raw_duration is not None else None
            except (TypeError, ValueError):
                duration = None
            if duration is None or not math.isfinite(duration) or duration <= 0:
                issues.append(_issue(
                    MEDIA_DURATION_UNKNOWN,
                    clip_id,
                    src,
                    source_range,
                    None,
                    f"片段 {clip_id} 的媒体未返回有效时长，无法确认源区间；不能视为通过。",
                ))
                continue

            if (
                src_in >= duration
                or src_out > duration + SOURCE_RANGE_DURATION_TOLERANCE
            ):
                # Legacy CompositionIR BGM/ambience loops implicitly; FilmDocument
                # migration keeps the source range spanning the timeline.  Accept
                # only loopable audio whose start lies inside the real media.
                if (
                    fd.is_loopable_audio_clip(clip)
                    and src_in < duration
                    and src_out > duration + SOURCE_RANGE_DURATION_TOLERANCE
                ):
                    continue
                issues.append(_issue(
                    SOURCE_RANGE_OUT_OF_BOUNDS,
                    clip_id,
                    src,
                    source_range,
                    round(duration, 3),
                    (
                        f"片段 {clip_id} 的源区间 [{src_in:.3f}, {src_out:.3f}]s "
                        f"超出素材实际时长 {duration:.3f}s。"
                    ),
                ))

    return issues, probed_count
