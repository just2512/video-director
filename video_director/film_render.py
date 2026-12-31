"""Deterministic MP4 export from the authoritative film.html document.

This renderer never writes or reads CompositionIR. The browser runtime provides
per-frame visual composition; FFmpeg encodes those frames and mixes source audio
from the same stable clip IDs / source ranges.
"""
from __future__ import annotations

import base64
import errno
import hashlib
import json
from datetime import datetime, timezone
from io import BytesIO
import math
import mimetypes
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse
from PIL import Image, ImageChops, ImageStat

from video_director import config
from video_director import film_document as fd
from video_director.http_byte_range import UnsatisfiableByteRange, parse_byte_range
from video_director.film_resource_snapshot import ResourceSnapshotError, SceneResourceSnapshot
from video_director.storage_durability import fsync_directory, posix_atomic_replace, windows_atomic_replace

def _chromium_render_args() -> list[str]:
    """Return isolated Chromium flags; GPU disabling is opt-in for compositor A/B."""
    args = ["--no-sandbox", "--disable-dev-shm-usage"]
    if os.environ.get("VIDEO_DIRECTOR_DISABLE_GPU") == "1":
        args.append("--disable-gpu")
    return args


def _is_windows_platform() -> bool:
    return os.name == "nt"


def _windows_move_file(source: Path, destination: Path, flags: int) -> None:
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    move_file_ex = kernel32.MoveFileExW
    move_file_ex.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong]
    move_file_ex.restype = ctypes.c_int
    if not move_file_ex(str(source), str(destination), int(flags)):
        raise ctypes.WinError(ctypes.get_last_error())


def _atomic_replace(source: Path, destination: Path) -> None:
    """Use the shared POSIX fsync / Windows write-through atomic replacement."""
    if _is_windows_platform():
        windows_atomic_replace(source, destination)
        return
    if not posix_atomic_replace(source, destination):
        raise OSError("render artifact directory durability could not be confirmed")


def _durable_unlink(path: Path) -> None:
    """Remove a file; on Windows first durably rename it out of its public name."""
    path = Path(path)
    if not path.exists() and not path.is_symlink():
        return
    if not _is_windows_platform():
        path.unlink(missing_ok=True)
        _fsync_directory(path.parent)
        return
    tombstone = path.with_name(f".film-delete-{os.getpid()}-{time.time_ns()}.tmp")
    # If power is lost after this write-through rename, the public name is still
    # durably absent and startup cleanup can safely remove the hidden tombstone.
    _windows_move_file(path, tombstone, 0x00000008)
    tombstone.unlink(missing_ok=True)


def _fsync_file(path: Path) -> None:
    """Flush file contents before a journal can make them authoritative."""
    with Path(path).open("rb+") as handle:
        os.fsync(handle.fileno())


def _file_metadata(path: Path) -> dict:
    """Return stable size and SHA-256 metadata for a regular backup file."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise RuntimeError(f"render publication backup is missing or unsafe: {path.name}")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        before = os.fstat(handle.fileno())
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
        after = os.fstat(handle.fileno())
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
        raise RuntimeError(f"render publication backup changed while hashing: {path.name}")
    return {"size": after.st_size, "sha256": digest.hexdigest()}


def _validate_render_backup(path: Path, expected: object) -> None:
    if not isinstance(expected, dict):
        raise RuntimeError(f"render publication backup metadata is missing: {path.name}")
    size = expected.get("size")
    sha256 = expected.get("sha256")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise RuntimeError(f"render publication backup size is invalid: {path.name}")
    if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise RuntimeError(f"render publication backup hash is invalid: {path.name}")
    actual = _file_metadata(path)
    if actual["size"] != size or actual["sha256"] != sha256:
        raise RuntimeError(f"render publication backup integrity check failed: {path.name}")


def _fsync_directory(path: Path) -> None:
    """Persist directory-entry changes where the platform exposes directory fsync."""
    if not fsync_directory(path):
        raise OSError(f"directory fsync could not be confirmed: {path}")


FPS_DEFAULT = 30
MAX_RENDER_SECONDS = 600
MAX_RENDER_FRAMES = 18_000
MAX_STAGE_EDGE = 3840
LOOK_CELL_WIDTH = 640
LOOK_IMAGE_HEIGHT = 360
LOOK_LABEL_HEIGHT = 28
LOOK_CELL_HEIGHT = LOOK_IMAGE_HEIGHT + LOOK_LABEL_HEIGHT
LOOK_MAX_COLUMNS = 3
MAX_LOOK_SAMPLES = 24
VISUAL_CLIP_TAGS = frozenset({"video", "img", "iframe", "unmatched", "gap"})
_MEDIA_CHUNK = 64 * 1024
_RENDER_WORKDIR_RE = re.compile(r"^\.film-render-([0-9a-f]{64})-(\d+)-(\d+)\.work$")
_QC_TEMP_RE = re.compile(
    r"^\.film-(?P<kind>final|non-final)"
    r"(?:-range-(?P<start>\d+)-(?P<end>\d+))?"
    r"-(?P<revision>[0-9a-f]{64})\.json\.(?P<pid>\d+)\.(?P<ns>\d+)\.tmp$"
)
_DELETE_TEMP_RE = re.compile(r"^\.film-delete-(\d+)-(\d+)\.tmp$")


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _render_artifact_names(
    revision: str,
    artifact_kind: str,
    range_start_frame: int | None = None,
    range_end_frame: int | None = None,
) -> tuple[str, str]:
    if (range_start_frame is None) != (range_end_frame is None):
        raise ValueError("range_start_frame and range_end_frame must be paired")
    if range_start_frame is None:
        stem = f"film-{artifact_kind}-{revision}"
    else:
        stem = (
            f"film-{artifact_kind}-range-{int(range_start_frame)}-"
            f"{int(range_end_frame)}-{revision}"
        )
    return stem + ".mp4", stem + ".json"


def _validate_frame_range_values(
    range_start_frame: int | None,
    range_end_frame: int | None,
    *,
    timeline_frame_count: int,
) -> tuple[int, int] | None:
    """Validate the shared half-open frame range contract (None,None = full export)."""
    if range_start_frame is None and range_end_frame is None:
        return None
    if range_start_frame is None or range_end_frame is None:
        raise FilmRenderError(
            "INVALID_FRAME_RANGE",
            "range_start_frame 与 range_end_frame 必须同时提供，或同时省略。",
            422,
        )
    if not (_is_strict_int(range_start_frame) and _is_strict_int(range_end_frame)):
        raise FilmRenderError(
            "INVALID_FRAME_RANGE",
            "range_start_frame 与 range_end_frame 必须是整数帧号。",
            422,
        )
    if range_start_frame < 0 or range_end_frame <= range_start_frame:
        raise FilmRenderError(
            "INVALID_FRAME_RANGE",
            "帧区间无效：必须满足 0 <= range_start_frame < range_end_frame。",
            422,
        )
    if range_end_frame > timeline_frame_count:
        raise FilmRenderError(
            "INVALID_FRAME_RANGE",
            f"帧区间超出时间线：range_end_frame={range_end_frame}，"
            f"当前时间线共 {timeline_frame_count} 帧。",
            422,
        )
    return range_start_frame, range_end_frame


def _timeline_frame_count_from_doc(doc: dict, fps: int) -> tuple[float, int]:
    clips = [clip for track in doc.get("tracks", []) for clip in track.get("clips", [])]
    if not clips:
        raise FilmRenderError("EMPTY_FILM", "影片文档没有任何片段，无法导出。", 422)
    ends = []
    for clip in clips:
        duration = fd.clip_duration(clip)
        if duration is None:
            raise FilmRenderError(
                "SOURCE_RANGE_REQUIRED",
                f"片段 {clip.get('id', '')} 缺少明确源区间，无法计算帧范围。",
                422,
            )
        end = fd.clip_end(clip)
        if end is None:
            raise FilmRenderError(
                "SOURCE_RANGE_REQUIRED",
                f"片段 {clip.get('id', '')} 缺少明确结束时间，无法计算帧范围。",
                422,
            )
        ends.append(float(end))
    duration = max(ends)
    if not math.isfinite(duration) or duration <= 0 or duration > MAX_RENDER_SECONDS:
        raise FilmRenderError(
            "DURATION_LIMIT",
            f"影片时长必须大于 0 且不超过 {MAX_RENDER_SECONDS} 秒。",
            422,
        )
    return duration, int(math.ceil(duration * fps - 1e-8))


def validate_frame_range_for_document(
    doc: dict,
    fps: int,
    range_start_frame: int | None,
    range_end_frame: int | None,
) -> tuple[int, int] | None:
    """Shared preflight for workflow/worker/API layers using the same field names."""
    if range_start_frame is None and range_end_frame is None:
        return None
    _duration, frame_count = _timeline_frame_count_from_doc(doc, fps)
    return _validate_frame_range_values(
        range_start_frame,
        range_end_frame,
        timeline_frame_count=frame_count,
    )


def _process_identity(pid: int) -> str | None:
    """Return an OS process-start token; None means the PID no longer exists."""
    if pid <= 0:
        return None
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class FILETIME(ctypes.Structure):
                _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE, ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME)]
            kernel32.GetProcessTimes.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return None if ctypes.get_last_error() in {87, 1168} else "UNKNOWN"
            try:
                creation, exit_time, kernel_time, user_time = FILETIME(), FILETIME(), FILETIME(), FILETIME()
                if not kernel32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_time), ctypes.byref(kernel_time), ctypes.byref(user_time)):
                    return "UNKNOWN"
                ticks = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
                return f"windows:{ticks}"
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return "UNKNOWN"
    stat_path = Path(f"/proc/{int(pid)}/stat")
    if stat_path.exists():
        try:
            raw = stat_path.read_text(encoding="ascii")
            tail = raw[raw.rfind(")") + 1:].split()
            return "linux:" + tail[19]
        except Exception:
            return "UNKNOWN"
    if Path("/proc").is_dir():
        return None
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(int(pid))],
            capture_output=True,
            text=True,
            check=False,
            timeout=3,
        )
        value = result.stdout.strip()
        return "ps:" + value if result.returncode == 0 and value else None
    except Exception:
        return "UNKNOWN"


def _write_render_owner(workdir: Path, pid: int) -> None:
    identity = _process_identity(pid)
    if not isinstance(identity, str) or not identity or identity == "UNKNOWN":
        raise RuntimeError("cannot establish render owner process identity")
    marker = Path(workdir) / "owner.json"
    with marker.open("x", encoding="utf-8") as handle:
        json.dump({"schema_version": 1, "pid": int(pid), "identity": identity}, handle, separators=(",", ":"))
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    _fsync_directory(Path(workdir))


def _render_owner_is_alive(workdir: Path, pid: int) -> bool:
    marker = Path(workdir) / "owner.json"
    if not marker.exists() and not marker.is_symlink():
        # Backward compatibility for workdirs created before owner markers.
        return _render_process_is_alive(pid)
    if marker.is_symlink() or not marker.is_file():
        raise RuntimeError("render owner marker is missing or unsafe")
    owner = json.loads(marker.read_text(encoding="utf-8"))
    if (
        not isinstance(owner, dict)
        or isinstance(owner.get("schema_version"), bool)
        or not isinstance(owner.get("schema_version"), int)
        or owner.get("schema_version") != 1
        or isinstance(owner.get("pid"), bool)
        or not isinstance(owner.get("pid"), int)
        or owner.get("pid") != pid
        or not isinstance(owner.get("identity"), str)
        or not owner["identity"]
        or owner["identity"] == "UNKNOWN"
    ):
        raise RuntimeError("render owner marker is invalid")
    current = _process_identity(pid)
    if current == "UNKNOWN":
        return True
    return current is not None and current == owner["identity"]


def _render_process_is_alive(pid: int) -> bool:
    """Fail closed when process liveness cannot be established."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if handle:
                kernel32.CloseHandle(handle)
                return True
            return ctypes.get_last_error() not in {87, 1168}
        except Exception:
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return exc.errno != errno.ESRCH
    return True


def _write_publish_journal(temp_root: Path, payload: dict) -> Path:
    journal = temp_root / "publish-transaction.json"
    temporary = temp_root / f".publish-transaction.{os.getpid()}.{time.time_ns()}.tmp"
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        _atomic_replace(temporary, journal)
        _fsync_directory(temp_root)
    finally:
        temporary.unlink(missing_ok=True)
    return journal


def _restore_render_backup(backup: Path, destination: Path, temporary: Path) -> None:
    """Restore through an atomic sibling replace; safe to retry after a crash."""
    if not backup.is_file() or backup.is_symlink():
        raise RuntimeError(f"render publication backup is missing: {backup.name}")
    shutil.copy2(backup, temporary)
    _fsync_file(temporary)
    _atomic_replace(temporary, destination)
    _fsync_directory(destination.parent)


def _recover_render_publication(project_root: Path, workdir: Path, revision: str, pid: int) -> None:
    journal = workdir / "publish-transaction.json"
    if journal.is_symlink() or not journal.is_file():
        raise RuntimeError("render publication journal is missing or unsafe")
    payload = json.loads(journal.read_text(encoding="utf-8"))
    schema_version = payload.get("schema_version") if isinstance(payload, dict) else None
    if (
        not isinstance(payload, dict)
        or isinstance(schema_version, bool)
        or not isinstance(schema_version, int)
        or schema_version not in {1, 2, 3, 4}
        or not isinstance(revision, str)
        or not re.fullmatch(r"[0-9a-f]{64}", revision)
        or payload.get("revision") != revision
        or not isinstance(payload.get("had_output"), bool)
        or not isinstance(payload.get("had_report"), bool)
    ):
        raise RuntimeError("render publication journal is invalid")
    artifact_kind = "final"
    output_name = f"film-final-{revision}.mp4"
    report_name = f"film-final-{revision}.json"
    if schema_version == 3:
        artifact_kind = payload.get("artifact_kind")
        expected_output_name = f"film-non-final-{revision}.mp4" if artifact_kind == "non-final" else None
        expected_report_name = f"film-non-final-{revision}.json" if artifact_kind == "non-final" else None
        if (
            expected_output_name is None
            or payload.get("output_name") != expected_output_name
            or payload.get("report_name") != expected_report_name
        ):
            raise RuntimeError("render publication journal artifact kind or names are invalid")
        output_name, report_name = expected_output_name, expected_report_name
    elif schema_version == 4:
        artifact_kind = payload.get("artifact_kind")
        range_start_frame = payload.get("range_start_frame")
        range_end_frame = payload.get("range_end_frame")
        if (
            artifact_kind not in {"final", "non-final"}
            or not _is_strict_int(range_start_frame)
            or not _is_strict_int(range_end_frame)
            or range_start_frame < 0
            or range_end_frame <= range_start_frame
        ):
            raise RuntimeError("render publication journal artifact kind or names are invalid")
        expected_output_name, expected_report_name = _render_artifact_names(
            revision, artifact_kind, range_start_frame, range_end_frame
        )
        if (
            payload.get("output_name") != expected_output_name
            or payload.get("report_name") != expected_report_name
        ):
            raise RuntimeError("render publication journal artifact kind or names are invalid")
        output_name, report_name = expected_output_name, expected_report_name
    qc_temp_name = payload.get("qc_temp_name")
    # v1/v2 are historical final-only journals. v3 records an allowlisted
    # artifact kind and exact names; v4 records a bounded range namespace.
    if schema_version == 1 and qc_temp_name in (None, ""):
        qc_temp_name = None
    else:
        qc_temp_match = _QC_TEMP_RE.fullmatch(qc_temp_name) if isinstance(qc_temp_name, str) else None
        if (
            qc_temp_match is None
            or Path(qc_temp_name).name != qc_temp_name
            or qc_temp_match.group("revision") != revision
            or int(qc_temp_match.group("pid")) != pid
            or not qc_temp_name.startswith(f".{report_name}.")
        ):
            raise RuntimeError("render publication journal QC temporary path is invalid")
    phase = payload.get("phase")
    output = project_root / "render" / output_name
    report = project_root / "qc" / report_name
    for parent in (output.parent, report.parent):
        if not _cleanup_is_real_entry(parent, directory=True):
            raise RuntimeError(f"render artifact directory is missing or unsafe: {parent.name}")
    for artifact in (output, report):
        if (_cleanup_entry_stat(artifact) is not None
                and not _cleanup_is_real_entry(artifact, directory=False)):
            raise RuntimeError("render artifact target is a symlink")

    if phase == "prepared":
        # Validate every required backup before changing either published artifact.
        if payload["schema_version"] >= 2:
            if payload["had_output"]:
                _validate_render_backup(workdir / "previous-output.mp4", payload.get("output_backup"))
            if payload["had_report"]:
                _validate_render_backup(workdir / "previous-qc.json", payload.get("report_backup"))
        if payload["had_output"]:
            _restore_render_backup(
                workdir / "previous-output.mp4", output, workdir / "restore-output.tmp"
            )
        else:
            _durable_unlink(output)
        if payload["had_report"]:
            _restore_render_backup(
                workdir / "previous-qc.json", report, workdir / "restore-qc.tmp"
            )
        else:
            _durable_unlink(report)
    elif phase != "committed":
        raise RuntimeError("render publication journal has an unknown phase")

    if qc_temp_name is not None:
        qc_temp = project_root / "qc" / qc_temp_name
        if (_cleanup_entry_stat(qc_temp) is not None
                and not _cleanup_is_real_entry(qc_temp, directory=False)):
            raise RuntimeError("render QC temporary path is a symlink")
        qc_temp.unlink(missing_ok=True)


