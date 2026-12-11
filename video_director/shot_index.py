"""Deterministic FFmpeg shot indexing with content-addressed local caching.

This module indexes visual cuts only. It does not perform semantic analysis,
embedding, or native video-temporal understanding.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import subprocess
import tempfile
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

from video_director.prober import _resolve_ffmpeg, _resolve_ffprobe

ALGORITHM_VERSION = "ffmpeg-scene-select-v1"
CACHE_SCHEMA_VERSION = 3
DEFAULT_SCENE_THRESHOLD = 0.35
DEFAULT_MIN_SHOT_DURATION = 0.5
DEFAULT_KEYFRAME_WIDTH = 640
_SCENE_TIME_RE = re.compile(r"pts_time:\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)")


class ShotIndexError(RuntimeError):
    """A structured failure while probing, detecting, or extracting shots."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class Shot:
    index: int
    start: float
    end: float
    keyframe_timestamp: float
    keyframe_path: str

    @property
    def duration(self) -> float:
        return round(self.end - self.start, 6)


@dataclass(frozen=True)
class ShotIndex:
    asset_sha256: str
    cache_key: str
    duration: float
    shots: tuple[Shot, ...]
    cache_hit: bool = False

    def to_dict(self) -> dict:
        return {
            "schema_version": CACHE_SCHEMA_VERSION,
            "algorithm_version": ALGORITHM_VERSION,
            "asset_sha256": self.asset_sha256,
            "cache_key": self.cache_key,
            "duration": self.duration,
            "shots": [asdict(shot) | {"duration": shot.duration} for shot in self.shots],
            "cache_hit": self.cache_hit,
        }


def _file_identity(metadata) -> tuple:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _sha256_file(
    path: Path, chunk_size: int = 1024 * 1024, *,
    error_code: str = "SOURCE_UNREADABLE",
    allow_symlink: bool = True,
) -> str:
    """Hash one stable file descriptor, rejecting path swaps and in-place writes.

    Source media paths preserve the existing symlink-following behavior. Cache
    keyframes pass allow_symlink=False because cache entries must be regular
    files inside the validated cache namespace.
    """
    digest = hashlib.sha256()
    descriptor = None
    try:
        before = path.stat() if allow_symlink else path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise OSError("file is not a regular file")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        if not allow_symlink:
            flags |= getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(os.fspath(path), flags)
        opened = os.fstat(descriptor)
        opened_identity = _file_identity(opened)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_ino == 0
            or opened_identity != _file_identity(before)
        ):
            raise OSError("file path changed while opening")

        current = path.stat() if allow_symlink else path.lstat()
        if _file_identity(current) != opened_identity:
            raise OSError("file path changed while opening")

        with os.fdopen(descriptor, "rb") as handle:
            descriptor = None
            for chunk in iter(lambda: handle.read(chunk_size), b""):
                digest.update(chunk)
            after = os.fstat(handle.fileno())

        current = path.stat() if allow_symlink else path.lstat()
        if (
            not stat.S_ISREG(after.st_mode)
            or not stat.S_ISREG(current.st_mode)
            or _file_identity(after) != opened_identity
            or _file_identity(current) != opened_identity
        ):
            raise OSError("file changed while hashing")
    except OSError as exc:
        raise ShotIndexError(error_code, f"无法读取稳定文件：{exc}") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
    return digest.hexdigest()


