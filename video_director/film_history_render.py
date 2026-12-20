"""Render a saved FilmDocument history version from its HistoryRenderSnapshot.

The historical renderer is a thin adapter over the existing Film Renderer:

* :mod:`video_director.history_render_snapshot` materializes the saved
  version's complete content-addressed dependency closure under the run temp
  directory and re-verifies ``film.html`` provenance, sizes, digests and links.
* :func:`video_director.film_render._capture_runtime_samples` is the single
  shared forward + reverse Chromium runtime loop used by live look/capture.
* This module builds the runtime payload exclusively from the historical
  ``film.html`` text and the materialized snapshot files.  It never calls
  ``fd.read_project_film``, ``fd.film_payload``, the live project manifest, or
  ``media_path_for_src``; missing, corrupt or unsafe history dependencies raise
  an explicit ``HISTORICAL_RENDER_BLOCKED`` error instead of falling back to
  the live workspace.

Nothing is written to the project directory or to History.  The only writes
are the snapshot directory inside ``temp_root`` (default: the current run temp
directory) which is removed in ``finally``.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from pathlib import Path
from urllib.parse import quote

from video_director import config
from video_director import film_document as fd
from video_director import film_render as render
from video_director import history_read_service as read_service
from video_director import history_render_snapshot as history_snapshot

HISTORICAL_RENDER_BLOCKED = "HISTORICAL_RENDER_BLOCKED"
HISTORICAL_SOURCE = "history"
_MANIFEST_REF = "assets/manifest.json"
_SOURCE_LESS_TAGS = frozenset({"gap", "unmatched"})


class HistoricalFilmRenderError(render.FilmRenderError):
    """Historical rendering is explicitly blocked; live data is never used."""

    blocked = True


def _blocked(reason_code: str, message: str, *, snapshot_code: str | None = None,
             ref: str | None = None, status: int = 409) -> HistoricalFilmRenderError:
    details: dict = {"blocked": True, "reason": reason_code}
    if snapshot_code:
        details["snapshot_code"] = snapshot_code
    if ref:
        details["ref"] = ref
    return HistoricalFilmRenderError(
        HISTORICAL_RENDER_BLOCKED, message, status, details)


def _default_temp_root() -> Path:
    run_temp = os.environ.get("VIDEO_DIRECTOR_RUN_TEMP", "").strip()
    if run_temp:
        return Path(run_temp)
    return Path(tempfile.gettempdir())


def _historical_film_text(project_id: str, version_id: str) -> str:
    """Read film.html bytes from the version CAS only (never the live file)."""
    try:
        record = read_service.read_version_file(
            project_id, version_id, fd.FILM_NAME)
    except read_service.HistoryReadError as exc:
        raise _blocked(
            "historical_film_html_unavailable",
            "historical film.html could not be read from the saved version",
            snapshot_code=getattr(exc, "code", None) or "VERSION_UNREADABLE",
            ref=fd.FILM_NAME,
        ) from None
    data = record.get("data")
    if not isinstance(data, bytes):
        raise _blocked(
            "historical_film_html_invalid",
            "historical film.html bytes are invalid",
            snapshot_code="CORRUPT_OBJECT", ref=fd.FILM_NAME)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise _blocked(
            "historical_film_html_invalid",
            "historical film.html is not UTF-8 text",
            snapshot_code="INVALID_UTF8", ref=fd.FILM_NAME) from None


def _initial_sources(doc: dict) -> list[str]:
    sources: list[str] = []
    for track in doc.get("tracks", []) or []:
        for clip in track.get("clips", []) or []:
            tag = clip.get("tag")
            if tag in _SOURCE_LESS_TAGS:
                continue
            src = str((clip.get("attrs") or {}).get("src") or "")
            path = src.split("#", 1)[0]
            if path and path not in sources:
                sources.append(path)
    return sources


def _historical_lut(asset_id: str, snapshot, base_url: str, project_id: str) -> dict:
    """Resolve a grade LUT strictly from the snapshot's saved manifest and CAS."""
    manifest_path = snapshot.path_for(_MANIFEST_REF)
    if manifest_path is None:
        raise _blocked(
            "historical_lut_manifest_missing",
            "graded clip requires assets/manifest.json which is not in the saved version",
            snapshot_code="UNRECORDED_REFERENCE", ref=_MANIFEST_REF)
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise _blocked(
            "historical_lut_manifest_invalid",
            "historical assets/manifest.json is unreadable",
            snapshot_code="CORRUPT_OBJECT", ref=_MANIFEST_REF) from None
    entries = manifest if isinstance(manifest, list) else []
    entry = next(
        (item for item in entries
         if isinstance(item, dict) and item.get("id") == asset_id), None)
    if entry is None:
        raise _blocked(
            "historical_lut_unrecorded",
            "graded clip references a LUT asset not recorded in the saved manifest",
            snapshot_code="UNRECORDED_REFERENCE", ref=_MANIFEST_REF)
    lut_file = entry.get("file")
    expected_sha = entry.get("sha256")
    if (not isinstance(lut_file, str) or not lut_file
            or not isinstance(expected_sha, str)):
        raise _blocked(
            "historical_lut_invalid",
            "historical LUT manifest entry is incomplete",
            snapshot_code="CORRUPT_MANIFEST", ref=_MANIFEST_REF)
    lut_path = snapshot.path_for(lut_file)
    if lut_path is None:
        raise _blocked(
            "historical_lut_missing",
            "graded clip references a LUT file not materialized in the saved version",
            snapshot_code="MISSING_OBJECT", ref=lut_file)
    try:
        data = lut_path.read_bytes()
    except OSError:
        raise _blocked(
            "historical_lut_missing",
            "historical LUT file is unreadable",
            snapshot_code="MISSING_OBJECT", ref=lut_file) from None
    if hashlib.sha256(data).hexdigest() != expected_sha:
        raise _blocked(
            "historical_lut_corrupt",
            "historical LUT file does not match its saved digest",
            snapshot_code="CORRUPT_OBJECT", ref=lut_file)
    try:
        lut_text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise _blocked(
            "historical_lut_corrupt",
            "historical LUT file is not UTF-8 text",
            snapshot_code="INVALID_UTF8", ref=lut_file) from None
    return {
        "url": (base_url + "/media?project_id=" + quote(project_id, safe="")
                + "&src=" + quote(lut_file, safe="")),
        "sha256": expected_sha,
        "data": lut_text,
        "ref": lut_file,
    }