def _cleanup_entry_stat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except OSError:
        return None


def _cleanup_is_real_entry(path: Path, *, directory: bool) -> bool:
    """Accept only a real local dir/file; reject symlinks, junctions and reparse points."""
    info = _cleanup_entry_stat(path)
    if info is None or _is_reparse_stat(info):
        return False
    return stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)


def cleanup_orphaned_render_artifacts(storage_root: Path | None = None) -> dict:
    """Recover interrupted MP4/QC publication and remove dead render workdirs.

    Run once during server startup, before accepting new work. Live owner PIDs
    are skipped. Invalid transactions remain on disk for manual inspection.
    """
    root = Path(storage_root) if storage_root is not None else config.composer_storage_root()
    summary = {
        "workdirs_removed": 0,
        "transactions_recovered": 0,
        "qc_temps_removed": 0,
        "errors": [],
    }
    if not _cleanup_is_real_entry(root, directory=True):
        return summary

    for project_root in sorted(root.iterdir(), key=lambda item: item.name):
        if not _cleanup_is_real_entry(project_root, directory=True):
            continue
        try:
            fd.validate_project_id(project_root.name)
        except Exception:
            continue

        try:
            with fd.project_lock(project_root.name):
                render_dir = project_root / "render"
                if _cleanup_is_real_entry(render_dir, directory=True):
                    for workdir in sorted(render_dir.iterdir(), key=lambda item: item.name):
                        match = _RENDER_WORKDIR_RE.fullmatch(workdir.name)
                        if not match or not _cleanup_is_real_entry(workdir, directory=True):
                            continue
                        revision, raw_pid, _created_ns = match.groups()
                        pid = int(raw_pid)
                        if _render_owner_is_alive(workdir, pid):
                            continue
                        try:
                            journal = workdir / "publish-transaction.json"
                            journal_info = _cleanup_entry_stat(journal)
                            if journal_info is not None:
                                if _is_reparse_stat(journal_info) or not stat.S_ISREG(journal_info.st_mode):
                                    raise RuntimeError("render publication journal is missing or unsafe")
                                _recover_render_publication(project_root, workdir, revision, pid)
                                state = json.loads(journal.read_text(encoding="utf-8"))
                                if state.get("phase") == "prepared":
                                    summary["transactions_recovered"] += 1
                            shutil.rmtree(workdir)
                            summary["workdirs_removed"] += 1
                        except Exception as exc:
                            summary["errors"].append(
                                f"{project_root.name}/{workdir.name}: {type(exc).__name__}: {str(exc)[:240]}"
                            )

                qc_dir = project_root / "qc"
                if _cleanup_is_real_entry(qc_dir, directory=True):
                    for temporary in sorted(qc_dir.iterdir(), key=lambda item: item.name):
                        match = _QC_TEMP_RE.fullmatch(temporary.name)
                        if not match or not _cleanup_is_real_entry(temporary, directory=False):
                            continue
                        if _render_process_is_alive(int(match.group("pid"))):
                            continue
                        try:
                            temporary.unlink()
                            summary["qc_temps_removed"] += 1
                        except OSError as exc:
                            summary["errors"].append(
                                f"{project_root.name}/{temporary.name}: {type(exc).__name__}: {str(exc)[:240]}"
                            )

                for cleanup_dir in (render_dir, qc_dir):
                    if not _cleanup_is_real_entry(cleanup_dir, directory=True):
                        continue
                    for tombstone in sorted(cleanup_dir.iterdir(), key=lambda item: item.name):
                        tombstone_match = _DELETE_TEMP_RE.fullmatch(tombstone.name)
                        if not tombstone_match or not _cleanup_is_real_entry(tombstone, directory=False):
                            continue
                        if _render_process_is_alive(int(tombstone_match.group(1))):
                            continue
                        try:
                            tombstone.unlink()
                            summary.setdefault("delete_tombstones_removed", 0)
                            summary["delete_tombstones_removed"] += 1
                        except OSError as exc:
                            summary["errors"].append(
                                f"{project_root.name}/{tombstone.name}: {type(exc).__name__}: {str(exc)[:240]}"
                            )

        except Exception as exc:
            summary["errors"].append(
                f"{project_root.name}: {type(exc).__name__}: {str(exc)[:240]}"
            )
    return summary


class FilmRenderError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        status: int = 422,
        details: dict | None = None,
    ):
        self.code, self.status = code, status
        self.details = dict(details or {})
        super().__init__(message)


_FRAME_CAPTURE_TELEMETRY_PREFIX = "MEDIA_FRAME_CAPTURE_TELEMETRY="
_FRAME_CAPTURE_TELEMETRY_MAX_CHARS = 2000
_FRAME_CAPTURE_TELEMETRY_MAX_RECORDS = 8


def _sanitize_frame_capture_telemetry(payload: object) -> dict | None:
    """Keep only bounded scalar diagnostics; never retain arbitrary console data."""
    if not isinstance(payload, dict):
        return None
    safe: dict = {}
    clip_id = payload.get("clipId")
    if isinstance(clip_id, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", clip_id):
        safe["clipId"] = clip_id
    for key in (
        "readyState", "videoWidth", "videoHeight", "currentTime", "duration",
        "networkState", "lastPresentedFrames", "lastPresentedMediaTime",
        "frame", "time", "performanceNowMs",
    ):
        value = payload.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            safe[key] = value
    for key in ("ended", "paused", "seeking", "telemetryTruncated"):
        value = payload.get(key)
        if isinstance(value, bool):
            safe[key] = value
    media_error = payload.get("mediaError")
    if isinstance(media_error, dict):
        code = media_error.get("code")
        if isinstance(code, int) and not isinstance(code, bool) and 0 <= code <= 5:
            safe["mediaError"] = {"code": code}
    frame = safe.get("frame")
    if isinstance(frame, bool) or not isinstance(frame, int) or frame < 0:
        return None
    return safe


class _FrameCaptureTelemetryBuffer:
    """Capture only current-frame runtime telemetry from Playwright console events."""

    def __init__(self) -> None:
        self.active_frame: int | None = None
        self._records: list[dict] = []

    def begin_frame(self, frame_number: int) -> None:
        self.active_frame = frame_number
        self._records = []

    def on_console(self, message) -> None:
        try:
            text = message.text
        except Exception:
            return
        if self.active_frame is None or not isinstance(text, str):
            return
        if not text.startswith(_FRAME_CAPTURE_TELEMETRY_PREFIX):
            return
        serialized = text[len(_FRAME_CAPTURE_TELEMETRY_PREFIX):]
        if not serialized or len(serialized) > _FRAME_CAPTURE_TELEMETRY_MAX_CHARS:
            return
        try:
            payload = json.loads(serialized)
        except (TypeError, ValueError):
            return
        safe = _sanitize_frame_capture_telemetry(payload)
        if safe is None or safe.get("frame") != self.active_frame:
            return
        if len(self._records) < _FRAME_CAPTURE_TELEMETRY_MAX_RECORDS:
            self._records.append(safe)

    def for_frame(self, frame_number: int) -> list[dict]:
        if self.active_frame != frame_number:
            return []
        return [dict(record) for record in self._records]


_MEDIA_FRAME_TIMEOUT_TELEMETRY_PREFIX = "MEDIA_FRAME_TIMEOUT_TELEMETRY="
_MEDIA_FRAME_TIMEOUT_TELEMETRY_KIND = "MEDIA_FRAME_TIMEOUT_TELEMETRY"
_MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_JSON_CHARS = 16_384
_MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_OUTPUT_CHARS = 16_384
_MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_RANGES = 8
_MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_CALLBACKS = 12
_MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_EVENTS = 24
_MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_MARKERS = 12
_MEDIA_TIMEOUT_MAX_SECONDS = 10_000_000.0
_MEDIA_TIMEOUT_MAX_MS = 100_000_000.0
_MEDIA_TIMEOUT_MAX_COUNT = 1_000_000_000
_MEDIA_TIMEOUT_MAX_DIMENSION = 100_000
_MEDIA_TIMEOUT_MAX_FPS = 1_000.0
_MEDIA_TIMEOUT_MAX_PLAYBACK_RATE = 100.0
_MEDIA_TIMEOUT_MAX_TOLERANCE = 10.0
_MEDIA_TIMEOUT_MAX_PROCESSING = 100_000.0
_MEDIA_TIMEOUT_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,120}")
_MEDIA_TIMEOUT_TOKEN_RE = re.compile(r"[A-Za-z0-9_.-]{1,60}")
_MEDIA_TIMEOUT_VISIBILITY_STATES = frozenset(
    {"visible", "hidden", "prerender", "unknown"})


def _timeout_number(value, low: float, high: float, *,
                    integer: bool = False, nullable: bool = False):
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("telemetry number")
    if not math.isfinite(value) or value < low or value > high:
        raise ValueError("telemetry number range")
    if integer:
        if isinstance(value, float) and not value.is_integer():
            raise ValueError("telemetry integer")
        return int(value)
    return value


def _timeout_bool(value) -> bool:
    if not isinstance(value, bool):
        raise TypeError("telemetry bool")
    return value


def _timeout_dict(value) -> dict:
    if not isinstance(value, dict):
        raise TypeError("telemetry object")
    return value


def _timeout_list(value) -> list:
    if not isinstance(value, list):
        raise TypeError("telemetry array")
    return value


def _timeout_token(value, *, pattern: re.Pattern = _MEDIA_TIMEOUT_TOKEN_RE):
    if not isinstance(value, str):
        raise TypeError("telemetry string")
    if not pattern.fullmatch(value):
        return None
    return value


def _sanitize_timeout_clip(section: object) -> dict:
    source = _timeout_dict(section)
    safe: dict = {}
    if "id" in source:
        clip_id = _timeout_token(source["id"], pattern=_MEDIA_TIMEOUT_ID_RE)
        if clip_id is not None:
            safe["id"] = clip_id
    if "tag" in source:
        tag = _timeout_token(source["tag"])
        if tag is not None:
            safe["tag"] = tag
    for key, low, high in (
        ("at", 0.0, _MEDIA_TIMEOUT_MAX_SECONDS),
        ("end", 0.0, _MEDIA_TIMEOUT_MAX_SECONDS),
        ("sourceFps", 0.0, _MEDIA_TIMEOUT_MAX_FPS),
    ):
        if key in source:
            safe[key] = _timeout_number(source[key], low, high, nullable=True)
    return safe


def _sanitize_timeout_request(section: object) -> dict:
    source = _timeout_dict(section)
    if "frameNumber" not in source:
        raise ValueError("telemetry frame number required")
    safe: dict = {
        "frameNumber": _timeout_number(
            source["frameNumber"], 0, _MEDIA_TIMEOUT_MAX_COUNT, integer=True),
    }
    for key, low, high, integer in (
        ("timelineTime", 0.0, _MEDIA_TIMEOUT_MAX_SECONDS, False),
        ("desiredMediaTime", 0.0, _MEDIA_TIMEOUT_MAX_SECONDS, False),
        ("timeTolerance", 0.0, _MEDIA_TIMEOUT_MAX_TOLERANCE, False),
        ("baselinePresentedFrames", 0, _MEDIA_TIMEOUT_MAX_COUNT, True),
        ("baselineMediaTime", 0.0, _MEDIA_TIMEOUT_MAX_SECONDS, False),
    ):
        if key in source:
            safe[key] = _timeout_number(
                source[key], low, high, integer=integer, nullable=True)
    return safe


def _sanitize_timeout_video(section: object) -> dict:
    source = _timeout_dict(section)
    safe: dict = {}
    for key, low, high in (
        ("currentTime", 0.0, _MEDIA_TIMEOUT_MAX_SECONDS),
        ("duration", 0.0, _MEDIA_TIMEOUT_MAX_SECONDS),
        ("playbackRate", 0.0, _MEDIA_TIMEOUT_MAX_PLAYBACK_RATE),
    ):
        if key in source:
            safe[key] = _timeout_number(source[key], low, high, nullable=True)
    for key, low, high in (
        ("readyState", 0, 4),
        ("networkState", 0, 3),
        ("videoWidth", 0, _MEDIA_TIMEOUT_MAX_DIMENSION),
        ("videoHeight", 0, _MEDIA_TIMEOUT_MAX_DIMENSION),
    ):
        if key in source:
            safe[key] = _timeout_number(
                source[key], low, high, integer=True, nullable=True)
    for key in ("seeking", "paused", "ended", "muted"):
        if key in source:
            safe[key] = _timeout_bool(source[key])
    if "mediaError" in source:
        media_error = source["mediaError"]
        if media_error is None:
            safe["mediaError"] = None
        else:
            media_error = _timeout_dict(media_error)
            if "code" in media_error:
                code = _timeout_number(
                    media_error["code"], 0, 5, integer=True, nullable=True)
                safe["mediaError"] = {"code": code}
            else:
                safe["mediaError"] = {}
    return safe


def _sanitize_timeout_ranges(section: object) -> dict:
    source = _timeout_dict(section)
    safe: dict = {}
    for name in ("buffered", "seekable", "played"):
        if name not in source:
            continue
        items = _timeout_list(source[name])
        entries: list[dict] = []
        for item in items[:_MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_RANGES]:
            item = _timeout_dict(item)
            entry: dict = {}
            for key in ("start", "end"):
                if key in item:
                    entry[key] = _timeout_number(
                        item[key], 0.0, _MEDIA_TIMEOUT_MAX_SECONDS, nullable=True)
            entries.append(entry)
        safe[name] = entries
    return safe


def _sanitize_timeout_quality(section: object):
    if section is None:
        return None
    source = _timeout_dict(section)
    safe: dict = {}
    for key in ("totalVideoFrames", "droppedVideoFrames", "corruptedVideoFrames"):
        if key in source:
            safe[key] = _timeout_number(
                source[key], 0, _MEDIA_TIMEOUT_MAX_COUNT, integer=True, nullable=True)
    return safe


def _sanitize_timeout_page(section: object) -> dict:
    source = _timeout_dict(section)
    safe: dict = {}
    if "visibilityState" in source:
        state = source["visibilityState"]
        if not isinstance(state, str):
            raise TypeError("telemetry visibility state")
        if state in _MEDIA_TIMEOUT_VISIBILITY_STATES:
            safe["visibilityState"] = state
    return safe


def _sanitize_timeout_callbacks(items: list) -> list[dict]:
    safe: list[dict] = []
    for item in items[-_MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_CALLBACKS:]:
        item = _timeout_dict(item)
        entry: dict = {}
        for key, low, high, integer in (
            ("atMs", 0.0, _MEDIA_TIMEOUT_MAX_MS, False),
            ("callbackNow", 0.0, _MEDIA_TIMEOUT_MAX_MS, False),
            ("expectedDisplayTime", 0.0, _MEDIA_TIMEOUT_MAX_MS, False),
            ("mediaTime", 0.0, _MEDIA_TIMEOUT_MAX_SECONDS, False),
            ("presentedFrames", 0, _MEDIA_TIMEOUT_MAX_COUNT, True),
            ("width", 0, _MEDIA_TIMEOUT_MAX_DIMENSION, True),
            ("height", 0, _MEDIA_TIMEOUT_MAX_DIMENSION, True),
            ("processingDuration", 0.0, _MEDIA_TIMEOUT_MAX_PROCESSING, False),
        ):
            if key in item:
                entry[key] = _timeout_number(
                    item[key], low, high, integer=integer, nullable=True)
        safe.append(entry)
    return safe


def _sanitize_timeout_events(items: list) -> list[dict]:
    safe: list[dict] = []
    for item in items[-_MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_EVENTS:]:
        item = _timeout_dict(item)
        entry: dict = {}
        if "type" in item:
            event_type = _timeout_token(item["type"])
            if event_type is None:
                continue
            entry["type"] = event_type
        for key, low, high, integer in (
            ("atMs", 0.0, _MEDIA_TIMEOUT_MAX_MS, False),
            ("currentTime", 0.0, _MEDIA_TIMEOUT_MAX_SECONDS, False),
            ("readyState", -1, 4, True),
            ("networkState", -1, 3, True),
            ("mediaErrorCode", 0, 5, True),
        ):
            if key in item:
                entry[key] = _timeout_number(
                    item[key], low, high, integer=integer, nullable=True)
        if "seeking" in item:
            entry["seeking"] = _timeout_bool(item["seeking"])
        safe.append(entry)
    return safe


def _sanitize_timeout_markers(items: list) -> list[dict]:
    safe: list[dict] = []
    for item in items[-_MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_MARKERS:]:
        item = _timeout_dict(item)
        entry: dict = {}
        if "name" in item:
            name = _timeout_token(item["name"])
            if name is None:
                continue
            entry["name"] = name
        for key, low, high, integer in (
            ("atMs", 0.0, _MEDIA_TIMEOUT_MAX_MS, False),
            ("currentTime", 0.0, _MEDIA_TIMEOUT_MAX_SECONDS, False),
            ("readyState", -1, 4, True),
            ("networkState", -1, 3, True),
        ):
            if key in item:
                entry[key] = _timeout_number(
                    item[key], low, high, integer=integer, nullable=True)
        if "seeking" in item:
            entry["seeking"] = _timeout_bool(item["seeking"])
        safe.append(entry)
    return safe