def _run(
    command: list[str], *, timeout: int = 300, text: bool = True,
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            command,
            capture_output=True,
            text=text,
            encoding="utf-8" if text else None,
            errors="replace" if text else None,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ShotIndexError("FFMPEG_TIMEOUT", f"媒体处理超时（{timeout}s）") from exc
    except OSError as exc:
        raise ShotIndexError("FFMPEG_UNAVAILABLE", f"无法启动媒体工具：{exc}") from exc


def _tool_version(executable: str, *, tool_name: str = "FFmpeg") -> str:
    result = _run([executable, "-version"], timeout=15)
    if result.returncode != 0:
        error_code = "FFPROBE_UNAVAILABLE" if tool_name == "FFprobe" else "FFMPEG_UNAVAILABLE"
        raise ShotIndexError(error_code, (result.stderr or "").strip()[:300])
    first_line = (result.stdout or result.stderr).splitlines()
    if not first_line:
        error_code = "FFPROBE_VERSION_UNKNOWN" if tool_name == "FFprobe" else "FFMPEG_VERSION_UNKNOWN"
        raise ShotIndexError(error_code, f"{tool_name} 未返回版本信息")
    return first_line[0].strip()


def _probe_duration(media: Path, ffprobe: Optional[str], ffmpeg: str) -> float:
    if ffprobe:
        result = _run([
            ffprobe, "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(media),
        ], timeout=60)
        if result.returncode != 0:
            raise ShotIndexError("FFPROBE_FAILED", (result.stderr or "")[:500])
        raw = (result.stdout or "").strip().splitlines()
        try:
            duration = float(raw[-1])
        except (IndexError, ValueError) as exc:
            raise ShotIndexError("DURATION_UNKNOWN", "ffprobe 未返回有效视频时长") from exc
    else:
        result = _run([ffmpeg, "-hide_banner", "-i", str(media)], timeout=60)
        match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", result.stderr or "")
        if not match:
            raise ShotIndexError("DURATION_UNKNOWN", "ffmpeg 未返回有效视频时长")
        hours, minutes, seconds = match.groups()
        duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    if not math.isfinite(duration) or duration <= 0:
        raise ShotIndexError("DURATION_INVALID", f"视频时长无效：{duration!r}")
    return round(duration, 6)


def _detect_cut_times(
    media: Path, ffmpeg: str, threshold: float, duration: float,
) -> list[float]:
    filter_expr = f"select='gt(scene,{threshold:.6f})',showinfo"
    result = _run([
        ffmpeg, "-hide_banner", "-i", str(media), "-vf", filter_expr,
        "-an", "-f", "null", "-",
    ])
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[:600]
        raise ShotIndexError("SCENE_DETECTION_FAILED", detail or "FFmpeg 场景检测失败")
    output = (result.stderr or "") + "\n" + (result.stdout or "")
    times = []
    for raw in _SCENE_TIME_RE.findall(output):
        value = float(raw)
        if math.isfinite(value) and 0 < value < duration:
            times.append(round(value, 6))
    return sorted(set(times))


def _build_boundaries(
    cut_times: list[float], duration: float, min_shot_duration: float,
) -> list[float]:
    boundaries = [0.0]
    for timestamp in sorted(cut_times):
        if timestamp - boundaries[-1] < min_shot_duration:
            continue
        if duration - timestamp < min_shot_duration:
            continue
        boundaries.append(round(timestamp, 6))
    boundaries.append(round(duration, 6))
    return boundaries


def _extract_keyframe(
    media: Path, ffmpeg: str, timestamp: float, width: int, destination: Path,
) -> None:
    _ensure_cache_directory(destination.parent, parents=True)
    _ensure_cache_file(destination)
    descriptor: Optional[int] = None
    temporary: Optional[Path] = None
    try:
        # FFmpeg must never open a path inside the cache namespace. Capture the
        # encoded JPEG over stdout so a directory symlink/junction race during
        # decoding cannot redirect the child process' output outside the cache.
        result = _run([
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{timestamp:.6f}", "-i", str(media),
            "-frames:v", "1", "-vf",
            f"scale={width}:-2:force_original_aspect_ratio=decrease",
            "-q:v", "2", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
        ], timeout=120, text=False)
        output = result.stdout
        if result.returncode != 0 or not isinstance(output, bytes) or not output:
            raw_detail = result.stderr or output or b""
            detail = (
                raw_detail.decode("utf-8", "replace")
                if isinstance(raw_detail, bytes)
                else str(raw_detail)
            ).strip()[:400]
            raise ShotIndexError(
                "KEYFRAME_EXTRACTION_FAILED",
                detail or f"关键帧提取失败：{timestamp:.3f}s",
            )

        # Revalidate after FFmpeg exits and before creating any cache entry.
        _ensure_cache_path_has_no_redirects(destination.parent)
        _ensure_cache_file(destination)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{destination.stem}.{os.getpid()}.",
            suffix=".tmp.jpg",
            dir=str(destination.parent),
        )
        temporary = Path(temporary_name)

        # Bind the temporary pathname to the file created by mkstemp. Checking
        # only that both entries are regular files misses a replacement with a
        # different ordinary file.
        _ensure_cache_path_has_no_redirects(destination.parent)
        opened = os.fstat(descriptor)
        current = temporary.lstat()
        opened_version = (
            opened.st_dev, opened.st_ino, opened.st_size,
            opened.st_mtime_ns, opened.st_ctime_ns,
        )
        current_version = (
            current.st_dev, current.st_ino, current.st_size,
            current.st_mtime_ns, current.st_ctime_ns,
        )
        if (
            not stat.S_ISREG(opened.st_mode)
            or not stat.S_ISREG(current.st_mode)
            or opened.st_ino == 0
            or opened_version != current_version
        ):
            raise ShotIndexError(
                "CACHE_PATH_UNSAFE",
                "关键帧临时文件路径与创建时的文件描述符不一致",
            )

        with os.fdopen(descriptor, "wb") as handle:
            descriptor = None
            handle.write(output)
            handle.flush()
            os.fsync(handle.fileno())
            after = os.fstat(handle.fileno())
            _ensure_cache_path_has_no_redirects(destination.parent)
            current = temporary.lstat()
            after_version = (
                after.st_dev, after.st_ino, after.st_size,
                after.st_mtime_ns, after.st_ctime_ns,
            )
            current_version = (
                current.st_dev, current.st_ino, current.st_size,
                current.st_mtime_ns, current.st_ctime_ns,
            )
            if (
                not stat.S_ISREG(after.st_mode)
                or not stat.S_ISREG(current.st_mode)
                or after.st_ino == 0
                or (after.st_dev, after.st_ino) != (opened.st_dev, opened.st_ino)
                or after_version != current_version
            ):
                raise ShotIndexError(
                    "CACHE_PATH_UNSAFE",
                    "关键帧临时文件在写入期间被替换或修改",
                )

        # Check both namespace and destination immediately before publication.
        _ensure_cache_path_has_no_redirects(destination.parent)
        _ensure_cache_file(destination)
        _ensure_cache_file(temporary)
        current = temporary.lstat()
        current_version = (
            current.st_dev, current.st_ino, current.st_size,
            current.st_mtime_ns, current.st_ctime_ns,
        )
        if not stat.S_ISREG(current.st_mode) or current_version != after_version:
            raise ShotIndexError(
                "CACHE_PATH_UNSAFE",
                "关键帧临时文件在发布前发生变化",
            )
        os.replace(temporary, destination)
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass



def _cache_key(
    asset_sha256: str, ffmpeg_version: str, threshold: float,
    min_shot_duration: float, keyframe_width: int,
    ffprobe_version: Optional[str] = None,
) -> str:
    fingerprint = {
        "algorithm_version": ALGORITHM_VERSION,
        "asset_sha256": asset_sha256,
        "ffmpeg_version": ffmpeg_version,
        "ffprobe_version": ffprobe_version,
        "scene_threshold": threshold,
        "min_shot_duration": min_shot_duration,
        "keyframe_policy": f"midpoint-width-{keyframe_width}-v1",
    }
    encoded = json.dumps(fingerprint, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _is_cache_redirect(path: Path) -> bool:
    """Reject symlinks and Windows reparse points, including directory junctions."""
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ShotIndexError(
            "CACHE_PATH_UNSAFE", f"Cannot inspect cache path {path}: {exc}"
        ) from exc
    if stat.S_ISLNK(metadata.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if getattr(metadata, "st_file_attributes", 0) & reparse_flag:
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def _ensure_cache_path_has_no_redirects(path: Path) -> None:
    """Reject redirected ancestors as well as a redirected cache leaf.

    Checking only the cache root itself is insufficient: an ordinary directory
    below a symlink/Junction parent still resolves outside the caller's intended
    cache location. Walk the absolute path component-by-component without
    resolving it, so each reparse point is detected before traversing further.
    """
    absolute = Path(os.path.abspath(os.fspath(path)))
    if not absolute.anchor:
        raise ShotIndexError(
            "CACHE_PATH_UNSAFE", f"Cache path is not absolute after normalization: {path}"
        )
    current = Path(absolute.anchor)
    for component in absolute.parts[1:]:
        current = current / component
        if _is_cache_redirect(current):
            raise ShotIndexError(
                "CACHE_PATH_UNSAFE",
                f"Cache path cannot traverse a symlink or reparse point: {current}",
            )


def _ensure_cache_directory(path: Path, *, parents: bool = False) -> None:
    _ensure_cache_path_has_no_redirects(path)
    try:
        path.mkdir(parents=parents, exist_ok=True)
    except OSError as exc:
        raise ShotIndexError(
            "CACHE_PATH_UNSAFE", f"Cannot safely create cache directory {path}: {exc}"
        ) from exc
    _ensure_cache_path_has_no_redirects(path)
    if not path.is_dir():
        raise ShotIndexError(
            "CACHE_PATH_UNSAFE", f"Cache path is not a regular directory: {path}"
        )


def _ensure_cache_file(path: Path) -> None:
    _ensure_cache_path_has_no_redirects(path)
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ShotIndexError(
            "CACHE_PATH_UNSAFE", f"Cannot inspect cache file {path}: {exc}"
        ) from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise ShotIndexError(
            "CACHE_PATH_UNSAFE", f"Cache entry is not a regular file: {path}"
        )


def _ensure_cache_frames_are_local(frame_dir: Path) -> None:
    _ensure_cache_path_has_no_redirects(frame_dir)
    try:
        entries = list(frame_dir.iterdir())
    except OSError as exc:
        raise ShotIndexError(
            "CACHE_PATH_UNSAFE", f"Cannot inspect frame directory {frame_dir}: {exc}"
        ) from exc
    for entry in entries:
        if _is_cache_redirect(entry):
            raise ShotIndexError(
                "CACHE_PATH_UNSAFE",
                f"Frame entry cannot be a symlink or reparse point: {entry}",
            )
        try:
            metadata = entry.lstat()
        except OSError as exc:
            raise ShotIndexError(
                "CACHE_PATH_UNSAFE", f"Cannot inspect frame entry {entry}: {exc}"
            ) from exc
        if not stat.S_ISREG(metadata.st_mode):
            raise ShotIndexError(
                "CACHE_PATH_UNSAFE", f"Frame entry is not a regular file: {entry}"
            )


def _finite_json_number(value: object) -> Optional[float]:
    """Return a finite JSON number; reject booleans, strings and overflow."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None



def _read_cache_text_verified(path: Path) -> str:
    """Read only the same regular index-file version validated before and after I/O."""
    _ensure_cache_path_has_no_redirects(path)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ShotIndexError("CACHE_PATH_UNSAFE", "Shot index is not a regular file")
    before_version = (
        before.st_dev, before.st_ino, before.st_size,
        before.st_mtime_ns, before.st_ctime_ns,
    )
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(os.fspath(path), flags)
    try:
        opened = os.fstat(descriptor)
        opened_version = (
            opened.st_dev, opened.st_ino, opened.st_size,
            opened.st_mtime_ns, opened.st_ctime_ns,
        )
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_ino == 0
            or opened_version != before_version
        ):
            raise ShotIndexError(
                "CACHE_PATH_UNSAFE", "Shot index path changed while opening"
            )
        _ensure_cache_path_has_no_redirects(path)
        current = path.lstat()
        current_version = (
            current.st_dev, current.st_ino, current.st_size,
            current.st_mtime_ns, current.st_ctime_ns,
        )
        if not stat.S_ISREG(current.st_mode) or current_version != opened_version:
            raise ShotIndexError(
                "CACHE_PATH_UNSAFE", "Shot index path changed while reading"
            )
        with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
            descriptor = -1
            content = handle.read()
            after = os.fstat(handle.fileno())
        _ensure_cache_path_has_no_redirects(path)
        current = path.lstat()
        after_version = (
            after.st_dev, after.st_ino, after.st_size,
            after.st_mtime_ns, after.st_ctime_ns,
        )
        current_version = (
            current.st_dev, current.st_ino, current.st_size,
            current.st_mtime_ns, current.st_ctime_ns,
        )
        if (
            not stat.S_ISREG(after.st_mode)
            or not stat.S_ISREG(current.st_mode)
            or after_version != opened_version
            or current_version != opened_version
        ):
            raise ShotIndexError(
                "CACHE_PATH_UNSAFE", "Shot index changed while reading"
            )
        return content
    finally:
        if descriptor >= 0:
            os.close(descriptor)



def _sha256_cache_frame_verified(path: Path) -> str:
    """Hash only the regular cache frame bound to the validated filesystem identity."""
    _ensure_cache_path_has_no_redirects(path)
    try:
        before = path.lstat()
    except OSError as exc:
        raise ShotIndexError(
            "CACHE_FRAME_UNREADABLE", f"无法检查关键帧缓存：{exc}"
        ) from exc
    if not stat.S_ISREG(before.st_mode):
        raise ShotIndexError(
            "CACHE_PATH_UNSAFE", "关键帧缓存不是普通文件"
        )

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(os.fspath(path), flags)
    try:
        opened = os.fstat(descriptor)
        opened_version = (
            opened.st_dev, opened.st_ino, opened.st_size,
            opened.st_mtime_ns, opened.st_ctime_ns,
        )
        before_version = (
            before.st_dev, before.st_ino, before.st_size,
            before.st_mtime_ns, before.st_ctime_ns,
        )
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_ino == 0
            or opened_version != before_version
            or opened.st_size <= 0
        ):
            raise ShotIndexError(
                "CACHE_PATH_UNSAFE", "关键帧缓存路径在打开期间发生替换"
            )

        _ensure_cache_path_has_no_redirects(path)
        current = path.lstat()
        if (
            not stat.S_ISREG(current.st_mode)
            or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
        ):
            raise ShotIndexError(
                "CACHE_PATH_UNSAFE", "关键帧缓存路径在读取期间发生替换"
            )

        digest = hashlib.sha256()
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
            after = os.fstat(handle.fileno())

        _ensure_cache_path_has_no_redirects(path)
        current = path.lstat()
        after_version = (
            after.st_dev, after.st_ino, after.st_size,
            after.st_mtime_ns, after.st_ctime_ns,
        )
        current_version = (
            current.st_dev, current.st_ino, current.st_size,
            current.st_mtime_ns, current.st_ctime_ns,
        )
        if (
            not stat.S_ISREG(after.st_mode)
            or not stat.S_ISREG(current.st_mode)
            or after_version != opened_version
            or current_version != opened_version
        ):
            raise ShotIndexError(
                "CACHE_PATH_UNSAFE", "关键帧缓存读取期间内容或路径发生变化"
            )
        return digest.hexdigest()
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _index_payload_sha256(payload: dict) -> str:
    """Hash canonical shot-index metadata, excluding its own digest."""
    unsigned = {key: value for key, value in payload.items() if key != "index_sha256"}
    canonical = json.dumps(
        unsigned,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _read_cache(index_path: Path, frame_dir: Path, asset_sha256: str, cache_key: str) -> Optional[ShotIndex]:
    try:
        data = json.loads(_read_cache_text_verified(index_path))
        if not isinstance(data, dict):
            return None
        stored_index_sha256 = data.get("index_sha256")
        if (
            not isinstance(stored_index_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", stored_index_sha256) is None
            or _index_payload_sha256(data) != stored_index_sha256
        ):
            return None
        if (
            type(data.get("schema_version")) is not int
            or data.get("schema_version") != CACHE_SCHEMA_VERSION
            or data.get("algorithm_version") != ALGORITHM_VERSION
            or data.get("asset_sha256") != asset_sha256
            or data.get("cache_key") != cache_key
            or not isinstance(data.get("shots"), list)
        ):
            return None
        duration_value = _finite_json_number(data.get("duration"))
        if duration_value is None:
            return None
        shots = []
        for item in data["shots"]:
            if not isinstance(item, dict):
                return None
            index_value = item.get("index")
            if isinstance(index_value, bool) or not isinstance(index_value, int):
                return None
            time_values = (
                _finite_json_number(item.get("start")),
                _finite_json_number(item.get("end")),
                _finite_json_number(item.get("keyframe_timestamp")),
            )
            if any(value is None for value in time_values):
                return None
            name = item.get("keyframe_file")
            if not isinstance(name, str) or Path(name).name != name:
                return None
            frame = frame_dir / name
            frame_sha256 = item.get("keyframe_sha256")
            if (
                not isinstance(frame_sha256, str)
                or re.fullmatch(r"[0-9a-f]{64}", frame_sha256) is None
            ):
                return None
            if _sha256_cache_frame_verified(frame) != frame_sha256:
                return None
            shots.append(Shot(
                index=index_value,
                start=time_values[0],
                end=time_values[1],
                keyframe_timestamp=time_values[2],
                keyframe_path=str(frame),
            ))
        duration = duration_value
        if not math.isfinite(duration) or duration <= 0 or not shots:
            return None
        previous_end = 0.0
        for expected_index, shot in enumerate(shots):
            if (
                shot.index != expected_index
                or not math.isfinite(shot.start) or not math.isfinite(shot.end)
                or not math.isfinite(shot.keyframe_timestamp)
                or abs(shot.start - previous_end) > 1e-5
                or shot.end <= shot.start
                or shot.end > duration + 1e-5
                or not shot.start <= shot.keyframe_timestamp <= shot.end
                or abs(
                    shot.keyframe_timestamp
                    - round((shot.start + shot.end) / 2.0, 6)
                ) > 1e-5
            ):
                return None
            previous_end = shot.end
        if abs(shots[0].start) > 1e-5 or abs(shots[-1].end - duration) > 1e-5:
            return None
        return ShotIndex(asset_sha256, cache_key, duration, tuple(shots), True)
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError, ShotIndexError):
        return None


def _write_cache(index_path: Path, payload: dict) -> None:
    # Keep this low-level publisher safe even when called outside the normal
    # build/load path. A parent symlink or Windows junction must never redirect
    # the cache write into another directory.
    _ensure_cache_directory(index_path.parent, parents=True)
    _ensure_cache_file(index_path)
    fd = -1
    temporary: Optional[Path] = None
    try:
        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{index_path.stem}-", suffix=".tmp", dir=str(index_path.parent)
        )
        temporary = Path(temporary_name)

        # Bind the temporary namespace entry to the descriptor returned by
        # mkstemp. A regular-file replacement is not a symlink, but must not
        # be published as if it contained the bytes written through this fd.
        _ensure_cache_path_has_no_redirects(index_path.parent)
        opened = os.fstat(fd)
        current = temporary.lstat()
        opened_version = (
            opened.st_dev, opened.st_ino, opened.st_size,
            opened.st_mtime_ns, opened.st_ctime_ns,
        )
        current_version = (
            current.st_dev, current.st_ino, current.st_size,
            current.st_mtime_ns, current.st_ctime_ns,
        )
        if (
            not stat.S_ISREG(opened.st_mode)
            or not stat.S_ISREG(current.st_mode)
            or opened.st_ino == 0
            or opened_version != current_version
        ):
            raise ShotIndexError(
                "CACHE_PATH_UNSAFE",
                "缓存临时文件路径与创建时的文件描述符不一致",
            )

        with os.fdopen(fd, "w", encoding="utf-8", newline="\\n") as handle:
            fd = -1
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
            after = os.fstat(handle.fileno())
            _ensure_cache_path_has_no_redirects(index_path.parent)
            current = temporary.lstat()
            after_version = (
                after.st_dev, after.st_ino, after.st_size,
                after.st_mtime_ns, after.st_ctime_ns,
            )
            current_version = (
                current.st_dev, current.st_ino, current.st_size,
                current.st_mtime_ns, current.st_ctime_ns,
            )
            if (
                not stat.S_ISREG(after.st_mode)
                or not stat.S_ISREG(current.st_mode)
                or after.st_ino == 0
                or (after.st_dev, after.st_ino) != (opened.st_dev, opened.st_ino)
                or after_version != current_version
            ):
                raise ShotIndexError(
                    "CACHE_PATH_UNSAFE",
                    "缓存临时文件在写入期间被替换或修改",
                )

        # Revalidate both the destination and the exact temporary-file version
        # immediately before atomic publication.
        _ensure_cache_path_has_no_redirects(index_path.parent)
        _ensure_cache_file(index_path)
        current = temporary.lstat()
        current_version = (
            current.st_dev, current.st_ino, current.st_size,
            current.st_mtime_ns, current.st_ctime_ns,
        )
        if not stat.S_ISREG(current.st_mode) or current_version != after_version:
            raise ShotIndexError(
                "CACHE_PATH_UNSAFE",
                "缓存临时文件在发布前发生变化",
            )
        os.replace(temporary, index_path)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if temporary is not None:
            temporary.unlink(missing_ok=True)



def load_shot_index(
    cache_dir: str | Path,
    *,
    asset_sha256: str,
    cache_key: str,
) -> Optional[ShotIndex]:
    """Read a previously built shot index back from the deterministic cache.

    This is the read counterpart to :func:`build_shot_index`. A caller that only
    holds the compact identity recorded beside an asset (``asset_sha256`` +
    ``cache_key``) can recover shot boundaries and keyframe paths without the
    source file being present and without re-hashing or re-probing it. Returns
    ``None`` when the index is absent, corrupt, or no longer matches the identity.
    """
    if re.fullmatch(r"[0-9a-f]{64}", str(cache_key)) is None:
        raise ShotIndexError(
            "INVALID_CACHE_KEY",
            "cache_key 必须是 build_shot_index 生成的 64 位十六进制指纹",
        )
    cache_root = Path(cache_dir)
    _ensure_cache_directory(cache_root, parents=True)
    shot_index_root = cache_root / "shot-index"
    _ensure_cache_directory(shot_index_root)
    root = shot_index_root / str(cache_key)
    _ensure_cache_directory(root)
    index_path = root / "index.json"
    _ensure_cache_file(index_path)
    frame_dir = root / "frames"
    _ensure_cache_directory(frame_dir)
    _ensure_cache_frames_are_local(frame_dir)
    return _read_cache(index_path, frame_dir, str(asset_sha256), str(cache_key))


def build_shot_index(
    video_path: str | Path,
    cache_dir: str | Path,
    *,
    scene_threshold: float = DEFAULT_SCENE_THRESHOLD,
    min_shot_duration: float = DEFAULT_MIN_SHOT_DURATION,
    keyframe_width: int = DEFAULT_KEYFRAME_WIDTH,
    ffmpeg_path: Optional[str] = None,
    ffprobe_path: Optional[str] = None,
) -> ShotIndex:
    """Detect scene cuts, extract one midpoint frame per shot, and cache incrementally.

    Cache identity includes source content SHA-256, algorithm and FFmpeg versions,
    scene threshold, minimum shot duration, and keyframe sampling policy.
    """
    media = Path(video_path)
    if not media.is_file():
        raise ShotIndexError("SOURCE_NOT_FOUND", f"视频文件不存在：{media}")
    if (
        isinstance(scene_threshold, bool)
        or not isinstance(scene_threshold, (int, float))
        or not math.isfinite(scene_threshold)
        or not 0 < scene_threshold < 1
    ):
        raise ShotIndexError(
            "INVALID_SCENE_THRESHOLD",
            "scene_threshold must be a finite number in (0, 1)",
        )
    if (
        isinstance(min_shot_duration, bool)
        or not isinstance(min_shot_duration, (int, float))
        or not math.isfinite(min_shot_duration)
        or min_shot_duration < 0
    ):
        raise ShotIndexError(
            "INVALID_MIN_SHOT_DURATION",
            "min_shot_duration must be a finite non-negative number",
        )
    if isinstance(keyframe_width, bool) or not isinstance(keyframe_width, int) or keyframe_width < 16:
        raise ShotIndexError("INVALID_KEYFRAME_WIDTH", "keyframe_width 必须至少为 16")

    ffmpeg = ffmpeg_path or _resolve_ffmpeg()
    if not ffmpeg:
        raise ShotIndexError("FFMPEG_UNAVAILABLE", "未找到 FFmpeg")
    ffprobe = ffprobe_path if ffprobe_path is not None else _resolve_ffprobe()
    asset_sha256 = _sha256_file(media)
    ffmpeg_version = _tool_version(ffmpeg)
    ffprobe_version = (
        _tool_version(ffprobe, tool_name="FFprobe") if ffprobe else None
    )
    key = _cache_key(
        asset_sha256,
        ffmpeg_version,
        scene_threshold,
        min_shot_duration,
        keyframe_width,
        ffprobe_version=ffprobe_version,
    )

    cache_root = Path(cache_dir)
    _ensure_cache_directory(cache_root, parents=True)
    shot_index_root = cache_root / "shot-index"
    _ensure_cache_directory(shot_index_root)
    root = shot_index_root / key
    _ensure_cache_directory(root)
    index_path = root / "index.json"
    _ensure_cache_file(index_path)
    frame_dir = root / "frames"
    _ensure_cache_directory(frame_dir)
    _ensure_cache_frames_are_local(frame_dir)
    cached = _read_cache(index_path, frame_dir, asset_sha256, key)
    if cached is not None:
        return cached

    duration = _probe_duration(media, ffprobe, ffmpeg)
    cuts = _detect_cut_times(media, ffmpeg, scene_threshold, duration)
    boundaries = _build_boundaries(cuts, duration, min_shot_duration)
    frame_dir.mkdir(parents=True, exist_ok=True)

    shots = []
    cached_shots = []
    for index, (start, end) in enumerate(zip(boundaries, boundaries[1:])):
        midpoint = round((start + end) / 2.0, 6)
        filename = f"shot-{index:05d}.jpg"
        frame_path = frame_dir / filename
        _ensure_cache_file(frame_path)
        _extract_keyframe(media, ffmpeg, midpoint, keyframe_width, frame_path)
        frame_sha256 = _sha256_file(
            frame_path,
            error_code="CACHE_FRAME_UNREADABLE",
            allow_symlink=False,
        )
        shot = Shot(index, start, end, midpoint, str(frame_path))
        shots.append(shot)
        cached_shots.append({
            "index": index,
            "start": start,
            "end": end,
            "keyframe_timestamp": midpoint,
            "keyframe_file": filename,
            "keyframe_sha256": frame_sha256,
        })

    # FFmpeg reads the source after the initial content hash. If the file is
    # replaced or modified during probing/extraction, never publish frames under
    # the pre-build content identity.
    if _sha256_file(media) != asset_sha256:
        raise ShotIndexError(
            "SOURCE_CHANGED_DURING_INDEX",
            "源视频在镜头索引期间发生变化，拒绝发布缓存",
        )

    payload = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "algorithm_version": ALGORITHM_VERSION,
        "asset_sha256": asset_sha256,
        "cache_key": key,
        "duration": duration,
        "scene_threshold": scene_threshold,
        "min_shot_duration": min_shot_duration,
        "keyframe_policy": f"midpoint-width-{keyframe_width}-v1",
        "shots": cached_shots,
    }
    payload["index_sha256"] = _index_payload_sha256(payload)
    _ensure_cache_file(index_path)
    _write_cache(index_path, payload)
    return ShotIndex(asset_sha256, key, duration, tuple(shots), False)