def _history_runtime_payload(project_id: str, version_id: str, revision: str,
                             doc: dict, snapshot, base_url: str) -> dict:
    """Build the Film Runtime payload from historical doc + snapshot only."""
    tracks = []
    timeline_end = 0.0
    for track in doc.get("tracks", []) or []:
        clips = []
        for clip in track.get("clips", []) or []:
            attrs = clip.get("attrs") or {}
            src = str(attrs.get("src") or "")
            raw_path, marker, fragment = src.partition("#")
            source_less = clip.get("tag") in _SOURCE_LESS_TAGS
            if source_less:
                media_url = None
                src_in, src_out = None, None
            else:
                media_url = (base_url + "/media?project_id=" + quote(project_id, safe="")
                             + "&src=" + quote(raw_path, safe="")
                             + (("#" + fragment) if marker else ""))
                src_in, src_out = fd._source_range(src)
                if snapshot.path_for(raw_path) is None:
                    raise _blocked(
                        "historical_resource_missing",
                        f"clip resource is not in the saved version snapshot: {raw_path}",
                        snapshot_code="UNRECORDED_REFERENCE", ref=raw_path)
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
                    asset_id = str(lut.get("asset_id") or "")
                    if asset_id:
                        lut_resolved = _historical_lut(
                            asset_id, snapshot, base_url, project_id)
                        grade_lut_url = lut_resolved["url"]
                        grade_lut_sha256 = lut_resolved["sha256"]
                        grade_lut_data = lut_resolved["data"]
            entry = {
                "id": clip["id"],
                "tag": clip["tag"],
                "attrs": attrs,
                "at": float(attrs.get("at", 0) or 0),
                "duration": fd.clip_duration(clip),
                "end": fd.clip_end(clip),
                "src_in": src_in,
                "src_out": src_out,
                "media_url": media_url,
                "grade_lut_url": grade_lut_url,
                "grade_lut_sha256": grade_lut_sha256,
                "grade_lut_data": grade_lut_data,
            }
            if clip["tag"] == "video" and not source_less:
                entry["source_fps"] = render._source_video_fps(
                    project_id, raw_path, snapshot)
            clips.append(entry)
            end = entry.get("end")
            if isinstance(end, (int, float)) and end > timeline_end:
                timeline_end = float(end)
        tracks.append({"id": track["id"], "attrs": track["attrs"], "clips": clips})
    return {
        "ok": True,
        "exists": True,
        "project_id": project_id,
        "rev": revision,
        "stage": doc["stage"],
        "fps": doc.get("fps", config.DEFAULT_FPS),
        "head_html": doc.get("head_html", ""),
        "render_css": render._style_blocks(doc.get("head_html", "")),
        "tracks": tracks,
        "markers": list(doc.get("markers") or []),
        "warnings": list(doc.get("warnings") or []),
        "duration": timeline_end,
        "migration": None,
        "historical_version_id": version_id,
    }