def _sanitize_timeout_wait(section: object) -> dict:
    source = _timeout_dict(section)
    safe: dict = {}
    if "elapsedMs" in source:
        safe["elapsedMs"] = _timeout_number(
            source["elapsedMs"], 0.0, _MEDIA_TIMEOUT_MAX_MS, nullable=True)
    if "callbackCount" in source:
        safe["callbackCount"] = _timeout_number(
            source["callbackCount"], 0, _MEDIA_TIMEOUT_MAX_COUNT,
            integer=True, nullable=True)
    if "callbackPending" in source:
        safe["callbackPending"] = _timeout_bool(source["callbackPending"])
    if "callbacks" in source:
        safe["callbacks"] = _sanitize_timeout_callbacks(
            _timeout_list(source["callbacks"]))
    if "events" in source:
        safe["events"] = _sanitize_timeout_events(
            _timeout_list(source["events"]))
    if "markers" in source:
        safe["markers"] = _sanitize_timeout_markers(
            _timeout_list(source["markers"]))
    return safe


def _sanitize_media_frame_timeout_telemetry(
    payload: object, expected_frame: int,
) -> dict | None:
    """Return a bounded allowlisted timeout diagnostic or None when invalid."""
    if not isinstance(payload, dict):
        return None
    if (isinstance(expected_frame, bool) or not isinstance(expected_frame, int)
            or expected_frame < 0):
        return None
    if payload.get("kind") != _MEDIA_FRAME_TIMEOUT_TELEMETRY_KIND:
        return None
    try:
        safe: dict = {"kind": _MEDIA_FRAME_TIMEOUT_TELEMETRY_KIND}
        if "clip" in payload:
            safe["clip"] = _sanitize_timeout_clip(payload["clip"])
        safe["request"] = _sanitize_timeout_request(payload["request"])
        if "video" in payload:
            safe["video"] = _sanitize_timeout_video(payload["video"])
        if "ranges" in payload:
            safe["ranges"] = _sanitize_timeout_ranges(payload["ranges"])
        if "playbackQuality" in payload:
            safe["playbackQuality"] = _sanitize_timeout_quality(
                payload["playbackQuality"])
        if "page" in payload:
            safe["page"] = _sanitize_timeout_page(payload["page"])
        if "wait" in payload:
            safe["wait"] = _sanitize_timeout_wait(payload["wait"])
        if safe["request"].get("frameNumber") != expected_frame:
            return None
        encoded = json.dumps(
            safe, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError, KeyError):
        return None
    if len(encoded) > _MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_OUTPUT_CHARS:
        return None
    return safe


def _reject_media_timeout_json_constant(value: str):
    raise ValueError(f"unsupported JSON constant: {value}")


def _extract_media_frame_timeout_telemetry(
    text: object, expected_frame: int,
) -> tuple[object, dict | None]:
    """Strip and sanitize a trailing timeout telemetry payload from frame_error."""
    if not isinstance(text, str):
        return text, None
    start = len(text)
    index = -1
    while True:
        candidate = text.rfind(
            _MEDIA_FRAME_TIMEOUT_TELEMETRY_PREFIX, 0, start)
        if candidate < 0:
            return text, None
        if candidate == 0 or not (
                text[candidate - 1].isalnum() or text[candidate - 1] == "_"):
            index = candidate
            break
        start = candidate
    serialized = text[
        index + len(_MEDIA_FRAME_TIMEOUT_TELEMETRY_PREFIX):].strip()
    brief = text[:index].rstrip()
    brief = re.sub(r"[；;,\s]+$", "", brief)
    if not brief:
        brief = "视频帧等待超时"
    if not serialized or len(serialized) > _MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_JSON_CHARS:
        return brief, None
    try:
        payload = json.loads(
            serialized,
            parse_constant=_reject_media_timeout_json_constant,
        )
    except (TypeError, ValueError):
        return brief, None
    safe = _sanitize_media_frame_timeout_telemetry(payload, expected_frame)
    if safe is None:
        return brief, None
    return brief, safe


def _frame_capture_error(
    code: str, message: str, status: int,
    telemetry: _FrameCaptureTelemetryBuffer, frame_number: int,
) -> FilmRenderError:
    brief_message, timeout_telemetry = _extract_media_frame_timeout_telemetry(
        message, frame_number)
    error = FilmRenderError(code, brief_message, status)
    if timeout_telemetry is not None:
        error.media_frame_timeout_telemetry = timeout_telemetry
    records = telemetry.for_frame(frame_number)
    if records:
        error.frame_capture_telemetry = records
    return error


def _wait_for_render_frame(page, frame_number: int, telemetry: _FrameCaptureTelemetryBuffer) -> None:
    """Wait for the iframe acknowledgement without discarding telemetry on timeout."""
    try:
        page.wait_for_function(
            "(frame) => window.__lastFrameReady === frame",
            arg=frame_number,
            timeout=20000,
        )
    except Exception as exc:
        # The iframe may emit the failure diagnostic but fail to deliver its
        # acknowledgement. Preserve the existing render error contract while
        # retaining those diagnostics instead of losing them in Playwright's
        # generic timeout wrapper.
        if telemetry.for_frame(frame_number):
            raise _frame_capture_error(
                "FILM_RENDER_FAILED",
                f"影片渲染失败：{exc}",
                500,
                telemetry,
                frame_number,
            ) from exc
        raise


def _fmt(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".") or "0"


def _install_offline_network_policy(page, base_url: str) -> list[str]:
    """Block and report every request escaping the project-scoped render server."""
    base = urlparse(base_url)
    blocked: list[str] = []

    def guard(route):
        requested = urlparse(route.request.url)
        if requested.scheme in {"data", "blob", "about"}:
            route.continue_()
            return
        if (requested.scheme == base.scheme and requested.hostname == base.hostname
                and requested.port == base.port):
            route.continue_()
            return
        blocked.append(route.request.url[:1000])
        route.abort()

    page.route("**/*", guard)
    return blocked


def _raise_for_external_scene_resources(blocked: list[str]) -> None:
    if blocked:
        examples = "\n".join("- " + url for url in blocked[:8])
        extra = "" if len(blocked) <= 8 else f"\n另有 {len(blocked) - 8} 个外部请求。"
        raise FilmRenderError(
            "EXTERNAL_SCENE_RESOURCE",
            "离线逐帧渲染拒绝访问工程以外的网络资源；请将字体、图片、脚本和样式放入工程并使用相对路径：\n"
            + examples + extra,
            422,
        )


def _install_scene_resource_failure_monitor(page, base_url: str) -> list[str]:
    """Record missing project-local media (including CSS background assets and fonts)."""
    base = urlparse(base_url)
    failures: list[str] = []
    seen: set[str] = set()

    def record(url: str, detail: str) -> None:
        if url in seen:
            return
        seen.add(url)
        failures.append((detail + ": " + url)[:1200])

    def is_local_asset_url(value: str, resource_type: str = "") -> bool:
        item = urlparse(value)
        if not (
            item.scheme == base.scheme
            and item.hostname == base.hostname
            and item.port == base.port
        ):
            return False
        if item.path == "/favicon.ico":
            return False
        if item.path == "/media":
            return True
        return resource_type in {
            "stylesheet", "font", "image", "media", "script", "fetch", "xhr",
        } or Path(item.path).suffix.lower() in {
            ".css", ".js", ".mjs", ".png", ".jpg", ".jpeg", ".webp", ".gif",
            ".svg", ".avif", ".bmp", ".woff", ".woff2", ".ttf", ".otf",
            ".mp4", ".webm", ".mov", ".mp3", ".wav", ".ogg", ".json",
        }

    def on_response(response) -> None:
        try:
            resource_type = response.request.resource_type
        except Exception:
            resource_type = ""
        if is_local_asset_url(response.url, resource_type) and int(response.status) >= 400:
            record(response.url, "项目资源 HTTP " + str(response.status))

    def on_request_failed(request) -> None:
        try:
            resource_type = request.resource_type
        except Exception:
            resource_type = ""
        # 浏览器在 seek / 重初始化时主动取消在途媒体请求（net::ERR_ABORTED）是正常
        # 行为，不是资源缺失或加载失败；否则逐帧渲染多轨道视频会被误判为致命资源失败。
        fail_reason = ""
        try:
            fail_reason = str(getattr(request, "failure", None) or "")
        except Exception:
            pass
        if "ERR_ABORTED" in fail_reason:
            return
        if is_local_asset_url(request.url, resource_type):
            record(request.url, "项目资源请求失败")

    page.on("response", on_response)
    page.on("requestfailed", on_request_failed)
    return failures


def _raise_for_scene_resource_failures(failures: list[str]) -> None:
    if failures:
        examples = "\n".join("- " + item for item in failures[:8])
        extra = "" if len(failures) <= 8 else f"\n另有 {len(failures) - 8} 个项目资源请求失败。"
        raise FilmRenderError(
            "SCENE_RESOURCE_FAILED",
            "HTML 场景引用了缺失或无法加载的项目资源；为防止空白画面被误认为成功，已拒绝渲染：\n"
            + examples + extra,
            422,
        )


def _style_blocks(head_html: str) -> str:
    """Keep only local, passive CSS from the film document head.

    External fetches, imports and CSS URL functions are denied for offline,
    repeatable exports. Runtime media elements keep their stable clip IDs.
    """
    styles = re.findall(r"<style\b[^>]*>(.*?)</style\s*>", head_html or "", re.I | re.S)
    result = "\n".join(styles)
    if re.search(r"@import\b|url\s*\(|https?://|file:|javascript:|expression\s*\(|-moz-binding", result, re.I):
        raise FilmRenderError(
            "UNSAFE_FILM_STYLE",
            "film.html 的 head CSS 含外部资源或可执行 CSS；为避免联网/非确定性渲染，已拒绝导出。",
            422,
        )
    return result


def _host_html() -> bytes:
    return b"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#000}#runtime{position:absolute;inset:0;width:100%;height:100%;border:0;display:block}</style>
</head><body><iframe id="runtime" title="film runtime" src="/static/film-runtime.html"></iframe>
<script>
window.__runtimeReady=false;window.__runtimeRev='';window.__lastFrameReady=null;window.__frameError=null;
window.addEventListener('message',function(event){
  var frame=document.getElementById('runtime');
  if(!frame||event.source!==frame.contentWindow||event.origin!==window.location.origin)return;
  var m=event.data||{};
  if(m.type==='film-runtime:ready'){window.__runtimeReady=true;if(m.rev)window.__runtimeRev=m.rev;}
  if(m.type==='film-runtime:loaded'){window.__runtimeRev=m.rev||'';}
  if(m.type==='film-runtime:frame-ready'){window.__lastFrameReady=m.frame;window.__frameError=m.error||null;}
});
</script></body></html>"""


class _RenderHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address, project_id: str, resource_snapshot=None):
        self.project_id = fd.validate_project_id(project_id)
        self.resource_snapshot = resource_snapshot
        super().__init__(server_address, _RenderHTTPHandler)


class _RenderHTTPHandler(BaseHTTPRequestHandler):
    server: _RenderHTTPServer

    def log_message(self, _format, *_args):
        return

    def _send_error(self, status: int, message: str):
        body = message.encode("utf-8", errors="replace")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except OSError:
                pass

    def do_HEAD(self):
        # Reuse GET status and headers; do_GET suppresses the representation body
        # while self.command remains HEAD.
        self.do_GET()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/host":
            body = _host_html()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            return

        if parsed.path in {"/static/film-runtime.html", "/static/js/film-runtime.js"}:
            rel = parsed.path.removeprefix("/static/")
            target = (Path(__file__).resolve().parent.parent / "webui" / "static" / rel).resolve()
            static_root = (Path(__file__).resolve().parent.parent / "webui" / "static").resolve()
            try:
                target.relative_to(static_root)
            except ValueError:
                self._send_error(403, "static path denied")
                return
            if not target.is_file():
                self._send_error(404, "runtime resource missing")
                return
            body = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(str(target))[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            return

        if parsed.path != "/media":
            self._send_error(404, "not found")
            return

        qs = parse_qs(parsed.query)
        project_id = (qs.get("project_id", [""])[0] or "").strip()
        if project_id != self.server.project_id:
            self._send_error(403, "project mismatch")
            return
        src = qs.get("src", [""])[0]
        try:
            if self.server.resource_snapshot is not None:
                media_path = self.server.resource_snapshot.path_for(src)
                if media_path is None:
                    self._send_error(404, "resource was not included in the immutable render snapshot")
                    return
            else:
                media_path = fd.media_path_for_src(project_id, src)
        except fd.FilmError as exc:
            self._send_error(exc.status, str(exc))
            return
        except Exception:
            self._send_error(400, "invalid media source")
            return
        # Serve frame-driven HTML scenes through the same local asset boundary as
        # Studio preview. Inject the deterministic frame(t) bridge before authored
        # scripts and resolve scene-relative resources to this project-scoped route.
        if media_path.suffix.lower() in {".html", ".htm"}:
            from video_director.film_scene_runtime import inject_scene_runtime
            try:
                source = media_path.read_text(encoding="utf-8")
            except UnicodeDecodeError as exc:
                self._send_error(422, "HTML 镜头必须使用 UTF-8 编码。")
                return
            body = inject_scene_runtime(source, project_id, src, "/media").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                if self.command != "HEAD":
                    self.wfile.write(body)
            except OSError:
                pass
            return
        if media_path.suffix.lower() == ".css":
            from video_director.film_scene_runtime import inject_scene_css
            try:
                source = media_path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                self._send_error(422, "CSS 镜头资源必须使用 UTF-8 编码。")
                return
            body = inject_scene_css(source, project_id, src, "/media").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/css; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                if self.command != "HEAD":
                    self.wfile.write(body)
            except OSError:
                pass
            return

        try:
            total = media_path.stat().st_size
            start, end, status = 0, total - 1, 200
            # No validator is emitted by this endpoint; If-Range cannot be verified.
            # Ignore Range when If-Range is present and serve a complete representation.
            disable_range = os.environ.get("VIDEO_DIRECTOR_DISABLE_MEDIA_RANGE") == "1"
            range_header = "" if disable_range or self.headers.get("If-Range") else self.headers.get("Range", "")
            try:
                selected_range = parse_byte_range(range_header, total)
            except UnsatisfiableByteRange:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if selected_range is not None:
                start, end = selected_range
                status = 206
            self.send_response(status)
            self.send_header("Content-Type", mimetypes.guess_type(str(media_path))[0] or "application/octet-stream")
            if not disable_range:
                self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(max(0, end - start + 1)))
            self.send_header("Cache-Control", "no-store")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.end_headers()
            if self.command != "HEAD":
                with media_path.open("rb") as stream:
                    stream.seek(start)
                    remaining = max(0, end - start + 1)
                    while remaining:
                        chunk = stream.read(min(_MEDIA_CHUNK, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


def _resource_path(project_id: str, raw_path: str, resource_snapshot=None) -> Path:
    if resource_snapshot is not None:
        path = resource_snapshot.path_for(raw_path)
        if path is None:
            raise FilmRenderError("RESOURCE_NOT_PINNED", f"资源未包含在本次导出快照中：{raw_path}", 422)
        return path
    return fd.media_path_for_src(project_id, raw_path)


def _snapshot_project_resources(project_id: str, doc: dict, root: Path):
    initial = []
    for track in doc.get("tracks", []):
        for clip in track.get("clips", []):
            src = str((clip.get("attrs") or {}).get("src") or "").split("#", 1)[0]
            if src:
                initial.append(src)
    try:
        return SceneResourceSnapshot(project_id, root).build(initial)
    except ResourceSnapshotError as exc:
        raise FilmRenderError("RESOURCE_SNAPSHOT_FAILED", str(exc), 409) from exc


def _source_video_fps(project_id: str, raw_path: str, resource_snapshot=None) -> float:
    """Return a verified source cadence; never silently substitute the composition FPS."""
    try:
        from video_director import prober
        probe = prober.probe_media(str(_resource_path(project_id, raw_path, resource_snapshot)))
        fps = float(probe.fps) if probe.fps is not None else 0.0
    except Exception as exc:
        raise FilmRenderError(
            "SOURCE_FPS_UNAVAILABLE",
            f"无法确认视频素材 {raw_path!r} 的源帧率，不能保证精确 seek/逐帧导出："
            f"{type(exc).__name__}: {str(exc)[:240]}",
            422,
        ) from exc
    if not math.isfinite(fps) or fps <= 0:
        raise FilmRenderError(
            "SOURCE_FPS_UNAVAILABLE",
            f"视频素材 {raw_path!r} 未返回有效源帧率，不能安全地确认呈现帧时间。",
            422,
        )
    return fps


def _runtime_payload(project_id: str, state: dict, base_url: str, resource_snapshot=None) -> dict:
    payload = fd.film_payload(project_id, state)
    payload["head_html"] = state["doc"].get("head_html", "")
    for track in payload.get("tracks", []):
        for clip in track.get("clips", []):
            if clip.get("tag") in {"gap", "unmatched"}:
                clip["media_url"] = None
                continue
            source = str((clip.get("attrs") or {}).get("src") or "")
            raw_path, marker, fragment = source.partition("#")
            clip["media_url"] = (
                base_url + "/media?project_id=" + quote(project_id, safe="")
                + "&src=" + quote(raw_path, safe="")
                + (("#" + fragment) if marker else "")
            )
            if clip.get("tag") == "video":
                # Exact presented-frame verification requires the media's own cadence.
                clip["source_fps"] = _source_video_fps(project_id, raw_path, resource_snapshot)
    payload["render_css"] = _style_blocks(payload.get("head_html", ""))
    return payload


def _atempo_filters(speed: float) -> list[str]:
    """Split playback speed into FFmpeg atempo values accepted by broad FFmpeg versions."""
    values = []
    remaining = float(speed)
    while remaining > 2.0 + 1e-9:
        values.append("atempo=2.0")
        remaining /= 2.0
    while remaining < 0.5 - 1e-9:
        values.append("atempo=0.5")
        remaining /= 0.5
    values.append("atempo=" + _fmt(remaining))
    return values if abs(speed - 1.0) > 1e-9 else []


def _source_file(project_id: str, clip: dict, resource_snapshot=None) -> tuple[Path, float, float, float, float]:
    attrs = clip["attrs"]
    src = str(attrs.get("src") or "")
    path = _resource_path(project_id, src, resource_snapshot)
    src_in, src_out = fd._source_range(src)
    if src_out is None:
        raise FilmRenderError(
            "SOURCE_RANGE_REQUIRED",
            f"片段 {clip['id']} 缺少 #t=in,out 源区间；导出需要明确裁剪区间。",
            422,
        )
    speed = float(attrs.get("speed", 1) or 1) if clip["tag"] in {"video", "audio"} else 1.0
    start = float(attrs.get("at", 0) or 0)
    duration = (src_out - src_in) / speed
    if not all(math.isfinite(v) for v in (src_in, src_out, speed, start, duration)) or duration <= 0 or speed <= 0:
        raise FilmRenderError("INVALID_CLIP_TIMING", f"片段 {clip['id']} 的时间参数无效。", 422)
    return path, src_in, src_out, speed, start


def _validate_source_ranges(project_id: str, doc: dict, resource_snapshot=None) -> None:
    from video_director import prober

    for track in doc.get("tracks", []):
        for clip in track.get("clips", []):
            if clip["tag"] not in {"video", "audio"}:
                continue
            path, src_in, src_out, _speed, _start = _source_file(project_id, clip, resource_snapshot)
            probe = prober.probe_media(str(path))
            if clip["tag"] == "video" and not probe.has_video_stream:
                raise FilmRenderError("VIDEO_STREAM_MISSING", f"视频片段 {clip['id']} 指向的素材没有视频流：{path.name}", 422)
            if clip["tag"] == "audio" and not probe.has_audio_stream:
                raise FilmRenderError("AUDIO_STREAM_MISSING", f"音频片段 {clip['id']} 指向的素材没有音频流：{path.name}", 422)
            if probe.duration is not None and src_out > float(probe.duration) + 0.05:
                if fd.is_loopable_audio_clip(clip) and src_in < float(probe.duration):
                    continue
                raise FilmRenderError(
                    "SOURCE_RANGE_OUT_OF_BOUNDS",
                    f"片段 {clip['id']} 的源出点 {src_out:.3f}s 超出素材时长 {float(probe.duration):.3f}s。",
                    422,
                )


def _volume_preset_value(x: float, preset: str) -> float:
    x = min(1.0, max(0.0, float(x)))
    if preset == "ease_in":
        return x * x
    if preset == "ease_out":
        return 1.0 - (1.0 - x) * (1.0 - x)
    if preset == "ease_in_out":
        return 2.0 * x * x if x < 0.5 else 1.0 - ((-2.0 * x + 2.0) ** 2) / 2.0
    return x


def _volume_easing_expression(ratio: str, easing: Any) -> str:
    """Build an FFmpeg expression equivalent to the shared easing sampler."""
    if easing == "linear" or easing is None:
        return f"({ratio})"
    if isinstance(easing, str):
        x = f"({ratio})"
        if easing == "ease_in":
            return f"(({x})*({x}))"
        if easing == "ease_out":
            return f"(1-(1-({x}))*(1-({x})))"
        if easing == "ease_in_out":
            return f"if(lt(({x}),0.5),2*({x})*({x}),1-((-2*({x})+2)*(-2*({x})+2))/2)"
        raise FilmRenderError("INVALID_VOLUME_ENVELOPE", f"未知音量缓动：{easing}", 422)
    if isinstance(easing, dict) and easing.get("type") == "window":
        preset = easing.get("preset")
        start, end = float(easing["start"]), float(easing["end"])
        curve_start, curve_end = _volume_preset_value(start, preset), _volume_preset_value(end, preset)
        curve_span = curve_end - curve_start
        if curve_span <= 1e-12:
            raise FilmRenderError("INVALID_VOLUME_ENVELOPE", "音量缓动窗口的值域无效", 422)
        x = f"({_fmt(start)}+({_fmt(end-start)})*({ratio}))"
        if preset == "ease_in":
            curve = f"(({x})*({x}))"
        elif preset == "ease_out":
            curve = f"(1-(1-({x}))*(1-({x})))"
        elif preset == "ease_in_out":
            curve = f"if(lt(({x}),0.5),2*({x})*({x}),1-((-2*({x})+2)*(-2*({x})+2))/2)"
        else:
            curve = f"({x})"
        return f"((({curve})-{_fmt(curve_start)})/{_fmt(curve_span)})"
    raise FilmRenderError("INVALID_VOLUME_ENVELOPE", "音量缓动结构无效", 422)


def _volume_envelope_filter(base_volume: float, points: list[dict]) -> str:
    """Build FFmpeg gain expressions matching Film Runtime easing."""
    base = min(2.0, max(0.0, float(base_volume)))
    if not points:
        return "volume=" + _fmt(base)
    expression = _fmt(points[-1]["v"])
    for index in range(len(points) - 2, -1, -1):
        left, right = points[index], points[index + 1]
        start, end = float(left["t"]), float(right["t"])
        delta = end - start
        if delta <= 0:
            raise FilmRenderError("INVALID_VOLUME_ENVELOPE", "音量包络时间点必须严格递增。", 422)
        ratio = f"((t-{_fmt(start)})/{_fmt(delta)})"
        eased = _volume_easing_expression(ratio, right.get("easing", "linear"))
        span = float(right["v"]) - float(left["v"])
        segment = f"({_fmt(float(left['v']))}+({_fmt(span)})*({eased}))"
        expression = f"if(lt(t,{_fmt(end)}),{segment},{expression})"
    first = points[0]
    expression = f"if(lt(t,{_fmt(float(first['t']))}),{_fmt(float(first['v']))},{expression})"
    return f"volume='{_fmt(base)}*({expression})':eval=frame"


def _audio_fade_filters(fade_in: float, fade_out: float, duration: float) -> list[str]:
    """Create timeline-relative FFmpeg fades for a clip's post-speed audio."""
    if duration <= 0:
        return []
    fi = min(max(0.0, float(fade_in)), duration)
    fo = min(max(0.0, float(fade_out)), duration)
    filters = []
    if fi > 0:
        filters.append(f"afade=t=in:st=0:d={_fmt(fi)}")
    if fo > 0:
        filters.append(f"afade=t=out:st={_fmt(max(0.0, duration - fo))}:d={_fmt(fo)}")
    return filters


def _audio_specs(project_id: str, doc: dict, duration: float, resource_snapshot=None) -> list[dict]:
    from video_director import prober

    specs = []
    for track in doc.get("tracks", []):
        tattrs = track.get("attrs") or {}
        if "hidden" in tattrs or "muted" in tattrs:
            continue
        for clip in track.get("clips", []):
            if clip["tag"] not in {"video", "audio"}:
                continue
            attrs = clip["attrs"]
            if "muted" in attrs:
                continue
            volume = float(attrs.get("volume", 1) or 0)
            if volume <= 0:
                continue
            path, src_in, src_out, speed, start = _source_file(project_id, clip, resource_snapshot)
            probe = prober.probe_media(str(path))
            if not probe.has_audio_stream:
                if clip["tag"] == "audio":
                    raise FilmRenderError(
                        "AUDIO_STREAM_MISSING",
                        f"音频片段 {clip['id']} 指向的文件没有音频流：{path.name}",
                        422,
                    )
                continue
            loop_source = False
            if probe.duration is not None and src_out > float(probe.duration) + 0.05:
                if fd.is_loopable_audio_clip(clip) and src_in < float(probe.duration):
                    loop_source = True
                else:
                    raise FilmRenderError(
                        "SOURCE_RANGE_OUT_OF_BOUNDS",
                        f"片段 {clip['id']} 的源出点 {src_out:.3f}s 超出素材时长 {float(probe.duration):.3f}s。",
                        422,
                    )
            if start >= duration:
                continue
            specs.append({
                "id": clip["id"], "path": str(path), "src_in": src_in,
                "src_out": src_out, "speed": speed, "start": start,
                "duration": min((src_out-src_in)/speed, duration-start),
                "volume": min(2.0, max(0.0, volume)),
                "volume_envelope": fd._parse_volume_envelope(attrs.get("volume_envelope")),
                "fade_in": fd._parse_fade(attrs.get("fade"))[0],
                "fade_out": fd._parse_fade(attrs.get("fade"))[1],
                "loop": loop_source,
            })
    return specs


def _run_ffmpeg(command: list[str], timeout: int):
    proc = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "FFmpeg exited unsuccessfully").strip()
        raise FilmRenderError("FFMPEG_FAILED", detail[-2400:], 500)


def _mux_audio(
    ffmpeg: str,
    silent_video: Path,
    output: Path,
    specs: list[dict],
    duration: float,
    work_dir: Path,
    *,
    timeline_start: float = 0.0,
    trim_duration: float | None = None,
):
    if not specs:
        shutil.copy2(silent_video, output)
        return
    command = [ffmpeg, "-y", "-loglevel", "error", "-i", str(silent_video)]
    for spec in specs:
        if spec.get("loop"):
            command.extend(["-stream_loop", "-1"])
        command.extend(["-i", spec["path"]])
    filters = []
    labels = []
    for idx, spec in enumerate(specs, start=1):
        label = f"aud{idx}"
        speed_filters = _atempo_filters(spec["speed"])
        chain = [
            f"atrim=start={_fmt(spec['src_in'])}:end={_fmt(spec['src_out'])}",
            "asetpts=PTS-STARTPTS",
            *speed_filters,
            *_audio_fade_filters(spec.get("fade_in", 0), spec.get("fade_out", 0), spec["duration"]),
            _volume_envelope_filter(spec["volume"], spec.get("volume_envelope") or []),
        ]
        delay_ms = max(0, int(round(spec["start"] * 1000)))
        if delay_ms:
            chain.append(f"adelay={delay_ms}:all=1")
        chain.extend([f"apad=whole_dur={_fmt(duration)}", f"atrim=duration={_fmt(duration)}"])
        filters.append(f"[{idx}:a:0]{','.join(chain)}[{label}]")
        labels.append(f"[{label}]")
    if len(labels) == 1:
        mix = f"{labels[0]}atrim=duration={_fmt(duration)}"
    else:
        mix = (
            "".join(labels) +
            f"amix=inputs={len(labels)}:duration=longest:dropout_transition=0,"
            f"alimiter=limit=0.97,atrim=duration={_fmt(duration)}"
        )
    range_trim = timeline_start > 0 or trim_duration is not None
    if range_trim:
        trim_end = timeline_start + (
            float(trim_duration) if trim_duration is not None else max(0.0, duration - timeline_start)
        )
        filters.append(
            f"{mix},atrim=start={_fmt(timeline_start)}:end={_fmt(trim_end)},"
            "asetpts=PTS-STARTPTS[aout]"
        )
        output_duration = float(trim_duration) if trim_duration is not None else trim_end - timeline_start
    else:
        filters.append(f"{mix}[aout]")
        output_duration = duration
    command.extend([
        "-filter_complex", ";".join(filters), "-map", "0:v:0", "-map", "[aout]",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-t", _fmt(output_duration), "-movflags", "+faststart", str(output),
    ])
    _run_ffmpeg(command, timeout=max(180, int(duration * 10 + 120)))


def _frame_diff_stats(reference_png: bytes, candidate_png: bytes, tolerance: int = 32) -> tuple[int, int, int, int]:
    """Return (pixels over channel tolerance, total pixels, width, height)."""
    with Image.open(BytesIO(reference_png)) as reference_image:
        reference = reference_image.convert("RGB")
    with Image.open(BytesIO(candidate_png)) as candidate_image:
        candidate = candidate_image.convert("RGB")
    if reference.size != candidate.size:
        width = max(reference.width, candidate.width)
        height = max(reference.height, candidate.height)
        return width * height, width * height, width, height
    red, green, blue = ImageChops.difference(reference, candidate).split()
    max_channel_diff = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    mask = max_channel_diff.point(lambda value: 255 if value > tolerance else 0)
    histogram = mask.histogram()
    changed = sum(histogram[1:])
    return changed, reference.width * reference.height, reference.width, reference.height