def render_film_history_frame(project_id: str, version_id: str, time: float, *,
                              temp_root: object = None,
                              clip_id: str | None = None) -> dict:
    """Render one frame of a saved FilmDocument version via its history snapshot.

    Raises :class:`HistoricalFilmRenderError` (``code == HISTORICAL_RENDER_BLOCKED``)
    when the saved version, its closure, or any referenced resource cannot be
    proven and materialized from History.  Live project files are never read.
    """
    try:
        pid = fd.validate_project_id(project_id)
    except (TypeError, ValueError, fd.FilmError) as exc:
        raise _blocked(
            "historical_invalid_project", f"invalid project id: {exc}",
            snapshot_code="INVALID_PROJECT", status=422) from None
    if not isinstance(version_id, str) or not version_id.strip():
        raise _blocked(
            "historical_invalid_version", "version_id is required",
            snapshot_code="INVALID_VERSION", status=422)
    if (isinstance(time, bool) or not isinstance(time, (int, float))
            or not math.isfinite(float(time))):
        raise render.FilmRenderError(
            "INVALID_CAPTURE_TIME", "historical capture time must be a finite number", 422)
    sample = round(float(time), 6)
    if sample < 0:
        raise render.FilmRenderError(
            "INVALID_CAPTURE_TIME", "historical capture time must be non-negative", 422)
    if clip_id is not None and (not isinstance(clip_id, str) or not clip_id.strip()):
        raise render.FilmRenderError("INVALID_CLIP_ID", "clip_id must not be empty", 422)

    root = Path(temp_root) if temp_root is not None else _default_temp_root()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise _blocked(
            "historical_temp_root_unavailable",
            "historical render temp_root cannot be created",
            snapshot_code="UNSAFE_TEMP_ROOT") from None

    film_text = _historical_film_text(pid, version_id)
    try:
        doc = fd.parse_film(film_text)
    except fd.FilmError as exc:
        raise _blocked(
            "historical_film_invalid",
            f"saved film.html is not a valid FilmDocument: {exc}",
            snapshot_code="INVALID_FILM", status=422) from None
    revision = fd.revision_of(film_text)

    width, height = int(doc["stage"]["width"]), int(doc["stage"]["height"])
    if not 16 <= width <= render.MAX_STAGE_EDGE or not 16 <= height <= render.MAX_STAGE_EDGE:
        raise render.FilmRenderError(
            "INVALID_STAGE_SIZE",
            f"historical stage size {width}x{height} is outside the renderable range", 422)
    clips = [clip for track in doc.get("tracks", []) or []
             for clip in track.get("clips", []) or []]
    if not clips:
        raise render.FilmRenderError(
            "EMPTY_FILM", "saved historical FilmDocument has no clips", 422)
    for track in doc.get("tracks", []) or []:
        for clip in track.get("clips", []) or []:
            if clip.get("tag") == "iframe":
                src = str((clip.get("attrs") or {}).get("src") or "").split("#", 1)[0]
                if not src.replace("\\", "/").lower().endswith((".html", ".htm")):
                    raise render.FilmRenderError(
                        "UNSUPPORTED_IFRAME_SOURCE",
                        f"historical iframe clip {clip['id']} must reference a project .html/.htm scene",
                        422)
    durations = [fd.clip_duration(clip) for clip in clips]
    if any(duration is None for duration in durations):
        missing = [clip["id"] for clip, duration in zip(clips, durations)
                   if duration is None]
        raise render.FilmRenderError(
            "SOURCE_RANGE_REQUIRED",
            "historical clips lack explicit source ranges: " + ", ".join(missing[:12]), 422)
    duration = max(float(fd.clip_end(clip) or 0) for clip in clips)
    if not math.isfinite(duration) or duration <= 0 or duration > render.MAX_RENDER_SECONDS:
        raise render.FilmRenderError(
            "DURATION_LIMIT", "historical film duration is outside the renderable range", 422)
    if sample >= duration:
        raise render.FilmRenderError(
            "INVALID_CAPTURE_TIME",
            f"historical capture time must be in [0, {duration:.3f}) seconds", 422)

    if clip_id is not None:
        target_id = clip_id.strip()
        matches = [clip for clip in clips if clip["id"] == target_id]
        if not matches:
            raise render.FilmRenderError(
                "CLIP_NOT_FOUND", f"clip {target_id} is not in the saved historical version", 422)
        if len(matches) > 1:
            raise render.FilmRenderError(
                "CLIP_AMBIGUOUS", f"clip {target_id} is not unique in the saved version", 422)

    snapshot = None
    try:
        try:
            snapshot = history_snapshot.build_history_render_snapshot(
                pid, version_id, _initial_sources(doc), root)
        except history_snapshot.HistoryRenderSnapshotError as exc:
            raise _blocked(
                "historical_snapshot_blocked",
                f"historical render blocked: {exc.code}",
                snapshot_code=exc.code, ref=getattr(exc, "ref", None)) from None
        except render.ResourceSnapshotError as exc:
            raise _blocked(
                "historical_snapshot_blocked",
                f"historical render blocked: {exc}",
                snapshot_code="RESOURCE_SNAPSHOT_FAILED") from None

        # The snapshot's own film.html must match the bytes we parsed above;
        # provenance was verified by the snapshot builder against the manifest.
        snapshot_film = snapshot.path_for(fd.FILM_NAME)
        if snapshot_film is None:
            raise _blocked(
                "historical_film_html_missing",
                "historical film.html is not present in the materialized snapshot",
                snapshot_code="CORRUPT_MANIFEST", ref=fd.FILM_NAME)
        snapshot_text = snapshot_film.read_bytes().decode("utf-8")
        if fd.revision_of(snapshot_text) != revision:
            raise _blocked(
                "historical_film_mismatch",
                "historical snapshot film.html changed after provenance verification",
                snapshot_code="SNAPSHOT_CORRUPT", ref=fd.FILM_NAME)

        try:
            render._validate_source_ranges(pid, doc, snapshot)
        except render.FilmRenderError as exc:
            if exc.code == "RESOURCE_NOT_PINNED":
                raise _blocked(
                    "historical_resource_missing",
                    f"historical render blocked: {exc}",
                    snapshot_code="UNRECORDED_REFERENCE") from None
            raise

        def payload_factory(base_url: str) -> dict:
            return _history_runtime_payload(
                pid, version_id, revision, doc, snapshot, base_url)

        try:
            captured = render._capture_runtime_samples(
                project_id=pid,
                revision=revision,
                width=width,
                height=height,
                samples=[sample],
                resource_snapshot=snapshot,
                runtime_payload_factory=payload_factory,
                server_thread_name="film-history-render-media",
            )
        except render.FilmRenderError as exc:
            if exc.code in {"RESOURCE_NOT_PINNED"}:
                raise _blocked(
                    "historical_resource_missing",
                    f"historical render blocked: {exc}",
                    snapshot_code="UNRECORDED_REFERENCE") from None
            raise

        png_bytes = captured["frame_pngs"].get(sample)
        if not isinstance(png_bytes, bytes) or not png_bytes:
            raise render.FilmRenderError(
                "FRAME_CAPTURE_FAILED",
                "historical renderer returned no frame for the requested time", 500)
        try:
            snapshot.validate_sources()
        except history_snapshot.HistoryRenderSnapshotError as exc:
            raise _blocked(
                "historical_snapshot_changed",
                f"historical snapshot changed during render: {exc.code}",
                snapshot_code=exc.code, ref=getattr(exc, "ref", None)) from None
        report = snapshot.report()
        active_objs = [
            clip for clip in clips
            if clip.get("tag") in render.VISUAL_CLIP_TAGS
            and float((clip.get("attrs") or {}).get("at", 0) or 0) <= sample
            < float(fd.clip_end(clip) or 0)
        ]
        active_clips = [
            {
                "clip_id": clip["id"],
                "kind": clip["tag"],
                "title": (((clip.get("attrs") or {}).get("title")) or None),
            }
            for clip in active_objs
        ]
        primary = active_objs[0] if len(active_objs) == 1 else None
        if clip_id is not None:
            target_id = clip_id.strip()
            primary = next(
                clip for clip in clips if clip["id"] == target_id)
            active_clips = [{
                "clip_id": primary["id"],
                "kind": primary["tag"],
                "title": (((primary.get("attrs") or {}).get("title")) or None),
            }]
        primary_info = {
            "clip_id": primary["id"] if primary is not None else None,
            "kind": primary["tag"] if primary is not None else None,
            "title": (((primary.get("attrs") or {}).get("title")) or None)
            if primary is not None else None,
        }
        return {
            "ok": True,
            "project_id": pid,
            "version_id": version_id,
            "revision": revision,
            "source": HISTORICAL_SOURCE,
            "provenance": HISTORICAL_SOURCE,
            "time": sample,
            "duration": duration,
            "png_bytes": png_bytes,
            "sha256": hashlib.sha256(png_bytes).hexdigest(),
            "resource_snapshot": report,
            "determinism_status": "PASS",
            "determinism_samples": captured["determinism_samples"],
            "sample_times": [sample],
            "active_clip_id": primary_info["clip_id"],
            "active_clip_kind": primary_info["kind"],
            "active_clip_title": primary_info["title"],
            "active_clips": active_clips,
        }
    finally:
        if snapshot is not None:
            try:
                snapshot.cleanup()
            except history_snapshot.HistoryRenderSnapshotError:
                pass