def _assert_frame_deterministic(reference_path: Path, candidate_png: bytes, frame_number: int) -> None:
    """Fail a render when repeated same-time rendering materially changes pixels."""
    changed, total, width, height = _frame_diff_stats(reference_path.read_bytes(), candidate_png)
    allowed = max(16, int(total * 0.0005))
    if changed > allowed:
        raise FilmRenderError(
            "NON_DETERMINISTIC_FRAME",
            f"第 {frame_number} 帧重复绘制不一致：{changed}/{total} 像素超过通道差 32，"
            f"允许 {allowed}；画布 {width}×{height}。请检查时钟、随机数、媒体 seek 或动画状态。",
            422,
        )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _audio_signal_qc(ffmpeg: str, path: Path, duration: float) -> dict:
    """Measure the encoded first audio stream without changing the export."""
    try:
        completed = subprocess.run(
            [ffmpeg, "-hide_banner", "-nostats", "-i", str(path),
             "-map", "0:a:0", "-vn", "-af", "volumedetect", "-f", "null", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=max(60, int(duration * 10 + 20)), check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "UNKNOWN", "mean_volume_db": None, "max_volume_db": None,
                "error": str(exc)[:500]}

    output = (completed.stderr or "") + "\n" + (completed.stdout or "")
    mean_match = re.search(r"mean_volume:\s*(-inf|[-+]?\d+(?:\.\d+)?)\s*dB", output, re.I)
    max_match = re.search(r"max_volume:\s*(-inf|[-+]?\d+(?:\.\d+)?)\s*dB", output, re.I)

    def db(match):
        if not match or match.group(1).lower() == "-inf":
            return None
        try:
            value = float(match.group(1))
            return value if math.isfinite(value) else None
        except (TypeError, ValueError):
            return None

    mean_db, max_db = db(mean_match), db(max_match)
    if completed.returncode != 0 or (not mean_match and not max_match):
        return {"status": "UNKNOWN", "mean_volume_db": mean_db, "max_volume_db": max_db,
                "error": (output.strip()[-800:] or "FFmpeg volumedetect 未返回音量统计")}
    if mean_db is None and max_db is None:
        status = "SILENT"
    elif max_db is not None and max_db > -80 and (mean_db is None or mean_db > -60):
        status = "AUDIBLE"
    else:
        status = "NEAR_SILENT"
    return {"status": status, "mean_volume_db": mean_db, "max_volume_db": max_db}


def _visual_frame_qc(
    path: Path, frame_number: int, fps: int, timeline_start_frame: int = 0
) -> dict:
    with Image.open(path) as source:
        image = source.convert("RGB")
    stats = ImageStat.Stat(image)
    return {
        "frame": frame_number,
        "timeline_frame": timeline_start_frame + frame_number,
        "timestamp_seconds": round(frame_number / fps, 6),
        "timeline_timestamp_seconds": round(
            (timeline_start_frame + frame_number) / fps, 6
        ),
        "width": image.width,
        "height": image.height,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "mean_rgb": [round(value, 3) for value in stats.mean],
        "stddev_rgb": [round(value, 3) for value in stats.stddev],
    }


def _audio_signal_qc_finding(audio_specs, audio_qc):
    """Return a reportable audio-signal check without blocking intentional silence."""
    if not audio_specs:
        return None
    signal_status = str((audio_qc or {}).get("status") or "UNKNOWN").upper()
    if signal_status == "AUDIBLE":
        return {"name": "audio_signal", "status": "PASS"}
    detail = (
        "时间线包含音频，但音频信号检测为 "
        + signal_status
        + "；成片仍可发布，请人工试听并检查增益。"
    )
    return {"name": "audio_signal", "status": "WARNING", "detail": detail}


def _qc_report_status(checks):
    """Keep a technically publishable render distinct from unresolved QC warnings."""
    statuses = {str(check.get("status") or "").upper() for check in checks}
    if "FAIL" in statuses:
        return "FAIL"
    if "WARNING" in statuses:
        return "WARNING"
    return "PASS"


def _write_qc_report(project_id: str, report: dict, artifact_kind: str = "final") -> Path:
    if artifact_kind not in {"final", "non-final"}:
        raise ValueError("unsupported render artifact kind")
    qc_dir = config.project_dir(project_id) / "qc"
    qc_dir.mkdir(parents=True, exist_ok=True)
    report_path = qc_dir / f"film-{artifact_kind}-{report['source_revision']}.json"
    temporary = report_path.with_name(report_path.name + f".{os.getpid()}.{time.time_ns()}.tmp")
    try:
        temporary.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        _atomic_replace(temporary, report_path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
    return report_path


def _publish_render_artifacts(
    project_id: str,
    revision: str,
    output_temp: Path,
    output: Path,
    report: dict,
    temp_root: Path,
    resource_snapshot=None,
    artifact_kind: str = "final",
    range_start_frame: int | None = None,
    range_end_frame: int | None = None,
) -> tuple[Path, dict]:
    """Publish MP4/QC in an allowlisted artifact namespace with crash recovery."""
    if not isinstance(artifact_kind, str) or artifact_kind not in {"final", "non-final"}:
        raise ValueError("unsupported render artifact kind")
    if (range_start_frame is None) != (range_end_frame is None):
        raise FilmRenderError(
            "INVALID_FRAME_RANGE", "range_start_frame 与 range_end_frame 必须同时提供。", 422
        )
    range_export = range_start_frame is not None
    if range_export and (
        not (_is_strict_int(range_start_frame) and _is_strict_int(range_end_frame))
        or range_start_frame < 0
        or range_end_frame <= range_start_frame
    ):
        raise FilmRenderError("INVALID_FRAME_RANGE", "帧区间无效。", 422)
    output_name, report_name = _render_artifact_names(
        revision, artifact_kind, range_start_frame, range_end_frame
    )
    project_root = config.project_dir(project_id)
    render_dir = project_root / "render"
    expected_output = render_dir / output_name
    if output != expected_output:
        raise ValueError("render output path does not match artifact kind")
    qc_dir = project_root / "qc"
    qc_dir.mkdir(parents=True, exist_ok=True)
    if render_dir.is_symlink() or qc_dir.is_symlink() or not render_dir.is_dir() or not qc_dir.is_dir():
        raise FilmRenderError("UNSAFE_ARTIFACT_DIRECTORY", "render or QC artifact directory is unsafe", 409)
    report_path = qc_dir / report_name
    qc_temp = qc_dir / f".{report_path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    output_backup = temp_root / "previous-output.mp4"
    report_backup = temp_root / "previous-qc.json"
    output_backup_temp = temp_root / "previous-output.mp4.tmp"
    report_backup_temp = temp_root / "previous-qc.json.tmp"
    journal = temp_root / "publish-transaction.json"
    try:
        qc_temp.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        # Both new payloads must be durable before their names become visible.
        _fsync_file(output_temp)
        _fsync_file(qc_temp)
        with fd.project_lock(project_id):
            if output.is_symlink() or report_path.is_symlink():
                raise FilmRenderError("UNSAFE_ARTIFACT_TARGET", "render artifact target is a symlink", 409)
            if resource_snapshot is not None:
                try:
                    resource_snapshot.validate_sources()
                except ResourceSnapshotError as exc:
                    raise FilmRenderError("RESOURCE_REVISION_CONFLICT", str(exc), 409) from exc
            after = fd.read_project_film(project_id)
            if after.get("rev") != revision:
                raise FilmRenderError(
                    "REVISION_CONFLICT",
                    "导出期间影片文档已变化；旧 revision 的 MP4 和 QC 报告均未发布。请重新载入最新版本后再导出。",
                    409,
                )

            had_output = output.is_file()
            had_report = report_path.is_file()
            if had_output:
                shutil.copy2(output, output_backup_temp)
                _fsync_file(output_backup_temp)
                _atomic_replace(output_backup_temp, output_backup)
            if had_report:
                shutil.copy2(report_path, report_backup_temp)
                _fsync_file(report_backup_temp)
                _atomic_replace(report_backup_temp, report_backup)
            # Backups must be durable before the prepared journal can authorize rollback.
            _fsync_directory(temp_root)
            transaction = {
                "schema_version": 4 if range_export else (2 if artifact_kind == "final" else 3),
                "revision": revision,
                "phase": "prepared",
                "had_output": had_output,
                "had_report": had_report,
                "output_backup": _file_metadata(output_backup) if had_output else None,
                "report_backup": _file_metadata(report_backup) if had_report else None,
                "qc_temp_name": qc_temp.name,
            }
            if range_export:
                transaction.update({
                    "artifact_kind": artifact_kind,
                    "range_start_frame": range_start_frame,
                    "range_end_frame": range_end_frame,
                    "output_name": output.name,
                    "report_name": report_path.name,
                })
            elif artifact_kind == "non-final":
                transaction.update({
                    "artifact_kind": "non-final",
                    "output_name": output.name,
                    "report_name": report_path.name,
                })
            _write_publish_journal(temp_root, transaction)
            output_published = False
            report_published = False
            try:
                _atomic_replace(output_temp, output)
                output_published = True
                _fsync_directory(Path(output_temp).parent)
                _fsync_directory(output.parent)
                _atomic_replace(qc_temp, report_path)
                report_published = True
                _fsync_directory(qc_temp.parent)
                _fsync_directory(report_path.parent)
                transaction["phase"] = "committed"
                _write_publish_journal(temp_root, transaction)
            except Exception:
                try:
                    if had_output:
                        _validate_render_backup(output_backup, transaction.get("output_backup"))
                    if had_report:
                        _validate_render_backup(report_backup, transaction.get("report_backup"))
                    if output_published:
                        if had_output:
                            _restore_render_backup(
                                output_backup, output, temp_root / "rollback-output.tmp"
                            )
                        else:
                            _durable_unlink(output)
                    if report_published:
                        if had_report:
                            _restore_render_backup(
                                report_backup, report_path, temp_root / "rollback-qc.tmp"
                            )
                        else:
                            _durable_unlink(report_path)
                    _durable_unlink(journal)
                    _fsync_directory(temp_root)
                except Exception as rollback_error:
                    raise RuntimeError(
                        f"artifact publication failed and rollback was deferred: {rollback_error}"
                    ) from rollback_error
                raise
        return report_path, after
    finally:
        qc_temp.unlink(missing_ok=True)
        if journal.is_file() and not journal.is_symlink():
            try:
                journal_state = json.loads(journal.read_text(encoding="utf-8"))
                if journal_state.get("phase") == "committed":
                    _durable_unlink(journal)
                    _fsync_directory(temp_root)
            except Exception:
                pass
        if not journal.exists():
            output_backup.unlink(missing_ok=True)
            report_backup.unlink(missing_ok=True)

def render_project_film(
    project_id: str,
    expected_revision: str,
    fps: int | None = None,
    unmatched_export_mode: str = "final",
    range_start_frame: int | None = None,
    range_end_frame: int | None = None,
) -> dict:
    """Render only the exact, exportable FilmDocument revision requested by the caller."""
    pid = fd.validate_project_id(project_id)
    if not isinstance(expected_revision, str) or not expected_revision.strip():
        raise FilmRenderError(
            "INVALID_REVISION",
            "\u5bfc\u51fa\u5fc5\u987b\u6307\u5b9a\u4ece film.status \u83b7\u53d6\u7684\u975e\u7a7a expected_revision\u3002",
            400,
        )
    expected_revision = expected_revision.strip()
    if not isinstance(unmatched_export_mode, str) or unmatched_export_mode not in {"final", "placeholder"}:
        raise FilmRenderError("UNMATCHED_EXPORT_MODE_UNSUPPORTED", "unsupported unmatched export mode", 422)

    # This public entry is also used directly by CLI callers. Recheck under the
    # same project lock as FilmDocument edits so no caller can bypass the gate.
    with fd.project_lock(pid):
        state = fd.read_project_film(pid)
        if not state.get("exists"):
            raise FilmRenderError("FILM_NOT_INITIALIZED", "\u5f53\u524d\u9879\u76ee\u5c1a\u672a\u521d\u59cb\u5316 film.html\u3002", 409)
        revision = state["rev"]
        if revision != expected_revision:
            raise FilmRenderError(
                "REVISION_CONFLICT",
                f"\u5f71\u7247\u6587\u6863\u5df2\u53d8\u5316\uff1a\u63d0\u4ea4\u7248\u672c {expected_revision}\uff0c\u5f53\u524d\u7248\u672c {revision}\uff1b\u8bf7\u91cd\u65b0\u8f7d\u5165\u540e\u5bfc\u51fa\u3002",
                409,
            )

        from video_director.film_unmatched_qc import build_unmatched_qc_issues

        unmatched_issues = build_unmatched_qc_issues(state["doc"])
        invalid_unmatched = [item for item in unmatched_issues if item.get("code") != "UNMATCHED_SLOT_PRESENT"]
        if unmatched_export_mode == "final" and unmatched_issues:
            raise FilmRenderError(
                "UNMATCHED_SLOTS_PRESENT",
                "\u6b63\u5f0f\u5bfc\u51fa\u5df2\u963b\u65ad\uff1aFilmDocument \u4ecd\u5305\u542b\u672a\u5339\u914d\u955c\u5934\u3002",
                409,
                details={"unmatched_slots": unmatched_issues},
            )
        if unmatched_export_mode == "placeholder" and invalid_unmatched:
            raise FilmRenderError(
                "UNMATCHED_SLOT_INVALID",
                "UNMATCHED slot contains invalid fields and cannot be rendered.",
                422,
                details={"unmatched_slots": invalid_unmatched},
            )
        if unmatched_export_mode == "placeholder" and not unmatched_issues:
            raise FilmRenderError(
                "PLACEHOLDER_REQUIRES_UNMATCHED",
                "NON_FINAL placeholder export requires at least one valid UNMATCHED slot.",
                422,
            )

    doc = state["doc"]
    if fps is None:
        fps = int(doc.get("fps", FPS_DEFAULT))
    if isinstance(fps, bool) or not isinstance(fps, int) or not 1 <= fps <= 60:
        raise FilmRenderError("INVALID_FPS", "导出帧率必须是 1–60 的整数。", 422)
    width, height = int(doc["stage"]["width"]), int(doc["stage"]["height"])
    if not 16 <= width <= MAX_STAGE_EDGE or not 16 <= height <= MAX_STAGE_EDGE:
        raise FilmRenderError(
            "INVALID_STAGE_SIZE",
            f"画布尺寸 {width}×{height} 不在可导出范围内（16–{MAX_STAGE_EDGE}px）。",
            422,
        )
    payload = fd.film_payload(pid, state)
    clips = [c for track in payload["tracks"] for c in track["clips"]]
    if not clips:
        raise FilmRenderError("EMPTY_FILM", "影片文档没有任何片段，无法导出。", 422)
    if any(c.get("duration") is None for c in clips):
        ids = [c["id"] for c in clips if c.get("duration") is None]
        raise FilmRenderError("SOURCE_RANGE_REQUIRED", "以下片段缺少明确源区间：" + "、".join(ids[:12]), 422)
    duration = max(float(c.get("end") or 0) for c in clips)
    if not math.isfinite(duration) or duration <= 0 or duration > MAX_RENDER_SECONDS:
        raise FilmRenderError("DURATION_LIMIT", f"影片时长必须大于 0 且不超过 {MAX_RENDER_SECONDS} 秒。", 422)
    frame_count = int(math.ceil(duration * fps - 1e-8))
    if frame_count <= 0 or frame_count > MAX_RENDER_FRAMES:
        raise FilmRenderError("FRAME_LIMIT", f"需要渲染 {frame_count} 帧，超出单次导出上限 {MAX_RENDER_FRAMES} 帧。", 422)
    timeline_duration = duration
    timeline_frame_count = frame_count
    frame_range = _validate_frame_range_values(
        range_start_frame, range_end_frame, timeline_frame_count=timeline_frame_count
    )
    range_export = frame_range is not None
    if range_export:
        range_start_frame, range_end_frame = frame_range
        render_start_frame, render_end_frame = range_start_frame, range_end_frame
    else:
        range_start_frame = None
        range_end_frame = None
        render_start_frame, render_end_frame = 0, timeline_frame_count
    output_frame_count = render_end_frame - render_start_frame
    output_duration = output_frame_count / fps if range_export else timeline_duration
    if output_frame_count <= 0 or output_frame_count > MAX_RENDER_FRAMES:
        raise FilmRenderError(
            "FRAME_LIMIT",
            f"需要渲染 {output_frame_count} 帧，超出单次导出上限 {MAX_RENDER_FRAMES} 帧。",
            422,
        )

    style_css = _style_blocks(doc.get("head_html", ""))
    # Iframe pages are checked when a frame is requested: generated subtitle
    # pages use the legacy film-time acknowledgement; authored HTML scenes must
    # implement window.film.frame(t), otherwise the renderer reports the exact clip.
    for track in doc["tracks"]:
        for clip in track["clips"]:
            if clip["tag"] == "iframe":
                src = str(clip["attrs"].get("src") or "").split("#", 1)[0].replace("\\", "/")
                if not src.lower().endswith((".html", ".htm")):
                    raise FilmRenderError(
                        "UNSUPPORTED_IFRAME_SOURCE",
                        f"iframe 片段 {clip['id']} 必须引用工程内的 .html/.htm 镜头页面。",
                        422,
                    )

    fps_dir = config.project_dir(pid) / "render"
    if fps_dir.is_symlink():
        raise FilmRenderError("UNSAFE_ARTIFACT_DIRECTORY", "render artifact directory is a symlink", 409)
    fps_dir.mkdir(parents=True, exist_ok=True)
    artifact_kind = "non-final" if unmatched_export_mode == "placeholder" else "final"
    output_name, _report_name = _render_artifact_names(
        revision, artifact_kind, range_start_frame, range_end_frame
    )
    output = fps_dir / output_name
    temp_root = fps_dir / f".film-render-{revision}-{os.getpid()}-{time.time_ns()}.work"
    temp_root.mkdir(parents=True, exist_ok=False)
    try:
        _write_render_owner(temp_root, os.getpid())
    except Exception:
        shutil.rmtree(temp_root, ignore_errors=True)
        raise
    frame_dir = temp_root / "frames"
    silent_video = temp_root / "silent.mp4"
    output_temp = temp_root / "final.mp4"
    media_server = None
    browser = None
    resource_snapshot = None

    try:
        # Snapshot construction and source-range validation are inside the
        # workdir cleanup scope: a missing/unsafe dependency must not leak a
        # partially copied render directory.
        frame_dir.mkdir()
        resource_snapshot = _snapshot_project_resources(pid, doc, temp_root / "resources")
        _validate_source_ranges(pid, doc, resource_snapshot)
        media_server = _RenderHTTPServer(("127.0.0.1", 0), pid, resource_snapshot)
        server_thread = threading.Thread(target=media_server.serve_forever, name="film-render-media", daemon=True)
        server_thread.start()
        base_url = f"http://127.0.0.1:{media_server.server_address[1]}"
        payload = _runtime_payload(pid, state, base_url, resource_snapshot)
        payload["render_css"] = style_css
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=_chromium_render_args())
            page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=1)
            frame_capture_telemetry = _FrameCaptureTelemetryBuffer()
            page.on("console", frame_capture_telemetry.on_console)
            blocked_external = _install_offline_network_policy(page, base_url)
            failed_project_resources = _install_scene_resource_failure_monitor(page, base_url)
            page.goto(base_url + "/host", wait_until="load", timeout=30000)
            page.wait_for_function("window.__runtimeReady === true", timeout=30000)
            page.evaluate(
                "(arg) => document.getElementById('runtime').contentWindow.postMessage("
                "{type:'film-runtime:load',data:arg.data,rev:arg.rev},location.origin)",
                {"data": payload, "rev": revision},
            )
            page.wait_for_function("arg => window.__runtimeRev === arg", arg=revision, timeout=30000)
            for output_frame_index in range(output_frame_count):
                timeline_frame = render_start_frame + output_frame_index
                timestamp = timeline_frame / fps
                frame_capture_telemetry.begin_frame(timeline_frame)
                page.evaluate(
                    "(arg) => {window.__lastFrameReady=null;window.__frameError=null;"
                    "document.getElementById('runtime').contentWindow.postMessage("
                    "{type:'film-runtime:render-frame',time:arg.time,frame:arg.frame},location.origin);}",
                    {"time": timestamp, "frame": timeline_frame},
                )
                page.wait_for_function(
                    "(frame) => window.__lastFrameReady === frame",
                    arg=timeline_frame, timeout=20000,
                )
                frame_error = page.evaluate("window.__frameError")
                _raise_for_external_scene_resources(blocked_external)
                _raise_for_scene_resource_failures(failed_project_resources)
                if frame_error:
                    raise _frame_capture_error(
                        "FRAME_RENDER_FAILED",
                        f"第 {output_frame_index} 帧失败（时间线帧 {timeline_frame}）：{frame_error}",
                        500, frame_capture_telemetry, timeline_frame,
                    )
                page.locator("#runtime").screenshot(
                    path=str(frame_dir / f"{output_frame_index + 1:08d}.png"),
                    animations="disabled", timeout=20000,
                )
            # Revisit representative timestamps in reverse order, like an editor scrubbing.
            sample_frames = sorted(set([0, output_frame_count // 2, output_frame_count - 1]))
            for sample_frame in reversed(sample_frames):
                timeline_frame = render_start_frame + sample_frame
                frame_capture_telemetry.begin_frame(timeline_frame)
                page.evaluate(
                    "(arg) => {window.__lastFrameReady=null;window.__frameError=null;"
                    "document.getElementById('runtime').contentWindow.postMessage("
                    "{type:'film-runtime:render-frame',time:arg.time,frame:arg.frame},location.origin);}",
                    {"time": timeline_frame / fps, "frame": timeline_frame},
                )
                page.wait_for_function(
                    "(frame) => window.__lastFrameReady === frame",
                    arg=timeline_frame, timeout=20000,
                )
                frame_error = page.evaluate("window.__frameError")
                if frame_error:
                    raise _frame_capture_error(
                        "FRAME_RENDER_FAILED",
                        f"确定性抽样第 {sample_frame} 帧（时间线帧 {timeline_frame}）失败：{frame_error}",
                        500, frame_capture_telemetry, timeline_frame,
                    )
                repeated_png = page.locator("#runtime").screenshot(animations="disabled", timeout=20000)
                _assert_frame_deterministic(
                    frame_dir / f"{sample_frame + 1:08d}.png", repeated_png, sample_frame
                )
            determinism_samples = len(sample_frames)
            browser.close()
            browser = None

        from video_director import renderer
        ffmpeg = renderer._ffmpeg()
        _run_ffmpeg([
            ffmpeg, "-y", "-loglevel", "error", "-framerate", str(fps),
            "-start_number", "1", "-i", str(frame_dir / "%08d.png"),
            "-frames:v", str(output_frame_count), "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
            "-an", "-r", str(fps), "-c:v", config.DEFAULT_VIDEO_CODEC,
            "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(silent_video),
        ], timeout=max(240, int(output_duration * 15 + 180))
        )
        audio_specs = _audio_specs(pid, doc, timeline_duration, resource_snapshot)
        if range_export:
            _mux_audio(
                ffmpeg, silent_video, output_temp, audio_specs,
                timeline_duration, temp_root,
                timeline_start=render_start_frame / fps,
                trim_duration=output_duration,
            )
        else:
            _mux_audio(ffmpeg, silent_video, output_temp, audio_specs, timeline_duration, temp_root)
        if not output_temp.is_file() or output_temp.stat().st_size <= 0:
            raise FilmRenderError("OUTPUT_MISSING", "渲染结束后没有生成 MP4。", 500)

        # QC is a hard gate before publishing the output: a non-empty MP4 is not
        # evidence that it contains a usable video stream, correct canvas or audio.
        from video_director import prober
        probe = prober.probe_media(str(output_temp))
        expected_width = width + (width % 2)
        expected_height = height + (height % 2)
        if not probe.has_video_stream:
            raise FilmRenderError("QC_VIDEO_STREAM_MISSING", "导出 QC 未检测到视频流。", 500)
        if probe.width != expected_width or probe.height != expected_height:
            raise FilmRenderError(
                "QC_DIMENSION_MISMATCH",
                f"导出画幅与工程不一致：检测到 {probe.width}×{probe.height}，"
                f"预期 {expected_width}×{expected_height}。",
                500,
            )
        if probe.duration is None or abs(float(probe.duration) - output_duration) > max(0.25, 2.0 / fps):
            expected_label = "选定区间" if range_export else "时间线"
            raise FilmRenderError(
                "QC_DURATION_MISMATCH",
                f"导出时长与{expected_label}不一致：检测到 {probe.duration} 秒，预期约 {output_duration:.3f} 秒。",
                500,
            )
        if audio_specs and not probe.has_audio_stream:
            raise FilmRenderError("QC_AUDIO_STREAM_MISSING", "时间线含音频片段，但导出文件没有音频流。", 500)

        ffmpeg = renderer._ffmpeg()
        audio_qc = (_audio_signal_qc(ffmpeg, output_temp, output_duration) if probe.has_audio_stream else {
            "status": "NOT_PRESENT", "mean_volume_db": None, "max_volume_db": None,
        })
        visual_samples = [
            _visual_frame_qc(
                frame_dir / f"{frame_number + 1:08d}.png",
                frame_number, fps, render_start_frame,
            )
            for frame_number in sample_frames
        ]
        # The film may be edited by Studio or an external Agent while Chromium
        # and FFmpeg are rendering. Re-read the authoritative document immediately
        # before publishing: a technically valid MP4 from an obsolete revision is
        # not an acceptable export result.
        # Serialize the final revision check and atomic publish with every
        # application-managed film.html edit/undo/redo transaction.
        current_match = True
        audio_signal_check = _audio_signal_qc_finding(audio_specs, audio_qc)
        warnings = (
            [audio_signal_check["detail"]]
            if audio_signal_check and audio_signal_check["status"] == "WARNING"
            else []
        )
        revision_status = "CURRENT" if current_match else "STALE"
        qc_checks = [
            {"name": "mp4_nonempty", "status": "PASS"},
            {"name": "video_stream", "status": "PASS"},
            {"name": "canvas_dimensions", "status": "PASS"},
            {"name": "timeline_duration", "status": "PASS"},
            {"name": "audio_stream", "status": "PASS" if (probe.has_audio_stream or not audio_specs) else "FAIL"},
        ]
        if range_export:
            qc_checks.append({"name": "range_duration", "status": "PASS"})
        if audio_signal_check is not None:
            qc_checks.append(audio_signal_check)
        qc_checks.append({"name": "deterministic_frames", "status": "PASS"})
        qc_report = {
            "schema_version": 1,
            "status": "NON_FINAL" if artifact_kind == "non-final" else _qc_report_status(qc_checks),
            "revision_status": revision_status,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "project_id": pid,
            "source_revision": revision,
            "current_revision": revision,
            "current_revision_match": current_match,
            "output": {
                "mp4_path": str(output),
                "size_bytes": output_temp.stat().st_size,
                "sha256": _sha256_file(output_temp),
                "video_codec": probe.codec,
                "width": probe.width,
                "height": probe.height,
                "fps": fps,
                "duration_seconds": float(probe.duration),
                "frame_count": output_frame_count,
            },
            "timeline_duration_seconds": timeline_duration,
            "timeline_frame_count": timeline_frame_count,
            "audio": {
                **audio_qc,
                "stream_present": bool(probe.has_audio_stream),
                "tracks_mixed": len(audio_specs),
            },
            "determinism": {
                "status": "PASS",
                "samples_checked": determinism_samples,
                "sample_frames": sample_frames,
            },
            "visual_samples": visual_samples,
            "resource_snapshot": resource_snapshot.report(),
            "checks": qc_checks,
            "warnings": warnings,
        }
        if artifact_kind == "non-final":
            qc_report.update({
                "artifact_kind": "non-final",
                "delivery_status": "NON_FINAL",
                "finalizable": False,
                "unmatched_slot_ids": [item["clip_id"] for item in unmatched_issues],
                "unmatched_diagnostics": unmatched_issues,
            })
        if range_export:
            qc_report.update({
                "artifact_kind": f"{artifact_kind}-range",
                "range_start_frame": render_start_frame,
                "range_end_frame": render_end_frame,
                "range_frame_count": output_frame_count,
                "range_duration_seconds": output_duration,
            })
        qc_path, after = _publish_render_artifacts(
            pid, revision, output_temp, output, qc_report, temp_root,
            resource_snapshot, artifact_kind=artifact_kind,
            range_start_frame=range_start_frame, range_end_frame=range_end_frame,
        )
        result = {
            "ok": True, "project_id": pid, "mp4_path": str(output),
            "rendered_revision": revision, "current_revision": after.get("rev"),
            "current": current_match, "revision_status": revision_status,
            "fps": fps, "width": width, "height": height,
            "duration": output_duration, "frame_count": output_frame_count,
            "timeline_duration": timeline_duration,
            "timeline_frame_count": timeline_frame_count,
            "range_start_frame": range_start_frame,
            "range_end_frame": range_end_frame,
            "audio_tracks_mixed": len(audio_specs),
            "determinism_status": "PASS", "determinism_samples": determinism_samples,
            "qc_status": qc_report["status"], "qc_report_path": str(qc_path),
            "audio_signal_status": audio_qc["status"], "warnings": warnings,
        }
        if range_export:
            result["artifact_kind"] = f"{artifact_kind}-range"
        if artifact_kind == "non-final":
            result.update({
                "artifact_kind": f"{artifact_kind}-range" if range_export else "non-final",
                "delivery_status": "NON_FINAL",
                "finalizable": False,
                "unmatched_slot_ids": [item["clip_id"] for item in unmatched_issues],
                "unmatched_diagnostics": unmatched_issues,
            })
        return result
    except FilmRenderError:
        raise
    except Exception as exc:
        raise FilmRenderError("FILM_RENDER_FAILED", f"影片渲染失败：{exc}", 500) from exc
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if media_server is not None:
            try:
                media_server.shutdown()
                media_server.server_close()
            except Exception:
                pass
        try:
            # Keep prepared journals and backups when rollback did not complete;
            # the next server startup can recover them without guessing.
            journal = temp_root / "publish-transaction.json"
            preserve_for_recovery = journal.exists() or journal.is_symlink()
            if not preserve_for_recovery:
                shutil.rmtree(temp_root, ignore_errors=True)
            elif journal.is_file() and not journal.is_symlink():
                try:
                    state = json.loads(journal.read_text(encoding="utf-8"))
                    if state.get("phase") == "committed":
                        shutil.rmtree(temp_root, ignore_errors=True)
                except Exception:
                    pass
        except Exception:
            pass


_LOOK_CACHE_PARTS = (".film", "cache", "look")


def _is_reparse_stat(info: os.stat_result) -> bool:
    mask = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(
        int(getattr(info, "st_file_attributes", 0) or 0) & mask
    )


def _assert_real_directory(path: Path, root: Path) -> None:
    """Require a real (non-reparse) directory that resolves to itself."""
    try:
        info = path.lstat()
    except OSError as exc:
        raise FilmRenderError(
            "LOOK_CACHE_UNSAFE", f"Look cache 路径不可验证：{exc}", 500) from exc
    if _is_reparse_stat(info) or not stat.S_ISDIR(info.st_mode):
        raise FilmRenderError(
            "LOOK_CACHE_UNSAFE",
            "Look cache 路径包含符号链接、junction 或其他重解析点。",
            500,
        )
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise FilmRenderError(
            "LOOK_CACHE_UNSAFE", f"Look cache 路径不可解析：{exc}", 500) from exc
    if os.path.normcase(str(resolved)) != os.path.normcase(str(path)):
        raise FilmRenderError(
            "LOOK_CACHE_UNSAFE", "Look cache 路径发生重定向，已拒绝访问。", 500)
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise FilmRenderError(
            "LOOK_CACHE_UNSAFE", "Look cache 路径逃逸当前项目。", 500) from exc


_ORIGINAL_COMPOSER_STORAGE_ROOT = config.composer_storage_root


def _readonly_storage_root() -> Path:
    """Mirror ``config.composer_storage_root`` without creating directories."""
    if config.composer_storage_root is not _ORIGINAL_COMPOSER_STORAGE_ROOT:
        return Path(config.composer_storage_root())
    configured = os.environ.get("VIDEO_DIRECTOR_STORAGE_ROOT", "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(config.__file__).resolve().parent.parent / "storage" / "composer"


def _validated_project_root(project_id: str) -> Path:
    """Validate the *unresolved* project root before any storage-root resolve().

    ``fd._project_root()`` resolves first, which would erase the reparse
    attribute of a project directory junctioned to another project.  This
    helper checks the configured storage root and the raw project entry with
    lstat before accepting the resolved path.  The storage root is resolved
    without mkdir, so a failed capture/look leaves no directories behind.
    """
    pid = fd.validate_project_id(project_id)
    raw_storage = _readonly_storage_root()
    _assert_real_directory(raw_storage, raw_storage)
    raw_project = raw_storage / pid
    try:
        info = raw_project.lstat()
    except OSError as exc:
        raise FilmRenderError(
            "LOOK_PROJECT_ROOT_UNSAFE",
            f"项目根目录不可验证：{exc}",
            500,
        ) from exc
    if _is_reparse_stat(info) or not stat.S_ISDIR(info.st_mode):
        raise FilmRenderError(
            "LOOK_PROJECT_ROOT_UNSAFE",
            "项目根目录是符号链接、junction 或其他重解析点，已拒绝 Look。",
            500,
        )
    try:
        resolved_storage = raw_storage.resolve(strict=True)
        resolved = raw_project.resolve(strict=True)
    except OSError as exc:
        raise FilmRenderError(
            "LOOK_PROJECT_ROOT_UNSAFE", f"项目根目录不可解析：{exc}", 500) from exc
    if os.path.normcase(str(resolved.parent)) != os.path.normcase(str(resolved_storage)):
        raise FilmRenderError(
            "LOOK_PROJECT_ROOT_UNSAFE", "项目根目录不在当前 storage root 内。", 500)
    if resolved.name.casefold() != pid.casefold():
        raise FilmRenderError(
            "LOOK_PROJECT_ROOT_UNSAFE", "项目根目录解析到另一个项目，已拒绝 Look。", 500)
    try:
        expected = (resolved_storage / pid).resolve(strict=True)
    except OSError as exc:
        raise FilmRenderError(
            "LOOK_PROJECT_ROOT_UNSAFE", f"项目根目录不可解析：{exc}", 500) from exc
    if os.path.normcase(str(expected)) != os.path.normcase(str(resolved)):
        raise FilmRenderError(
            "LOOK_PROJECT_ROOT_UNSAFE", "项目根目录归属不一致，已拒绝 Look。", 500)
    return resolved


def _look_cache_dir(project_id: str, *, create: bool) -> Path:
    """Return this project's real `.film/cache/look` directory.

    Every component is lstat-checked (including the Windows reparse attribute)
    before use; creation is one component at a time and revalidated after each
    step.  A junction to another project's cache is rejected instead of being
    treated as an equivalent resolved path.
    """
    pid = fd.validate_project_id(project_id)
    root = _validated_project_root(pid)
    _assert_real_directory(root, root)
    current = root
    for index, part in enumerate(_LOOK_CACHE_PARTS):
        current = current / part
        try:
            current.lstat()
        except FileNotFoundError:
            if not create:
                raise FilmRenderError(
                    "LOOK_CACHE_UNSAFE", "Look cache 目录缺失或已被替换。", 500)
            try:
                current.mkdir()
            except FileExistsError:
                pass
            except OSError as exc:
                raise FilmRenderError(
                    "LOOK_CACHE_UNSAFE", f"Look cache 目录创建失败：{exc}", 500) from exc
        except OSError as exc:
            raise FilmRenderError(
                "LOOK_CACHE_UNSAFE", f"Look cache 目录不可验证：{exc}", 500) from exc
        check = root
        for ancestor in _LOOK_CACHE_PARTS[:index + 1]:
            check = check / ancestor
            _assert_real_directory(check, root)
    return current


def _contact_cache_path(cache_dir: Path, revision: str) -> Path:
    """Require the contact-sheet path itself to be a regular file (when present)."""
    path = cache_dir / f"contact-{revision}.png"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    except OSError as exc:
        raise FilmRenderError(
            "LOOK_CACHE_UNSAFE", f"联系表路径不可验证：{exc}", 500) from exc
    if _is_reparse_stat(info) or not stat.S_ISREG(info.st_mode):
        raise FilmRenderError(
            "LOOK_CACHE_UNSAFE", "联系表路径不是项目内的普通文件。", 500)
    return path


def _publish_contact_sheet_locked(project_id: str, sheet, revision: str) -> Path:
    """Save and atomically publish one contact sheet while the project lock is held.

    The temporary PNG lives in the already-validated project root, never in the
    Look cache itself.  The root and cache chain are revalidated after the
    temporary file is written and immediately before the atomic move.
    """
    pid = fd.validate_project_id(project_id)
    root = _validated_project_root(pid)
    _look_cache_dir(pid, create=True)
    handle, temp_name = tempfile.mkstemp(
        prefix=".film-look-", suffix=".tmp.png", dir=str(root))
    os.close(handle)
    temp_path = Path(temp_name)
    try:
        sheet.save(temp_path, format="PNG")
        root_after = _validated_project_root(pid)
        if os.path.normcase(str(root_after)) != os.path.normcase(str(root)):
            raise FilmRenderError(
                "LOOK_PROJECT_ROOT_UNSAFE", "项目根目录在联系表写入期间发生变化。", 500)
        try:
            temp_info = temp_path.lstat()
        except OSError as exc:
            raise FilmRenderError(
                "LOOK_CACHE_UNSAFE", f"联系表临时文件不可验证：{exc}", 500) from exc
        if (_is_reparse_stat(temp_info) or not stat.S_ISREG(temp_info.st_mode)
                or os.path.normcase(str(temp_path.parent))
                != os.path.normcase(str(root))):
            raise FilmRenderError(
                "LOOK_CACHE_UNSAFE", "联系表临时文件不在当前项目根目录内。", 500)
        cache_dir = _look_cache_dir(pid, create=False)
        output = _contact_cache_path(cache_dir, revision)
        if (os.path.normcase(str(output.parent))
                != os.path.normcase(str(cache_dir))):
            raise FilmRenderError(
                "LOOK_CACHE_UNSAFE", "联系表缓存目录在发布前发生变化，已拒绝写入。", 500)
        _atomic_replace(temp_path, output)
        return output
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass


def look_sheet_dimensions(sample_count: int) -> dict:
    """Contact-sheet geometry shared by the renderer and the Screening API."""
    count = max(0, int(sample_count))
    columns = min(LOOK_MAX_COLUMNS, count) if count else 0
    rows = math.ceil(count / columns) if columns else 0
    return {
        "columns": columns,
        "rows": rows,
        "cell_width": LOOK_CELL_WIDTH,
        "cell_height": LOOK_CELL_HEIGHT,
        "image_width": columns * LOOK_CELL_WIDTH,
        "image_height": rows * LOOK_CELL_HEIGHT,
        "count": count,
    }


def plan_film_look_frames(payload: dict, *, max_samples: int = MAX_LOOK_SAMPLES) -> dict:
    """Choose visual-clip midpoint samples without creating a second player.

    Only visual clips contribute candidates.  If more unique midpoint times
    exist than ``max_samples``, the selection is deterministic and evenly
    spaced across the sorted times; every clip that was not sampled is
    reported explicitly instead of being implied as checked.
    """
    if (isinstance(max_samples, bool) or not isinstance(max_samples, int)
            or not 1 <= max_samples <= MAX_LOOK_SAMPLES):
        raise FilmRenderError(
            "INVALID_MAX_SAMPLES",
            f"max_samples 必须是 1 到 {MAX_LOOK_SAMPLES} 之间的整数。",
            422,
        )
    film_duration = float(payload.get("duration") or 0)
    clips: list[dict] = []
    for track in payload.get("tracks") or []:
        track_id = str(track.get("id") or "")
        for clip in track.get("clips") or []:
            tag = str(clip.get("tag") or "")
            if tag not in VISUAL_CLIP_TAGS:
                continue
            duration = clip.get("duration")
            if duration is None:
                raise FilmRenderError(
                    "SOURCE_RANGE_REQUIRED",
                    f"片段 {clip.get('id')} 缺少明确源区间，无法生成审看联系表。",
                    422,
                )
            clip_duration = float(duration)
            if clip_duration <= 0:
                continue
            start = float(clip.get("at") or 0)
            end = float(clip.get("end") or (start + clip_duration))
            midpoint = start + clip_duration / 2
            if film_duration > 0 and midpoint >= film_duration:
                midpoint = max(0.0, film_duration - 1e-6)
            clips.append({
                "clip_id": str(clip.get("id") or ""),
                "track_id": track_id,
                "tag": tag,
                "at": start,
                "end": end,
                "midpoint": round(midpoint, 6),
            })
    if not clips:
        raise FilmRenderError(
            "NO_VISUAL_CLIPS", "影片没有可见画面片段，无法生成审看联系表。", 422
        )

    unique_times = sorted({clip["midpoint"] for clip in clips})
    if len(unique_times) > max_samples:
        if max_samples == 1:
            selected_times = [unique_times[(len(unique_times) - 1) // 2]]
        else:
            indices = sorted({
                round(index * (len(unique_times) - 1) / (max_samples - 1))
                for index in range(max_samples)
            })
            selected_times = [unique_times[index] for index in indices]
    else:
        selected_times = unique_times
    selected_set = set(selected_times)
    sampled_ids = list(dict.fromkeys(
        clip["clip_id"] for clip in clips if clip["midpoint"] in selected_set
    ))
    unsampled_ids = list(dict.fromkeys(
        clip["clip_id"] for clip in clips if clip["midpoint"] not in selected_set
    ))
    frames = []
    for index, timestamp in enumerate(selected_times):
        active = [
            {"clip_id": clip["clip_id"], "track_id": clip["track_id"], "tag": clip["tag"]}
            for clip in clips
            if clip["at"] <= timestamp < clip["end"]
        ]
        frames.append({"index": index, "time": timestamp, "active_clips": active})
    return {
        "times": selected_times,
        "frames": frames,
        "sampled_clip_ids": sampled_ids,
        "unsampled_clip_ids": unsampled_ids,
        "visual_clip_count": len(clips),
    }


def _capture_runtime_samples(
    *,
    project_id: str,
    revision: str,
    width: int,
    height: int,
    samples: list[float],
    resource_snapshot,
    runtime_payload_factory,
    server_thread_name: str = "film-look-media",
) -> dict:
    """Capture samples through the shared deterministic Chromium runtime loop.

    The caller supplies an already validated document state and immutable
    resource snapshot plus a payload factory bound to the localhost base URL.
    Live look and historical rendering use this single forward + reverse
    browser loop so their frame/error/determinism behavior cannot drift.
    """
    media_server = None
    browser = None
    diagnostic_dir_value = os.environ.get("VIDEO_DIRECTOR_FRAME_DIAGNOSTIC_DIR", "")
    video_diagnostics_enabled = os.environ.get("VIDEO_DIRECTOR_FRAME_DIAGNOSTICS") == "1"
    video_diagnostic_dir = Path(diagnostic_dir_value) if video_diagnostics_enabled and diagnostic_dir_value else None
    if video_diagnostic_dir is not None:
        video_diagnostic_dir.mkdir(parents=True, exist_ok=True)
    try:
        media_server = _RenderHTTPServer(("127.0.0.1", 0), project_id, resource_snapshot)
        server_thread = threading.Thread(target=media_server.serve_forever, name=server_thread_name, daemon=True)
        server_thread.start()
        base_url = f"http://127.0.0.1:{media_server.server_address[1]}"
        runtime_payload = runtime_payload_factory(base_url)
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
            page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=1)
            frame_capture_telemetry = _FrameCaptureTelemetryBuffer()
            page.on("console", frame_capture_telemetry.on_console)
            blocked_external = _install_offline_network_policy(page, base_url)
            failed_project_resources = _install_scene_resource_failure_monitor(page, base_url)
            page.goto(base_url + "/host", wait_until="load", timeout=30000)
            page.wait_for_function("window.__runtimeReady === true", timeout=30000)
            runtime_frame = None
            if video_diagnostics_enabled:
                runtime_frame = next(
                    (frame for frame in page.frames if frame.url.endswith("/static/film-runtime.html")),
                    None,
                )
                if runtime_frame is None:
                    raise RuntimeError("real-media diagnostic could not locate the Film Runtime iframe")
                runtime_frame.evaluate(r"""
                () => {
                  const eventNames = ["loadedmetadata", "loadeddata", "seeking", "seeked",
                    "timeupdate", "waiting", "stalled", "error", "emptied", "canplay"];
                  function record(video, type, extra) {
                    const rows = video.__filmFrameTrace || (video.__filmFrameTrace = []);
                    rows.push(Object.assign({
                      type, perfNow: performance.now(), currentTime: video.currentTime,
                      seeking: video.seeking, readyState: video.readyState,
                      networkState: video.networkState, paused: video.paused
                    }, extra || {}));
                    if (rows.length > 500) rows.splice(0, rows.length - 500);
                  }
                  function attach(video) {
                    if (video.__filmFrameTraceAttached) return;
                    video.__filmFrameTraceAttached = true;
                    eventNames.forEach(type => video.addEventListener(type, () => record(video, type)));
                  }
                  const descriptor = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, "currentTime");
                  if (descriptor && descriptor.configurable && descriptor.get && descriptor.set) {
                    Object.defineProperty(HTMLMediaElement.prototype, "currentTime", {
                      configurable: true, enumerable: descriptor.enumerable,
                      get() { return descriptor.get.call(this); },
                      set(value) {
                        if (this instanceof HTMLVideoElement) {
                          record(this, "currentTime-set", { requestedTime: Number(value) });
                        }
                        return descriptor.set.call(this, value);
                      }
                    });
                  }
                  const prototype = HTMLVideoElement.prototype;
                  const originalRequestFrame = prototype.requestVideoFrameCallback;
                  if (typeof originalRequestFrame === "function") {
                    prototype.requestVideoFrameCallback = function(callback) {
                      return originalRequestFrame.call(this, (now, metadata) => {
                        const detail = {
                          callbackNow: Number(now),
                          mediaTime: metadata ? Number(metadata.mediaTime) : null,
                          presentedFrames: metadata ? Number(metadata.presentedFrames) : null,
                          expectedDisplayTime: metadata ? Number(metadata.expectedDisplayTime) : null,
                          presentationTime: metadata ? Number(metadata.presentationTime) : null,
                          width: metadata ? Number(metadata.width) : null,
                          height: metadata ? Number(metadata.height) : null
                        };
                        this.__filmFrameLastPresented = detail;
                        record(this, "requestVideoFrameCallback", detail);
                        return callback.call(this, now, metadata);
                      });
                    };
                  }
                  function scan(root) {
                    if (root && root.querySelectorAll) root.querySelectorAll("video").forEach(attach);
                  }
                  scan(document);
                  new MutationObserver(records => records.forEach(recordItem =>
                    recordItem.addedNodes.forEach(node => {
                      if (node.nodeType === 1) {
                        if (node.tagName === "VIDEO") attach(node);
                        scan(node);
                      }
                    })
                  )).observe(document, {childList:true, subtree:true});
                  window.__filmFrameDiagnosticsSnapshot = () => ({
                    href: location.href,
                    perfNow: performance.now(),
                    videos: Array.from(document.querySelectorAll("video")).map(video => ({
                      id: video.id, src: video.currentSrc || video.src || "",
                      currentTime: video.currentTime, seeking: video.seeking,
                      readyState: video.readyState, networkState: video.networkState,
                      paused: video.paused, duration: video.duration,
                      videoWidth: video.videoWidth, videoHeight: video.videoHeight,
                      lastPresented: video.__filmFrameLastPresented || null,
                      trace: (video.__filmFrameTrace || []).slice()
                    }))
                  });
                }
                """)
            page.evaluate(
                "(arg) => document.getElementById('runtime').contentWindow.postMessage("
                "{type:'film-runtime:load',data:arg.data,rev:arg.rev},location.origin)",
                {"data": runtime_payload, "rev": revision},
            )
            page.wait_for_function("arg => window.__runtimeRev === arg", arg=revision, timeout=30000)
            frame_pngs = {}
            forward_video_diagnostics = {}
            forward_parent_clip_pngs = {}
            forward_parent_clip_errors = {}

            def capture_video_diagnostic(pass_name, sample_time, screenshot_png):
                if not video_diagnostics_enabled:
                    return None
                try:
                    browser_state = runtime_frame.evaluate("""() => {
                      const snapshot = window.__filmFrameDiagnosticsSnapshot
                        ? window.__filmFrameDiagnosticsSnapshot()
                        : {snapshot_missing:true, href:location.href};
                      const video = document.querySelector("video");
                      if (!video) return Object.assign(snapshot, {videoElementMissing:true});
                      const style = getComputedStyle(video);
                      const rect = video.getBoundingClientRect();
                      const element = {
                        rect: {x:rect.x,y:rect.y,width:rect.width,height:rect.height},
                        display: style.display, visibility: style.visibility,
                        opacity: style.opacity, zIndex: style.zIndex,
                        transform: style.transform, filter: style.filter,
                        objectFit: style.objectFit,
                        totalVideoFrames: null, droppedVideoFrames: null,
                        corruptedVideoFrames: null
                      };
                      try {
                        if (typeof video.getVideoPlaybackQuality === "function") {
                          const quality = video.getVideoPlaybackQuality();
                          element.totalVideoFrames = quality.totalVideoFrames;
                          element.droppedVideoFrames = quality.droppedVideoFrames;
                          element.corruptedVideoFrames = quality.corruptedVideoFrames;
                        }
                      } catch (_) {}
                      const result = Object.assign(snapshot, {videoElement:element});
                      try {
                        const width = video.videoWidth || 320;
                        const height = video.videoHeight || 180;
                        const canvas = document.createElement("canvas");
                        canvas.width = width;
                        canvas.height = height;
                        const context = canvas.getContext("2d", {willReadFrequently:true});
                        context.drawImage(video, 0, 0, width, height);
                        const pixels = context.getImageData(0, 0, width, height).data;
                        let sum = 0, nonBlack = 0, min = 255, max = 0;
                        for (let i=0; i<pixels.length; i+=4) {
                          const luma = (pixels[i]*0.2126)+(pixels[i+1]*0.7152)+(pixels[i+2]*0.0722);
                          sum += luma;
                          if (luma > 12) nonBlack += 1;
                          if (luma < min) min = luma;
                          if (luma > max) max = luma;
                        }
                        result.videoCanvas = {
                          width, height,
                          meanLuma: sum / Math.max(1, width*height),
                          nonBlackPixels: nonBlack,
                          minLuma: min, maxLuma: max
                        };
                        result.videoCanvasPngDataUrl = canvas.toDataURL("image/png");
                      } catch (error) {
                        result.videoCanvasError = String(error && error.message || error).slice(0,500);
                      }
                      return result;
                    }""")
                except Exception as exc:
                    browser_state = {"capture_error": type(exc).__name__ + ": " + str(exc)[:500]}
                canvas_data_url = browser_state.pop("videoCanvasPngDataUrl", None)
                return {
                    "pass": pass_name,
                    "requested_time": sample_time,
                    "capture_sha256": hashlib.sha256(screenshot_png).hexdigest(),
                    "browser": browser_state,
                    "video_canvas_png_data_url": canvas_data_url,
                }
            for frame_number, timestamp in enumerate(samples):
                frame_capture_telemetry.begin_frame(frame_number)
                page.evaluate(
                    "(arg) => {window.__lastFrameReady=null;window.__frameError=null;"
                    "document.getElementById('runtime').contentWindow.postMessage("
                    "{type:'film-runtime:render-frame',time:arg.time,frame:arg.frame},location.origin);}",
                    {"time": timestamp, "frame": frame_number},
                )
                page.wait_for_function("(frame) => window.__lastFrameReady === frame",
                                       arg=frame_number, timeout=20000)
                frame_error = page.evaluate("window.__frameError")
                _raise_for_external_scene_resources(blocked_external)
                _raise_for_scene_resource_failures(failed_project_resources)
                if frame_error:
                    raise _frame_capture_error(
                        "FRAME_RENDER_FAILED", f"时刻 {timestamp:.3f}s 绘制失败：{frame_error}", 422,
                        frame_capture_telemetry, frame_number,
                    )
                frame_pngs[timestamp] = page.locator("#runtime").screenshot(
                    animations="disabled", timeout=20000
                )
                if video_diagnostics_enabled:
                    forward_video_diagnostics[timestamp] = capture_video_diagnostic(
                        "forward", timestamp, frame_pngs[timestamp]
                    )
                    try:
                        runtime_box = page.locator("#runtime").bounding_box()
                        if runtime_box is None:
                            raise FilmRenderError("FRAME_CAPTURE_FAILED", "runtime iframe bounding box is unavailable", 500)
                        forward_parent_clip_pngs[timestamp] = page.screenshot(
                            clip=runtime_box, animations="disabled", timeout=20000
                        )
                    except Exception as exc:
                        forward_parent_clip_errors[timestamp] = type(exc).__name__ + ": " + str(exc)[:500]

            # A contact sheet is not accepted as deterministic evidence until the
            # same timestamps are visited in a different order and compared.
            for frame_number, timestamp in enumerate(reversed(samples), start=len(samples)):
                frame_capture_telemetry.begin_frame(frame_number)
                page.evaluate(
                    "(arg) => {window.__lastFrameReady=null;window.__frameError=null;"
                    "document.getElementById('runtime').contentWindow.postMessage("
                    "{type:'film-runtime:render-frame',time:arg.time,frame:arg.frame},location.origin);}",
                    {"time": timestamp, "frame": frame_number},
                )
                page.wait_for_function("(frame) => window.__lastFrameReady === frame",
                                       arg=frame_number, timeout=20000)
                frame_error = page.evaluate("window.__frameError")
                _raise_for_external_scene_resources(blocked_external)
                _raise_for_scene_resource_failures(failed_project_resources)
                if frame_error:
                    raise _frame_capture_error(
                        "FRAME_RENDER_FAILED", f"反序检查时刻 {timestamp:.3f}s 绘制失败：{frame_error}", 422,
                        frame_capture_telemetry, frame_number,
                    )
                repeated = page.locator("#runtime").screenshot(animations="disabled", timeout=20000)
                changed, total, frame_width, frame_height = _frame_diff_stats(frame_pngs[timestamp], repeated)
                allowed = max(16, int(total * 0.0005))
                parent_clip_repeated = None
                parent_clip_error = None
                if video_diagnostics_enabled:
                    try:
                        runtime_box = page.locator("#runtime").bounding_box()
                        if runtime_box is None:
                            raise FilmRenderError("FRAME_CAPTURE_FAILED", "runtime iframe bounding box is unavailable", 500)
                        parent_clip_repeated = page.screenshot(
                            clip=runtime_box, animations="disabled", timeout=20000
                        )
                    except Exception as exc:
                        parent_clip_error = type(exc).__name__ + ": " + str(exc)[:500]
                if video_diagnostics_enabled:
                    reverse_video_diagnostics = capture_video_diagnostic(
                        "reverse", timestamp, repeated
                    )
                    parent_clip_forward = forward_parent_clip_pngs.get(timestamp)
                    parent_clip_comparison = {
                        "forward_sha256": hashlib.sha256(parent_clip_forward).hexdigest()
                            if parent_clip_forward is not None else None,
                        "reverse_sha256": hashlib.sha256(parent_clip_repeated).hexdigest()
                            if parent_clip_repeated is not None else None,
                        "forward_error": forward_parent_clip_errors.get(timestamp),
                        "reverse_error": parent_clip_error,
                    }
                    if parent_clip_forward is not None and parent_clip_repeated is not None:
                        parent_changed, parent_total, _parent_width, _parent_height = _frame_diff_stats(
                            parent_clip_forward, parent_clip_repeated
                        )
                        parent_clip_comparison.update({
                            "changed_pixels": parent_changed,
                            "total_pixels": parent_total,
                            "allowed_pixels": max(16, int(parent_total * 0.0005)),
                        })
                    diagnostic_record = {
                        "timestamp": timestamp,
                        "changed_pixels": changed,
                        "total_pixels": total,
                        "allowed_pixels": allowed,
                        "channel_tolerance": 32,
                        "parent_page_clip": parent_clip_comparison,
                        "forward": forward_video_diagnostics.get(timestamp),
                        "reverse": reverse_video_diagnostics,
                    }
                    if video_diagnostic_dir is not None:
                        # Save independent decoded-frame captures for the known 4s sample.
                        # A canvas draw from <video> bypasses iframe/compositor screenshot capture.
                        for phase, phase_data in (
                            ("forward", diagnostic_record.get("forward")),
                            ("reverse", diagnostic_record.get("reverse")),
                        ):
                            data_url = (phase_data or {}).pop("video_canvas_png_data_url", None)
                            if timestamp == 4.0 and isinstance(data_url, str) and data_url.startswith("data:image/png;base64,"):
                                canvas_png = base64.b64decode(data_url.split(",", 1)[1])
                                (video_diagnostic_dir / f"look-{timestamp:.3f}-{phase}-video-canvas.png").write_bytes(
                                    canvas_png
                                )
                        trace_path = video_diagnostic_dir / f"look-{timestamp:.3f}.json"
                        trace_path.write_text(
                            json.dumps(diagnostic_record, ensure_ascii=False, indent=2, sort_keys=True) + "\\n",
                            encoding="utf-8",
                        )
                        if changed > allowed or parent_clip_comparison.get("changed_pixels", 0) > parent_clip_comparison.get("allowed_pixels", 0):
                            (video_diagnostic_dir / f"look-{timestamp:.3f}-forward.png").write_bytes(
                                frame_pngs[timestamp]
                            )
                            (video_diagnostic_dir / f"look-{timestamp:.3f}-reverse.png").write_bytes(repeated)
                            if parent_clip_forward is not None:
                                (video_diagnostic_dir / f"look-{timestamp:.3f}-forward-parent-clip.png").write_bytes(parent_clip_forward)
                            if parent_clip_repeated is not None:
                                (video_diagnostic_dir / f"look-{timestamp:.3f}-reverse-parent-clip.png").write_bytes(parent_clip_repeated)
                            with Image.open(BytesIO(frame_pngs[timestamp])) as first_image:
                                with Image.open(BytesIO(repeated)) as second_image:
                                    ImageChops.difference(
                                        first_image.convert("RGB"), second_image.convert("RGB")
                                    ).save(video_diagnostic_dir / f"look-{timestamp:.3f}-diff.png")
                    print("FILM_VIDEO_FRAME_DIAGNOSTIC=" + json.dumps(
                        diagnostic_record, ensure_ascii=False, sort_keys=True
                    ))
                if changed > allowed:
                    raise FilmRenderError(
                        "NON_DETERMINISTIC_FRAME",
                        f"look 时刻 {timestamp:.3f}s 重复绘制不一致：{changed}/{total} 像素超过通道差 32，"
                        f"允许 {allowed}；画布 {frame_width}×{frame_height}。",
                        422,
                    )
            browser.close()
            browser = None
        return {"frame_pngs": frame_pngs, "determinism_samples": len(samples)}
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if media_server is not None:
            try:
                media_server.shutdown()
                media_server.server_close()
            except Exception:
                pass


def look_project_film(project_id: str, expected_revision: str | None = None,
                      times: list[float] | None = None, *,
                      include_scopes: bool = False,
                      publish_sheet: bool = True,
                      include_frame_pngs: bool = False) -> dict:
    """Render a visual contact sheet and re-check sample timestamps in reverse order.

    This is the agent-facing fast feedback loop. It renders the authoritative
    film.html through the same browser runtime as MP4 export, but does not encode
    a complete video or touch CompositionIR.
    """
    if (not isinstance(include_scopes, bool) or not isinstance(publish_sheet, bool)
            or not isinstance(include_frame_pngs, bool)):
        raise FilmRenderError("INVALID_LOOK_OPTIONS", "look 选项必须是布尔值。", 422)
    pid = fd.validate_project_id(project_id)
    _validated_project_root(pid)
    state = fd.read_project_film(pid)
    if not state.get("exists"):
        raise FilmRenderError("FILM_NOT_INITIALIZED", "当前项目尚未初始化 film.html。", 409)
    revision = state["rev"]
    if expected_revision and expected_revision != revision:
        raise FilmRenderError(
            "REVISION_CONFLICT",
            f"影片文档已变化：提交版本 {expected_revision}，当前版本 {revision}；请重新载入后再 look。",
            409,
        )
    doc = state["doc"]
    width, height = int(doc["stage"]["width"]), int(doc["stage"]["height"])
    if not 16 <= width <= MAX_STAGE_EDGE or not 16 <= height <= MAX_STAGE_EDGE:
        raise FilmRenderError("INVALID_STAGE_SIZE", f"画布尺寸 {width}×{height} 不在可检查范围内。", 422)
    payload = fd.film_payload(pid, state)
    clips = [clip for track in payload["tracks"] for clip in track["clips"]]
    if not clips:
        raise FilmRenderError("EMPTY_FILM", "影片文档没有片段，无法生成 look 接触表。", 422)
    if any(clip.get("duration") is None for clip in clips):
        missing = [clip["id"] for clip in clips if clip.get("duration") is None]
        raise FilmRenderError("SOURCE_RANGE_REQUIRED", "以下片段缺少明确源区间：" + "、".join(missing[:12]), 422)
    duration = max(float(clip.get("end") or 0) for clip in clips)
    if not math.isfinite(duration) or duration <= 0 or duration > MAX_RENDER_SECONDS:
        raise FilmRenderError("DURATION_LIMIT", f"影片时长必须大于 0 且不超过 {MAX_RENDER_SECONDS} 秒。", 422)
    for track in doc["tracks"]:
        for clip in track["clips"]:
            if clip["tag"] == "iframe":
                src = str(clip["attrs"].get("src") or "").split("#", 1)[0].replace("\\", "/")
                if not src.lower().endswith((".html", ".htm")):
                    raise FilmRenderError(
                        "UNSUPPORTED_IFRAME_SOURCE",
                        f"iframe 片段 {clip['id']} 必须引用工程内的 .html/.htm 镜头页面。",
                        422,
                    )

    if times is None:
        candidates = [0.0, duration * 0.25, duration * 0.5, duration * 0.75, max(0.0, duration - 1 / FPS_DEFAULT)]
    else:
        candidates = [float(value) for value in times]
    samples = sorted(set(round(value, 6) for value in candidates))
    if not samples or len(samples) > MAX_LOOK_SAMPLES:
        raise FilmRenderError("INVALID_LOOK_TIMES", "look 至少需要 1 个、至多 24 个检查时刻。", 422)
    if include_scopes and len(samples) != 1:
        raise FilmRenderError("INVALID_SCOPE_TIMES", "Scopes 一次只分析一个明确时间点。", 422)
    if any(not math.isfinite(value) or value < 0 or value >= duration for value in samples):
        raise FilmRenderError("INVALID_LOOK_TIMES", f"look 检查时刻必须位于 [0, {duration:.3f}) 秒内。", 422)

    if publish_sheet:
        _look_cache_dir(pid, create=True)

    snapshot_temp = tempfile.TemporaryDirectory(prefix="film-look-resources-")
    try:
        resource_snapshot = _snapshot_project_resources(pid, doc, Path(snapshot_temp.name) / "resources")
        _validate_source_ranges(pid, doc, resource_snapshot)

        def build_look_payload(base_url: str) -> dict:
            runtime_payload = _runtime_payload(pid, state, base_url, resource_snapshot)
            runtime_payload["render_css"] = _style_blocks(doc.get("head_html", ""))
            return runtime_payload

        capture = _capture_runtime_samples(
            project_id=pid,
            revision=revision,
            width=width,
            height=height,
            samples=samples,
            resource_snapshot=resource_snapshot,
            runtime_payload_factory=build_look_payload,
            server_thread_name="film-look-media",
        )
        frame_pngs = capture["frame_pngs"]
        determinism_samples = capture["determinism_samples"]

        scopes_result = None
        if include_scopes:
            from video_director.film_scopes import analyze_png
            scopes_result = analyze_png(frame_pngs[samples[0]])

        from PIL import ImageDraw
        from PIL import ImageOps
        cell_width, image_height, label_height = (
            LOOK_CELL_WIDTH, LOOK_IMAGE_HEIGHT, LOOK_LABEL_HEIGHT)
        # Three samples fit on one row at native preview scale; longer films
        # wrap to additional rows without making each thumbnail too small.
        columns = min(LOOK_MAX_COLUMNS, len(samples))
        rows = int(math.ceil(len(samples) / columns))
        sheet = Image.new("RGB", (columns * cell_width, rows * (image_height + label_height)), (24, 24, 24))
        draw = ImageDraw.Draw(sheet)
        for index, timestamp in enumerate(samples):
            with Image.open(BytesIO(frame_pngs[timestamp])) as source:
                thumbnail = ImageOps.contain(source.convert("RGB"), (cell_width, image_height))
            x = (index % columns) * cell_width
            y = (index // columns) * (image_height + label_height)
            sheet.paste(thumbnail, (x + (cell_width - thumbnail.width) // 2,
                                    y + (image_height - thumbnail.height) // 2))
            draw.text((x + 8, y + image_height + 6),
                      f"t={timestamp:.3f}s  revision={revision[:12]}", fill=(235, 235, 235))
        # A look result is a preview of one immutable film revision. Do not
        # publish its contact sheet if the authoritative document changed while
        # Chromium was sampling frames.
        # Keep the revision check and contact-sheet publication in the same
        # project transaction as Studio/CLI edits. The temporary PNG is written
        # inside the validated project root, never through an unverified cache.
        with fd.project_lock(pid):
            try:
                resource_snapshot.validate_sources()
            except ResourceSnapshotError as exc:
                raise FilmRenderError("RESOURCE_REVISION_CONFLICT", str(exc), 409) from exc
            after = fd.read_project_film(pid)
            if after.get("rev") != revision:
                raise FilmRenderError(
                    "REVISION_CONFLICT",
                    "look 检查期间影片文档已变化；旧 revision 的预览接触表未发布。请重新载入最新版本后再检查。",
                    409,
                )
            output = _publish_contact_sheet_locked(pid, sheet, revision) if publish_sheet else None
        result = {
            "ok": True,
            "project_id": pid,
            "revision": revision,
            "duration": duration,
            "sample_times": samples,
            "image_path": str(output) if output is not None else None,
            "scopes": scopes_result,
            "resource_snapshot": resource_snapshot.report(),
            "determinism_status": "PASS",
            "determinism_samples": len(samples),
        }
        if include_frame_pngs:
            # Internal single-frame capture path; unpublished contact sheets keep
            # the full runtime screenshot for each sampled timestamp.
            result["frame_pngs"] = dict(frame_pngs)
        return result
    except FilmRenderError:
        raise
    except Exception as exc:
        raise FilmRenderError("FILM_LOOK_FAILED", f"look 检查失败：{exc}", 500) from exc
    finally:
        snapshot_temp.cleanup()


def _capture_clip_title(clip: dict) -> str | None:
    value = (clip.get("attrs") or {}).get("title")
    return value if isinstance(value, str) and value else None


def capture_film_frame(project_id: str, expected_revision: str, time: float, *,
                       clip_id: str | None = None) -> dict:
    """Capture one exact Film Runtime frame without publishing a contact sheet.

    This is the Screening single-frame path: it reuses ``look_project_film``'s
    Chromium runtime, resource snapshot, revision re-check and determinism
    check, and exposes the already-captured runtime screenshot instead of a
    contact-sheet thumbnail.  Clip activity is resolved from the authoritative
    FilmDocument, never from browser timeline state.
    """
    pid = fd.validate_project_id(project_id)
    if not isinstance(expected_revision, str) or not expected_revision.strip():
        raise FilmRenderError(
            "EXPECTED_REVISION_REQUIRED", "截帧需要明确的影片版本。", 422)
    revision = expected_revision.strip()
    if (isinstance(time, bool) or not isinstance(time, (int, float))
            or not math.isfinite(float(time))):
        raise FilmRenderError("INVALID_CAPTURE_TIME", "截帧时间必须是有限数字。", 422)
    sample = round(float(time), 6)

    _validated_project_root(pid)
    state = fd.read_project_film(pid)
    if not state.get("exists"):
        raise FilmRenderError("FILM_NOT_INITIALIZED", "当前项目尚未初始化 film.html。", 409)
    if state["rev"] != revision:
        raise FilmRenderError(
            "REVISION_CONFLICT",
            f"影片文档已变化：提交版本 {revision}，当前版本 {state['rev']}；请重新载入后再截帧。",
            409,
        )
    # Build the clip list from the already-read FilmDocument state without
    # calling fd.film_payload(): film_payload reads the project manifest via
    # project_manifest.read_project_manifest(), which acquires project_lock and
    # creates plans/project.lock even when this capture is later rejected.
    clips = []
    for track in (state.get("doc") or {}).get("tracks", []) or []:
        for clip in track.get("clips", []) or []:
            attrs = clip.get("attrs") or {}
            clips.append({
                "id": str(clip.get("id") or ""),
                "tag": str(clip.get("tag") or ""),
                "attrs": attrs,
                "at": float(attrs.get("at", 0) or 0),
                "duration": fd.clip_duration(clip),
                "end": fd.clip_end(clip),
            })
    if not clips:
        raise FilmRenderError("EMPTY_FILM", "影片文档没有片段，无法截取画面。", 422)
    missing = [clip["id"] for clip in clips if clip.get("duration") is None]
    if missing:
        raise FilmRenderError(
            "SOURCE_RANGE_REQUIRED", "以下片段缺少明确源区间：" + "、".join(missing[:12]), 422)
    duration = max(float(clip.get("end") or 0) for clip in clips)
    if not math.isfinite(duration) or duration <= 0:
        raise FilmRenderError("DURATION_LIMIT", "影片时长必须大于 0。", 422)
    if sample < 0 or sample >= duration:
        raise FilmRenderError(
            "INVALID_CAPTURE_TIME",
            f"截帧时间必须位于 [0, {duration:.3f}) 秒内。",
            422,
        )

    visual = [clip for clip in clips if clip["tag"] in VISUAL_CLIP_TAGS]
    active = [
        clip for clip in visual
        if float(clip["at"]) <= sample < float(clip["end"])
    ]
    active_info = [
        {"clip_id": clip["id"], "kind": clip["tag"], "title": _capture_clip_title(clip)}
        for clip in active
    ]
    primary = active[0] if len(active) == 1 else None
    if clip_id is not None:
        if not isinstance(clip_id, str) or not clip_id.strip():
            raise FilmRenderError("INVALID_CLIP_ID", "clip_id 不能为空。", 422)
        target_id = clip_id.strip()
        matches = [clip for clip in clips if clip["id"] == target_id]
        if not matches:
            raise FilmRenderError(
                "CLIP_NOT_FOUND", f"片段 {target_id} 不在当前影片文档中。", 422)
        if len(matches) > 1:
            raise FilmRenderError(
                "CLIP_AMBIGUOUS", f"片段 ID {target_id} 在影片文档中不唯一。", 422)
        primary = matches[0]
        if primary["tag"] not in VISUAL_CLIP_TAGS:
            raise FilmRenderError(
                "CLIP_NOT_VISUAL", f"片段 {target_id} 不是可见画面片段。", 422)
        if not (float(primary["at"]) <= sample < float(primary["end"])):
            raise FilmRenderError(
                "CLIP_NOT_ACTIVE",
                f"片段 {target_id} 在 {sample:.3f}s 不是活动片段。",
                422,
            )

    look = look_project_film(
        pid,
        expected_revision=revision,
        times=[sample],
        publish_sheet=False,
        include_frame_pngs=True,
    )
    png_bytes = look["frame_pngs"].get(sample)
    if not isinstance(png_bytes, bytes) or not png_bytes:
        raise FilmRenderError(
            "FRAME_CAPTURE_FAILED", "look 未返回请求时刻的画面字节。", 500)
    primary_info = {
        "clip_id": primary["id"],
        "kind": primary["tag"],
        "title": _capture_clip_title(primary),
    } if primary is not None else {"clip_id": None, "kind": None, "title": None}
    return {
        "ok": True,
        "project_id": pid,
        "revision": look["revision"],
        "time": sample,
        "duration": duration,
        "png_bytes": png_bytes,
        "sha256": hashlib.sha256(png_bytes).hexdigest(),
        "resource_snapshot": look["resource_snapshot"],
        "active_clip_id": primary_info["clip_id"],
        "active_clip_kind": primary_info["kind"],
        "active_clip_title": primary_info["title"],
        "active_clips": active_info,
        "sample_times": look["sample_times"],
        "determinism_status": look["determinism_status"],
    }

