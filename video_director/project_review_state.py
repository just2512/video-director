"""Versioned project review state stored outside film.html and assets/manifest.json."""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import os
import re
import stat
from pathlib import Path
from typing import Any, Callable

from video_director import config
from video_director import film_document as fd
from video_director.project_lock import project_lock

logger = logging.getLogger(__name__)

REVIEW_STATE_SCHEMA = "video-director-review-state/1"
REVIEW_STATE_REF = ".video-director/reviews/review-state.json"
REVIEWS_REL = ".video-director/reviews"
REVIEW_STATE_NAME = "review-state.json"
ITEM_TYPES = {"annotation", "comment", "question"}
ITEM_STATUSES = {"open", "resolved"}
DEFAULT_ITEM_STATUS = "open"
GEOMETRY_KINDS = {"rect", "point", "freehand"}
MAX_ITEMS = 500
MAX_TEXT = 4000
MAX_FREEHAND_POINTS = 1000
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_GEOMETRY_EPSILON = 1e-6


class ReviewStateError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class ReviewEvidenceError(ReviewStateError):
    """Read-only review evidence packet validation failure."""


_EVIDENCE_SCREENSHOT_RE = re.compile(r"^screenshots/[0-9a-f]{64}\.png$")


def _is_reparse_stat(info: os.stat_result) -> bool:
    mask = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(
        int(getattr(info, "st_file_attributes", 0) or 0) & mask
    )


def _assert_real_directory(path: Path, root: Path) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise ReviewStateError("REVIEW_PATH_UNSAFE", f"审看路径不可验证：{exc}") from exc
    if _is_reparse_stat(info) or not stat.S_ISDIR(info.st_mode):
        raise ReviewStateError(
            "REVIEW_PATH_UNSAFE", "审看路径包含符号链接、junction 或非普通目录。")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise ReviewStateError("REVIEW_PATH_UNSAFE", f"审看路径不可解析：{exc}") from exc
    if os.path.normcase(str(resolved)) != os.path.normcase(str(path)):
        raise ReviewStateError("REVIEW_PATH_UNSAFE", "审看路径发生重定向。")
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ReviewStateError("REVIEW_PATH_UNSAFE", "审看路径逃逸当前项目。") from exc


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
    pid = fd.validate_project_id(project_id)
    raw_storage = _readonly_storage_root()
    _assert_real_directory(raw_storage, raw_storage)
    raw_project = raw_storage / pid
    try:
        info = raw_project.lstat()
    except OSError as exc:
        raise ReviewStateError("REVIEW_PATH_UNSAFE", f"项目根目录不可验证：{exc}") from exc
    if _is_reparse_stat(info) or not stat.S_ISDIR(info.st_mode):
        raise ReviewStateError(
            "REVIEW_PATH_UNSAFE", "项目根目录是符号链接、junction 或其他重解析点。")
    try:
        resolved_storage = raw_storage.resolve(strict=True)
        resolved = raw_project.resolve(strict=True)
    except OSError as exc:
        raise ReviewStateError("REVIEW_PATH_UNSAFE", f"项目根目录不可解析：{exc}") from exc
    if os.path.normcase(str(resolved.parent)) != os.path.normcase(str(resolved_storage)):
        raise ReviewStateError("REVIEW_PATH_UNSAFE", "项目根目录不在当前 storage root 内。")
    if resolved.name.casefold() != pid.casefold():
        raise ReviewStateError("REVIEW_PATH_UNSAFE", "项目根目录解析到另一个项目。")
    try:
        expected = (resolved_storage / pid).resolve(strict=True)
    except OSError as exc:
        raise ReviewStateError("REVIEW_PATH_UNSAFE", f"项目根目录不可解析：{exc}") from exc
    if os.path.normcase(str(expected)) != os.path.normcase(str(resolved)):
        raise ReviewStateError("REVIEW_PATH_UNSAFE", "项目根目录归属不一致。")
    return resolved


def _reviews_dir(project_id: str, *, create: bool) -> Path | None:
    root = _validated_project_root(project_id)
    current = root
    for part in (".video-director", "reviews"):
        current = current / part
        try:
            current.lstat()
        except FileNotFoundError:
            if not create:
                return None
            try:
                current.mkdir()
            except FileExistsError:
                pass
            except OSError as exc:
                raise ReviewStateError(
                    "REVIEW_PATH_UNSAFE", f"审看目录创建失败：{exc}") from exc
        except OSError as exc:
            raise ReviewStateError("REVIEW_PATH_UNSAFE", f"审看目录不可验证：{exc}") from exc
        _assert_real_directory(current, root)
    return current


def _review_subdirectory(project_id: str, name: str, *, create: bool) -> Path | None:
    """Create/validate one real subdirectory below the review-state directory."""
    pid = fd.validate_project_id(project_id)
    root = _validated_project_root(pid)
    reviews = _reviews_dir(pid, create=create)
    if reviews is None:
        return None
    current = reviews / name
    try:
        current.lstat()
    except FileNotFoundError:
        if not create:
            return None
        try:
            current.mkdir()
        except FileExistsError:
            pass
        except OSError as exc:
            raise ReviewStateError(
                "REVIEW_PATH_UNSAFE", f"审看子目录创建失败：{exc}") from exc
    except OSError as exc:
        raise ReviewStateError("REVIEW_PATH_UNSAFE", f"审看子目录不可验证：{exc}") from exc
    _assert_real_directory(current, root)
    return current


def review_state_path(project_id: str, *, create: bool = False) -> Path | None:
    reviews = _reviews_dir(project_id, create=create)
    if reviews is None:
        return None
    path = reviews / REVIEW_STATE_NAME
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    except OSError as exc:
        raise ReviewStateError("REVIEW_STATE_UNSAFE", f"审看状态不可验证：{exc}") from exc
    if _is_reparse_stat(info) or not stat.S_ISREG(info.st_mode):
        raise ReviewStateError("REVIEW_STATE_UNSAFE", "审看状态不是普通文件。")
    return path


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ReviewStateError("INVALID_REVIEW_STATE", f"{label} 必须是数字")
    result = float(value)
    if not math.isfinite(result):
        raise ReviewStateError("INVALID_REVIEW_STATE", f"{label} 必须是有限数字")
    return round(result, 6)


def _normalized(value: Any, label: str) -> float:
    result = _number(value, label)
    if result < 0 or result > 1:
        raise ReviewStateError("INVALID_REVIEW_STATE", f"{label} 必须在 0–1 之间")
    return result


def _validate_geometry(value: Any) -> dict:
    if not isinstance(value, dict):
        raise ReviewStateError("INVALID_REVIEW_STATE", "geometry 必须是对象")
    kind = value.get("kind")
    if kind not in GEOMETRY_KINDS:
        raise ReviewStateError("INVALID_REVIEW_STATE", "geometry.kind 不合法")
    if kind == "rect":
        expected = {"kind", "x", "y", "width", "height"}
        if set(value) != expected:
            raise ReviewStateError("INVALID_REVIEW_STATE", "rect 字段集合不合法")
        x = _normalized(value["x"], "geometry.x")
        y = _normalized(value["y"], "geometry.y")
        width = _normalized(value["width"], "geometry.width")
        height = _normalized(value["height"], "geometry.height")
        if width <= 0 or height <= 0:
            raise ReviewStateError("INVALID_REVIEW_STATE", "rect 尺寸必须大于 0")
        if x + width > 1 + _GEOMETRY_EPSILON or y + height > 1 + _GEOMETRY_EPSILON:
            raise ReviewStateError("INVALID_REVIEW_STATE", "rect 超出归一化画布")
        return {"kind": "rect", "x": x, "y": y, "width": width, "height": height}
    if kind == "point":
        if set(value) != {"kind", "x", "y"}:
            raise ReviewStateError("INVALID_REVIEW_STATE", "point 字段集合不合法")
        return {"kind": "point", "x": _normalized(value["x"], "geometry.x"),
                "y": _normalized(value["y"], "geometry.y")}
    if set(value) != {"kind", "points"}:
        raise ReviewStateError("INVALID_REVIEW_STATE", "freehand 字段集合不合法")
    points = value["points"]
    if not isinstance(points, list) or not 1 <= len(points) <= MAX_FREEHAND_POINTS:
        raise ReviewStateError("INVALID_REVIEW_STATE", "freehand points 数量不合法")
    normalized = []
    for index, point in enumerate(points):
        if not isinstance(point, list) or len(point) != 2:
            raise ReviewStateError(
                "INVALID_REVIEW_STATE", f"freehand point {index} 必须是 [x,y]")
        normalized.append([
            _normalized(point[0], f"geometry.points[{index}].x"),
            _normalized(point[1], f"geometry.points[{index}].y"),
        ])
    return {"kind": "freehand", "points": normalized}


_REPARSE_MASK = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _screenshot_identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        int(getattr(info, "st_file_attributes", 0) or 0) & _REPARSE_MASK,
    )


def _screenshot_path(
        reviews: Path, raw_path: str) -> tuple[Path, tuple[tuple[str, tuple[int, ...]], ...]]:
    """Walk the raw relative path and snapshot every component without following it."""
    parts = raw_path.split("/")
    try:
        root_info = reviews.lstat()
    except OSError as exc:
        raise ReviewStateError("INVALID_REVIEW_STATE", f"审看目录不可验证：{exc}") from exc
    if _is_reparse_stat(root_info) or not stat.S_ISDIR(root_info.st_mode):
        raise ReviewStateError("INVALID_REVIEW_STATE", "审看目录不是普通目录")
    chain = [(".", _screenshot_identity(root_info))]
    current = reviews
    for part in parts[:-1]:
        current = current / part
        try:
            info = current.lstat()
        except OSError as exc:
            raise ReviewStateError(
                "INVALID_REVIEW_STATE", f"截图中间路径不可验证：{exc}") from exc
        if _is_reparse_stat(info) or not stat.S_ISDIR(info.st_mode):
            raise ReviewStateError(
                "INVALID_REVIEW_STATE", "截图中间路径包含重解析点或非普通目录")
        chain.append((part, _screenshot_identity(info)))
    final = current / parts[-1]
    try:
        info = final.lstat()
    except OSError as exc:
        raise ReviewStateError("INVALID_REVIEW_STATE", f"截图文件不存在：{exc}") from exc
    if _is_reparse_stat(info) or not stat.S_ISREG(info.st_mode):
        raise ReviewStateError("INVALID_REVIEW_STATE", "截图不是普通文件")
    chain.append((parts[-1], _screenshot_identity(info)))
    return final, tuple(chain)


def _handle_identity(identity: tuple[int, ...]) -> tuple[int, ...]:
    """Compare handle identity without ctime: Windows handles report it differently."""
    return identity[:5] + identity[6:]


def _read_screenshot(candidate: Path, expected: tuple[int, ...]) -> bytes:
    descriptor = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            descriptor = os.open(str(candidate), flags)
        except OSError as exc:
            raise ReviewStateError(
                "INVALID_REVIEW_STATE", f"截图不可读取：{exc}") from exc
        info = os.fstat(descriptor)
        if _is_reparse_stat(info) or not stat.S_ISREG(info.st_mode):
            raise ReviewStateError("INVALID_REVIEW_STATE", "截图不是普通文件")
        if _handle_identity(_screenshot_identity(info)) != _handle_identity(expected):
            raise ReviewStateError("INVALID_REVIEW_STATE", "截图文件在读取前发生变化")
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = None
            return handle.read()
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _validate_screenshot(reviews: Path, value: Any) -> dict:
    if not isinstance(value, dict) or set(value) != {"path", "sha256"}:
        raise ReviewStateError("INVALID_REVIEW_STATE", "screenshot 字段集合不合法")
    raw_path = value.get("path")
    digest = value.get("sha256")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ReviewStateError("INVALID_REVIEW_STATE", "screenshot.path 缺失")
    if raw_path != raw_path.strip() or "\\" in raw_path or ":" in raw_path:
        raise ReviewStateError("INVALID_REVIEW_STATE", "screenshot.path 语法不合法")
    if raw_path.startswith("/") or any(
            part in ("", ".", "..") for part in raw_path.split("/")):
        raise ReviewStateError("INVALID_REVIEW_STATE", "screenshot.path 必须是审看目录内的相对路径")
    if not isinstance(digest, str) or not _SHA_RE.fullmatch(digest):
        raise ReviewStateError("INVALID_REVIEW_STATE", "screenshot.sha256 不合法")
    candidate, before_chain = _screenshot_path(reviews, raw_path)
    try:
        root_resolved = reviews.resolve(strict=True)
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise ReviewStateError("INVALID_REVIEW_STATE", f"截图文件不存在：{exc}") from exc
    try:
        resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise ReviewStateError("INVALID_REVIEW_STATE", "截图路径逃逸审看目录") from exc
    if os.path.normcase(str(resolved)) != os.path.normcase(str(candidate)):
        raise ReviewStateError("INVALID_REVIEW_STATE", "截图路径发生重定向")
    payload = _read_screenshot(candidate, before_chain[-1][1])
    _, after_chain = _screenshot_path(reviews, raw_path)
    if after_chain != before_chain:
        raise ReviewStateError("INVALID_REVIEW_STATE", "截图路径链在读取期间发生变化")
    actual = hashlib.sha256(payload).hexdigest()
    if actual != digest:
        raise ReviewStateError("INVALID_REVIEW_STATE", "截图 SHA-256 不匹配")
    return {"path": raw_path, "sha256": digest}


def _validate_item_fields(item: Any, seen_ids: set[str], reviews: Path | None) -> dict:
    """Validate one review item's fields.

    ``reviews`` is ``None`` for pure pre-validation before any directory is
    created: a client-supplied ``screenshot`` is then left unvalidated because
    the geometry capture path replaces it with server-captured metadata.
    """
    if not isinstance(item, dict):
        raise ReviewStateError("INVALID_REVIEW_STATE", "review item 必须是对象")
    allowed = {"id", "type", "film_revision", "clip_id", "time", "time_range",
               "geometry", "text", "screenshot", "resource_snapshot", "status"}
    unknown = set(item) - allowed
    if unknown:
        raise ReviewStateError(
            "INVALID_REVIEW_STATE", f"review item 含未知字段：{','.join(sorted(unknown))}")
    item_id = item.get("id")
    if not isinstance(item_id, str) or not _ID_RE.fullmatch(item_id):
        raise ReviewStateError("INVALID_REVIEW_STATE", "review item id 不合法")
    if item_id in seen_ids:
        raise ReviewStateError("INVALID_REVIEW_STATE", f"review item id 重复：{item_id}")
    seen_ids.add(item_id)
    item_type = item.get("type")
    if item_type not in ITEM_TYPES:
        raise ReviewStateError("INVALID_REVIEW_STATE", "review item type 不合法")
    film_revision = item.get("film_revision")
    if not isinstance(film_revision, str) or not film_revision.strip():
        raise ReviewStateError("INVALID_REVIEW_STATE", "film_revision 不能为空")
    record: dict[str, Any] = {
        "id": item_id, "type": item_type, "film_revision": film_revision.strip(),
    }
    # ``status`` is optional on disk: legacy items without it normalize to
    # "open", and normalized output always carries the field so callers and
    # validate_review_state round-trip consistently.
    status = item.get("status", DEFAULT_ITEM_STATUS)
    if not isinstance(status, str) or status not in ITEM_STATUSES:
        raise ReviewStateError("INVALID_REVIEW_STATE", "status 只能是 open 或 resolved")
    record["status"] = status
    if "clip_id" in item:
        clip_id = item["clip_id"]
        if not isinstance(clip_id, str) or not clip_id.strip():
            raise ReviewStateError("INVALID_REVIEW_STATE", "clip_id 不能为空")
        record["clip_id"] = clip_id.strip()
    if "time" not in item:
        raise ReviewStateError("INVALID_REVIEW_STATE", "review item 缺少 time")
    record["time"] = _number(item["time"], "time")
    if record["time"] < 0:
        raise ReviewStateError("INVALID_REVIEW_STATE", "time 不能小于 0")
    if "time_range" in item:
        value = item["time_range"]
        if (not isinstance(value, list) or len(value) != 2):
            raise ReviewStateError("INVALID_REVIEW_STATE", "time_range 必须是 [start,end]")
        start = _number(value[0], "time_range.start")
        end = _number(value[1], "time_range.end")
        if start < 0 or end <= start:
            raise ReviewStateError("INVALID_REVIEW_STATE", "time_range 不合法")
        record["time_range"] = [start, end]
    if "geometry" in item:
        record["geometry"] = _validate_geometry(item["geometry"])
    if "text" in item:
        text = item["text"]
        if not isinstance(text, str) or len(text) > MAX_TEXT:
            raise ReviewStateError("INVALID_REVIEW_STATE", "text 不合法")
        record["text"] = text.strip()
    elif item_type in {"comment", "question"}:
        raise ReviewStateError("INVALID_REVIEW_STATE", "comment/question 必须包含 text")
    if "screenshot" in item:
        if reviews is None:
            record["screenshot"] = item["screenshot"]
        else:
            record["screenshot"] = _validate_screenshot(reviews, item["screenshot"])
    if "resource_snapshot" in item:
        snapshot = item["resource_snapshot"]
        if not isinstance(snapshot, dict):
            raise ReviewStateError("INVALID_REVIEW_STATE", "resource_snapshot 必须是对象")
        record["resource_snapshot"] = snapshot
    return record


def _validate_item(reviews: Path, item: Any, seen_ids: set[str]) -> dict:
    return _validate_item_fields(item, seen_ids, reviews)


def validate_review_state(project_id: str, state: Any) -> dict:
    reviews = _reviews_dir(project_id, create=False)
    if reviews is None:
        raise ReviewStateError("REVIEW_STATE_UNSAFE", "审看目录不存在")
    if not isinstance(state, dict) or set(state) != {"schema", "items"}:
        raise ReviewStateError("INVALID_REVIEW_STATE", "审看状态顶层结构不合法")
    if state.get("schema") != REVIEW_STATE_SCHEMA:
        raise ReviewStateError("INVALID_REVIEW_STATE", "审看状态 schema 不匹配")
    items = state.get("items")
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise ReviewStateError("INVALID_REVIEW_STATE", "items 列表不合法")
    seen: set[str] = set()
    normalized = [_validate_item(reviews, item, seen) for item in items]
    return {"schema": REVIEW_STATE_SCHEMA, "items": normalized}


def _load_review_state_unlocked(pid: str) -> dict:
    path = review_state_path(pid, create=False)
    if path is None:
        return {"schema": REVIEW_STATE_SCHEMA, "items": []}
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {"schema": REVIEW_STATE_SCHEMA, "items": []}
    except OSError as exc:
        raise ReviewStateError("REVIEW_STATE_UNSAFE", f"审看状态不可验证：{exc}") from exc
    if _is_reparse_stat(info) or not stat.S_ISREG(info.st_mode):
        raise ReviewStateError("REVIEW_STATE_UNSAFE", "审看状态不是普通文件")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReviewStateError("INVALID_REVIEW_STATE", f"审看状态无法读取：{exc}") from exc
    return validate_review_state(pid, payload)


def read_review_state(project_id: str) -> dict:
    pid = fd.validate_project_id(project_id)
    # Reject a junction/reparse project root before project_lock resolves it.
    _validated_project_root(pid)
    with project_lock(pid):
        _validated_project_root(pid)
        return _load_review_state_unlocked(pid)


def read_review_snapshot(project_id: str) -> dict:
    """Return the film revision and review state from one locked snapshot."""
    pid = fd.validate_project_id(project_id)
    _validated_project_root(pid)
    with project_lock(pid):
        _validated_project_root(pid)
        film_state = fd.read_project_film(pid)
        revision = film_state.get("rev") if film_state.get("exists") else None
        return {"revision": revision, "state": _load_review_state_unlocked(pid)}


def append_review_item_for_revision(project_id: str, expected_revision: str,
                                    item: dict) -> dict:
    """Check the film revision and append one item inside the same lock.

    The old server flow read the revision before taking the lock, so a legal
    FilmDocument write could land in between and an old-revision item would be
    persisted while the API returned a conflict.  Both actions now share one
    project_lock critical section.
    """
    pid = fd.validate_project_id(project_id)
    _validated_project_root(pid)
    # Reject stale-revision requests before project_lock(): taking the lock
    # creates plans/project.lock, which a rejected request must not leave
    # behind.  The checks are repeated inside the lock below.
    pre_state = fd.read_project_film(pid)
    if not pre_state.get("exists"):
        raise ReviewStateError("FILM_NOT_INITIALIZED", "当前项目尚未初始化 film.html")
    if str(pre_state.get("rev") or "") != str(expected_revision):
        raise ReviewStateError(
            "REVISION_CONFLICT", "影片文档已变化；审看记录未写入，请重新载入。")
    if (isinstance(item, dict) and isinstance(item.get("film_revision"), str)
            and item["film_revision"].strip() != str(expected_revision).strip()):
        raise ReviewStateError(
            "REVISION_CONFLICT",
            "审看记录声明的影片版本与当前版本不一致；审看记录未写入。")
    with project_lock(pid):
        _validated_project_root(pid)
        film_state = fd.read_project_film(pid)
        if not film_state.get("exists"):
            raise ReviewStateError("FILM_NOT_INITIALIZED", "当前项目尚未初始化 film.html")
        current_revision = str(film_state.get("rev") or "")
        if current_revision != str(expected_revision):
            raise ReviewStateError(
                "REVISION_CONFLICT", "影片文档已变化；审看记录未写入，请重新载入。")
        if (not isinstance(item, dict)
                or str(item.get("film_revision") or "").strip() != current_revision):
            raise ReviewStateError(
                "REVISION_CONFLICT",
                "审看记录声明的影片版本与当前版本不一致；审看记录未写入。")
        path = review_state_path(pid, create=True)
        if path is None:
            raise ReviewStateError("REVIEW_PATH_UNSAFE", "审看目录不可用")
        current = _load_review_state_unlocked(pid)
        merged = {
            "schema": current["schema"],
            "items": list(current["items"]) + [item],
        }
        return {"revision": current_revision,
                "state": _write_review_state_locked(pid, path, merged)}


def _write_review_state_locked(pid: str, path: Path, state: dict) -> dict:
    normalized = validate_review_state(pid, state)
    from video_director.project_history import _write_atomic_bytes
    _write_atomic_bytes(
        path,
        json.dumps(normalized, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8"),
    )
    return normalized


def save_review_state(project_id: str, state: dict) -> dict:
    pid = fd.validate_project_id(project_id)
    _validated_project_root(pid)
    with project_lock(pid):
        _validated_project_root(pid)
        path = review_state_path(pid, create=True)
        if path is None:
            raise ReviewStateError("REVIEW_PATH_UNSAFE", "审看目录不可用")
        return _write_review_state_locked(pid, path, state)


_MUTATION_ACTIONS = {"update_text", "resolve", "reopen", "delete"}


def _apply_item_mutation(pid: str, expected_revision: str, item_id: str,
                         action: str, *, text: Any = None,
                         status: str | None = None) -> dict:
    """Apply one revision-bound mutation to a current-revision review item.

    Pre-lock checks mirror append/create: a rejected request must not create
    plans/ or project.lock.  The checks are repeated inside project_lock so the
    FilmDocument revision and the item list are read and written atomically.
    Historical-revision items are read-only; screenshots are never deleted.
    """
    if not isinstance(expected_revision, str) or not expected_revision.strip():
        raise ReviewStateError("EXPECTED_REVISION_REQUIRED", "审看记录变更需要明确的影片版本")
    revision = expected_revision.strip()
    if not isinstance(item_id, str) or not _ID_RE.fullmatch(item_id):
        raise ReviewStateError("INVALID_REVIEW_STATE", "review item id 不合法")
    if action not in _MUTATION_ACTIONS:
        raise ReviewStateError("INVALID_REVIEW_STATE", "不支持的审看记录操作")
    if action == "update_text":
        if text is not None and (not isinstance(text, str) or len(text) > MAX_TEXT):
            raise ReviewStateError("INVALID_REVIEW_STATE", "text 不合法")
        if status is not None:
            raise ReviewStateError("INVALID_REVIEW_STATE", "text 变更不接受 status")
    elif action in {"resolve", "reopen"}:
        expected_status = "resolved" if action == "resolve" else "open"
        if status != expected_status:
            raise ReviewStateError("INVALID_REVIEW_STATE", "status 只能是 open 或 resolved")
        if text is not None:
            raise ReviewStateError("INVALID_REVIEW_STATE", "status 变更不接受 text")
    elif text is not None or status is not None:
        raise ReviewStateError("INVALID_REVIEW_STATE", "删除不接受额外字段")

    def check() -> tuple[str, dict, int]:
        film_state = fd.read_project_film(pid)
        if not film_state.get("exists"):
            raise ReviewStateError("FILM_NOT_INITIALIZED", "当前项目尚未初始化 film.html")
        current_revision = str(film_state.get("rev") or "")
        if current_revision != revision:
            raise ReviewStateError(
                "REVISION_CONFLICT", "影片文档已变化；审看记录未变更，请重新载入。")
        state = _load_review_state_unlocked(pid)
        matches = [index for index, entry in enumerate(state["items"])
                   if entry.get("id") == item_id]
        if not matches:
            raise ReviewStateError("REVIEW_ITEM_NOT_FOUND", "审看记录不存在。")
        if len(matches) != 1:
            raise ReviewStateError("INVALID_REVIEW_STATE", "审看记录 id 不唯一。")
        index = matches[0]
        if str(state["items"][index].get("film_revision") or "").strip() != current_revision:
            raise ReviewStateError(
                "REVIEW_ITEM_READ_ONLY", "历史版本的审看记录为只读，不能修改或删除。")
        return current_revision, state, index

    _validated_project_root(pid)
    check()
    with project_lock(pid):
        _validated_project_root(pid)
        current_revision, state, index = check()
        items = copy.deepcopy(state["items"])
        if action == "delete":
            del items[index]
        elif action == "update_text":
            if text is None:
                items[index].pop("text", None)
            else:
                items[index]["text"] = text
        else:
            items[index]["status"] = status
        merged = {"schema": state["schema"], "items": items}
        path = review_state_path(pid, create=True)
        if path is None:
            raise ReviewStateError("REVIEW_PATH_UNSAFE", "审看目录不可用")
        normalized = _write_review_state_locked(pid, path, merged)
        updated = None
        if action != "delete":
            updated = next(entry for entry in normalized["items"] if entry["id"] == item_id)
        return {"revision": current_revision, "state": normalized, "item": updated}


def update_review_item_for_revision(project_id: str, expected_revision: str,
                                    item_id: str, *, text: str | None = None) -> dict:
    """Update ``text`` of a current-revision item; ``None`` removes the field.

    comment/question items require text, so removing it fails with
    INVALID_REVIEW_STATE without writing.  Returns
    ``{"revision", "state", "item"}``.
    """
    pid = fd.validate_project_id(project_id)
    return _apply_item_mutation(pid, expected_revision, item_id, "update_text", text=text)


def set_review_item_status_for_revision(project_id: str, expected_revision: str,
                                        item_id: str, status: str) -> dict:
    """Set ``open``/``resolved`` on a current-revision item.

    Returns ``{"revision", "state", "item"}``.
    """
    pid = fd.validate_project_id(project_id)
    if not isinstance(status, str) or status not in ITEM_STATUSES:
        raise ReviewStateError("INVALID_REVIEW_STATE", "status 只能是 open 或 resolved")
    action = "resolve" if status == "resolved" else "reopen"
    return _apply_item_mutation(pid, expected_revision, item_id, action, status=status)


def delete_review_item_for_revision(project_id: str, expected_revision: str,
                                    item_id: str) -> dict:
    """Remove one current-revision item; screenshot files are retained.

    Returns ``{"revision", "state", "item": None}``.
    """
    pid = fd.validate_project_id(project_id)
    return _apply_item_mutation(pid, expected_revision, item_id, "delete")


def _validate_screenshot_target(pid: str, film_state: dict, revision: str,
                                sample: float) -> None:
    """Validate revision and authoritative time range without writing."""
    if not film_state.get("exists"):
        raise ReviewStateError("FILM_NOT_INITIALIZED", "当前项目尚未初始化 film.html")
    if str(film_state.get("rev") or "") != revision:
        raise ReviewStateError(
            "REVISION_CONFLICT", "影片文档已变化；截图未写入，请重新载入。")
    # Bind the screenshot to the authoritative timeline range as well.
    # Use the pure FilmDocument clip helpers (never film_payload here: it
    # takes project_lock again and would deadlock this critical section).
    clips = [
        clip
        for track in (film_state.get("doc") or {}).get("tracks", [])
        for clip in track.get("clips", [])
    ]
    if not clips:
        raise ReviewStateError(
            "INVALID_REVIEW_SCREENSHOT", "影片文档没有片段，无法绑定截图时间")
    ends: list[float] = []
    missing: list[str] = []
    for clip in clips:
        end = fd.clip_end(clip)
        if end is None:
            missing.append(clip["id"])
        else:
            ends.append(end)
    if missing:
        raise ReviewStateError(
            "INVALID_REVIEW_SCREENSHOT",
            "以下片段缺少明确源区间，无法绑定截图时间：" + "、".join(missing[:12]))
    duration = max(ends)
    if (not math.isfinite(duration) or duration <= 0
            or sample < 0 or sample >= duration):
        raise ReviewStateError(
            "INVALID_REVIEW_SCREENSHOT",
            f"截图时间必须位于 [0, {duration:.3f}) 秒内")


def save_review_screenshot(project_id: str, *, expected_revision: str, time: float,
                           png_bytes: bytes) -> dict:
    """Persist one captured PNG under the review-state directory.

    The write is revision- and time-bound and content-addressed by SHA-256, so
    the same bytes are stored once and a stale revision or out-of-range time
    never creates directories or writes anything.
    """
    pid = fd.validate_project_id(project_id)
    if not isinstance(expected_revision, str) or not expected_revision.strip():
        raise ReviewStateError("EXPECTED_REVISION_REQUIRED", "截图需要明确的影片版本")
    revision = expected_revision.strip()
    sample = _number(time, "time")
    if not isinstance(png_bytes, bytes) or not png_bytes.startswith(_PNG_SIGNATURE):
        raise ReviewStateError("INVALID_REVIEW_SCREENSHOT", "截图必须是 PNG 字节")
    digest = hashlib.sha256(png_bytes).hexdigest()
    rel_path = f"screenshots/{digest}.png"
    _validated_project_root(pid)
    # Reject stale/out-of-range requests before project_lock(): taking the lock
    # creates plans/ and plans/project.lock, which a rejected request must not
    # leave behind.  The same checks are repeated inside the lock below.
    _validate_screenshot_target(pid, fd.read_project_film(pid), revision, sample)
    with project_lock(pid):
        _validated_project_root(pid)
        _validate_screenshot_target(pid, fd.read_project_film(pid), revision, sample)
        screenshots = _review_subdirectory(pid, "screenshots", create=True)
        reviews = _reviews_dir(pid, create=False)
        if screenshots is None or reviews is None:
            raise ReviewStateError("REVIEW_PATH_UNSAFE", "审看截图目录不可用")
        path = screenshots / f"{digest}.png"
        try:
            info = path.lstat()
        except FileNotFoundError:
            from video_director.project_history import _write_atomic_bytes
            _write_atomic_bytes(path, png_bytes)
        except OSError as exc:
            raise ReviewStateError(
                "REVIEW_PATH_UNSAFE", f"截图路径不可验证：{exc}") from exc
        else:
            if _is_reparse_stat(info) or not stat.S_ISREG(info.st_mode):
                raise ReviewStateError("REVIEW_PATH_UNSAFE", "截图路径不是普通文件")
        # Reuse or verify the exact content. A content-addressed file that does
        # not hash to its own name fails closed instead of being overwritten.
        return _validate_screenshot(reviews, {"path": rel_path, "sha256": digest})


def _persist_screenshot_locked(
        pid: str, film_state: dict, revision: str, sample: float,
        png_bytes: bytes) -> tuple[Path | None, dict]:
    """Persist one already-captured PNG; caller holds project_lock.

    Returns the newly created path (or ``None`` when identical
    content-addressed bytes already existed) and the screenshot record. An
    existing content-addressed file is verified and reused, never overwritten
    or deleted.
    """
    if not isinstance(png_bytes, bytes) or not png_bytes.startswith(_PNG_SIGNATURE):
        raise ReviewStateError("INVALID_REVIEW_SCREENSHOT", "截图必须是 PNG 字节")
    digest = hashlib.sha256(png_bytes).hexdigest()
    rel_path = f"screenshots/{digest}.png"
    _validate_screenshot_target(pid, film_state, revision, sample)
    screenshots = _review_subdirectory(pid, "screenshots", create=True)
    reviews = _reviews_dir(pid, create=False)
    if screenshots is None or reviews is None:
        raise ReviewStateError("REVIEW_PATH_UNSAFE", "审看截图目录不可用")
    path = screenshots / f"{digest}.png"
    created: Path | None = None
    try:
        info = path.lstat()
    except FileNotFoundError:
        from video_director.project_history import _write_atomic_bytes
        _write_atomic_bytes(path, png_bytes)
        created = path
    except OSError as exc:
        raise ReviewStateError(
            "REVIEW_PATH_UNSAFE", f"截图路径不可验证：{exc}") from exc
    else:
        if _is_reparse_stat(info) or not stat.S_ISREG(info.st_mode):
            raise ReviewStateError("REVIEW_PATH_UNSAFE", "截图路径不是普通文件")
    try:
        record = _validate_screenshot(reviews, {"path": rel_path, "sha256": digest})
    except BaseException:
        if created is not None:
            try:
                created.unlink(missing_ok=True)
            except OSError:
                logger.warning("failed to remove unverified new review screenshot")
        raise
    return created, record


def _rollback_created_screenshot(
        pid: str, created_path: Path | None, record: dict) -> None:
    """Remove only a screenshot file this call created and nothing references."""
    if created_path is None:
        return
    try:
        current = _load_review_state_unlocked(pid)
    except ReviewStateError:
        logger.warning("review screenshot rollback skipped: state unreadable")
        return
    for entry in current["items"]:
        screenshot = entry.get("screenshot")
        if isinstance(screenshot, dict) and screenshot.get("path") == record["path"]:
            return
    try:
        info = created_path.lstat()
        if _is_reparse_stat(info) or not stat.S_ISREG(info.st_mode):
            return
        if hashlib.sha256(created_path.read_bytes()).hexdigest() != record["sha256"]:
            return
        created_path.unlink()
    except OSError:
        logger.warning("review screenshot rollback failed for new screenshot")


def create_review_item_for_revision(
        project_id: str, expected_revision: str, item: dict, *,
        capture_frame: Callable[..., dict] | None = None) -> dict:
    """Capture (geometry annotations only) and append one review item atomically.

    The browser capture runs outside ``project_lock`` because the shared render
    path takes that same non-reentrant lock. One locked transaction then
    re-checks the FilmDocument revision, persists the content-addressed
    screenshot and writes the review item. If the item write fails, a newly
    created unreferenced screenshot is rolled back; pre-existing identical
    screenshots are never deleted or overwritten.
    """
    pid = fd.validate_project_id(project_id)
    if not isinstance(expected_revision, str) or not expected_revision.strip():
        raise ReviewStateError("EXPECTED_REVISION_REQUIRED", "审看记录需要明确的影片版本")
    revision = expected_revision.strip()
    if not isinstance(item, dict):
        raise ReviewStateError("INVALID_REVIEW_STATE", "review item 必须是对象")
    if "film_revision" in item:
        declared = item.get("film_revision")
        if not isinstance(declared, str) or declared.strip() != revision:
            raise ReviewStateError(
                "REVISION_CONFLICT",
                "审看记录声明的影片版本与当前版本不一致；审看记录未写入。")
    # Pure validation before capture or any filesystem activity.
    pre_record = _validate_item_fields(item, set(), None)
    _validated_project_root(pid)
    pre_state = fd.read_project_film(pid)
    if not pre_state.get("exists"):
        raise ReviewStateError("FILM_NOT_INITIALIZED", "当前项目尚未初始化 film.html")
    if str(pre_state.get("rev") or "") != revision:
        raise ReviewStateError(
            "REVISION_CONFLICT", "影片文档已变化；审看记录未写入，请重新载入。")
    needs_capture = "geometry" in item
    capture = None
    sample = None
    if needs_capture:
        sample = pre_record["time"]
        if capture_frame is None:
            from video_director import film_render as film_render_mod
            capture_frame = film_render_mod.capture_film_frame
        clip_id_value = pre_record.get("clip_id")
        capture = capture_frame(
            pid, revision, sample,
            clip_id=clip_id_value if isinstance(clip_id_value, str) else None,
        )
        if not isinstance(capture, dict):
            raise ReviewStateError("INVALID_REVIEW_SCREENSHOT", "截帧未返回有效结果")
        if str(capture.get("revision") or "") != revision:
            raise ReviewStateError(
                "REVISION_CONFLICT", "截帧期间影片文档已变化；审看记录未写入。")
        png_bytes = capture.get("png_bytes")
        if not isinstance(png_bytes, bytes) or not png_bytes.startswith(_PNG_SIGNATURE):
            raise ReviewStateError("INVALID_REVIEW_SCREENSHOT", "截帧结果不是 PNG 字节")
        if hashlib.sha256(png_bytes).hexdigest() != str(capture.get("sha256") or ""):
            raise ReviewStateError("INVALID_REVIEW_SCREENSHOT", "截帧摘要不一致")
        if not isinstance(capture.get("resource_snapshot"), dict):
            raise ReviewStateError("INVALID_REVIEW_SCREENSHOT", "截帧缺少资源快照")
    with project_lock(pid):
        _validated_project_root(pid)
        film_state = fd.read_project_film(pid)
        if not film_state.get("exists"):
            raise ReviewStateError("FILM_NOT_INITIALIZED", "当前项目尚未初始化 film.html")
        current_revision = str(film_state.get("rev") or "")
        if current_revision != revision:
            raise ReviewStateError(
                "REVISION_CONFLICT", "影片文档已变化；审看记录未写入，请重新载入。")
        if capture is not None and str(capture.get("revision") or "") != current_revision:
            raise ReviewStateError(
                "REVISION_CONFLICT", "截帧期间影片文档已变化；审看记录未写入。")
        current = _load_review_state_unlocked(pid)
        new_item = dict(item)
        new_item["film_revision"] = current_revision
        if capture is not None:
            active_clip_id = capture.get("active_clip_id")
            if isinstance(active_clip_id, str) and active_clip_id:
                new_item["clip_id"] = active_clip_id
            if isinstance(pre_record.get("clip_id"), str) and pre_record["clip_id"]:
                new_item["clip_id"] = pre_record["clip_id"]
            new_item["resource_snapshot"] = capture["resource_snapshot"]
            new_item["screenshot"] = {"path": "", "sha256": capture["sha256"]}
        seen = {entry["id"] for entry in current["items"]}
        _validate_item_fields(new_item, seen, None)
        path = review_state_path(pid, create=True)
        if path is None:
            raise ReviewStateError("REVIEW_PATH_UNSAFE", "审看目录不可用")
        created_path = None
        record = None
        if capture is not None:
            created_path, record = _persist_screenshot_locked(
                pid, film_state, current_revision, sample, png_bytes)
            new_item["screenshot"] = record
        merged = {
            "schema": current["schema"],
            "items": list(current["items"]) + [new_item],
        }
        try:
            normalized = _write_review_state_locked(pid, path, merged)
        except BaseException:
            if record is not None:
                _rollback_created_screenshot(pid, created_path, record)
            raise
        return {
            "revision": current_revision,
            "state": normalized,
            "item": normalized["items"][-1],
        }


def append_review_item(project_id: str, item: dict) -> dict:
    """Read, merge and write one item under a single project lock."""
    pid = fd.validate_project_id(project_id)
    _validated_project_root(pid)
    with project_lock(pid):
        _validated_project_root(pid)
        path = review_state_path(pid, create=True)
        if path is None:
            raise ReviewStateError("REVIEW_PATH_UNSAFE", "审看目录不可用")
        current = _load_review_state_unlocked(pid)
        merged = {
            "schema": current["schema"],
            "items": list(current["items"]) + [item],
        }
        return _write_review_state_locked(pid, path, merged)


def review_state_dependencies(project_id: str) -> tuple[bool, list[str], str | None]:
    """Return (exists, project-relative screenshot refs, error code)."""
    pid = fd.validate_project_id(project_id)
    try:
        path = review_state_path(pid, create=False)
    except ReviewStateError as exc:
        return True, [], exc.code
    if path is None:
        return False, [], None
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False, [], None
    except OSError:
        return True, [], "REVIEW_STATE_UNSAFE"
    if _is_reparse_stat(info) or not stat.S_ISREG(info.st_mode):
        return True, [], "REVIEW_STATE_UNSAFE"
    try:
        state = _load_review_state_unlocked(pid)
    except ReviewStateError as exc:
        return True, [], exc.code
    refs: list[str] = []
    for item in state["items"]:
        screenshot = item.get("screenshot")
        if screenshot:
            refs.append(f"{REVIEWS_REL}/{screenshot['path']}")
    return True, list(dict.fromkeys(refs)), None


def _evidence_unsafe_or_invalid(exc: ReviewStateError) -> ReviewEvidenceError:
    """Map low-level review-state failures without exposing filesystem paths."""
    if exc.code in {"REVIEW_PATH_UNSAFE", "REVIEW_STATE_UNSAFE"}:
        return ReviewEvidenceError("REVIEW_EVIDENCE_UNSAFE", "审看证据路径不安全。")
    return ReviewEvidenceError(
        "REVIEW_EVIDENCE_SCREENSHOT_INVALID", "审看证据截图或状态不合法。")


def read_review_evidence_packet(
        project_id: str, expected_revision: str, review_item_id: str) -> dict:
    """Return one verified annotation evidence packet without writing anything."""
    try:
        pid = fd.validate_project_id(project_id)
    except (TypeError, ValueError):
        raise ReviewEvidenceError("REVIEW_EVIDENCE_INVALID", "项目编号格式无效。") from None
    if not isinstance(expected_revision, str) or not expected_revision.strip():
        raise ReviewEvidenceError("REVIEW_EVIDENCE_INVALID", "需要明确的影片版本。")
    revision = expected_revision.strip()
    if not isinstance(review_item_id, str) or not _ID_RE.fullmatch(review_item_id):
        raise ReviewEvidenceError("REVIEW_EVIDENCE_INVALID", "审看记录编号不合法。")
    try:
        _validated_project_root(pid)
    except ReviewStateError as exc:
        raise _evidence_unsafe_or_invalid(exc) from None
    try:
        film_state = fd.read_project_film(pid)
    except fd.FilmError as exc:
        code = ("REVIEW_EVIDENCE_UNSAFE"
                if exc.code in {"FILM_PATH_UNSAFE", "PROJECT_PATH_OUTSIDE_STORAGE",
                                "PROJECT_AUTHORITY_UNKNOWN"}
                else "REVIEW_EVIDENCE_INVALID")
        raise ReviewEvidenceError(code, "影片文档不可读取。") from None
    if not film_state.get("exists"):
        raise ReviewEvidenceError("FILM_NOT_INITIALIZED", "当前项目尚未初始化 film.html")
    if str(film_state.get("rev") or "") != revision:
        raise ReviewEvidenceError(
            "REVISION_CONFLICT", "影片文档已变化；请重新载入后再读取证据。")
    try:
        reviews = _reviews_dir(pid, create=False)
    except ReviewStateError as exc:
        raise _evidence_unsafe_or_invalid(exc) from None
    if reviews is None:
        raise ReviewEvidenceError("REVIEW_EVIDENCE_NOT_FOUND", "审看证据不存在。")
    try:
        state_path = review_state_path(pid, create=False)
    except ReviewStateError as exc:
        raise _evidence_unsafe_or_invalid(exc) from None
    if state_path is None:
        raise ReviewEvidenceError("REVIEW_EVIDENCE_NOT_FOUND", "审看证据不存在。")
    try:
        path_info = state_path.lstat()
    except FileNotFoundError:
        raise ReviewEvidenceError("REVIEW_EVIDENCE_NOT_FOUND", "审看证据不存在。") from None
    except OSError:
        raise ReviewEvidenceError("REVIEW_EVIDENCE_UNSAFE", "审看状态不可验证。") from None
    if _is_reparse_stat(path_info) or not stat.S_ISREG(path_info.st_mode):
        raise ReviewEvidenceError("REVIEW_EVIDENCE_UNSAFE", "审看状态不是普通文件。")
    # lstat followed by Path.read_text() leaves a replacement window: an attacker
    # could swap the state file after validation and make read_text follow it.
    # Reuse the same no-follow handle + fstat identity check used for screenshots,
    # and verify the containing directory chain again after the read.
    try:
        state_candidate, state_chain_before = _screenshot_path(reviews, REVIEW_STATE_NAME)
        state_bytes = _read_screenshot(state_candidate, state_chain_before[-1][1])
        _, state_chain_after = _screenshot_path(reviews, REVIEW_STATE_NAME)
    except ReviewStateError as exc:
        raise _evidence_unsafe_or_invalid(exc) from None
    if state_chain_after != state_chain_before:
        raise ReviewEvidenceError(
            "REVIEW_EVIDENCE_UNSAFE", "审看状态路径链在读取期间发生变化。")
    try:
        state_payload = json.loads(state_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ReviewEvidenceError(
            "REVIEW_EVIDENCE_SCREENSHOT_INVALID", "审看状态无法读取。") from None
    if (not isinstance(state_payload, dict)
            or state_payload.get("schema") != REVIEW_STATE_SCHEMA):
        raise ReviewEvidenceError(
            "REVIEW_EVIDENCE_SCREENSHOT_INVALID", "审看状态结构不合法。")
    items = state_payload.get("items")
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise ReviewEvidenceError(
            "REVIEW_EVIDENCE_SCREENSHOT_INVALID", "审看状态条目不合法。")
    matches = [
        entry for entry in items
        if isinstance(entry, dict) and entry.get("id") == review_item_id]
    if len(matches) != 1:
        raise ReviewEvidenceError("REVIEW_EVIDENCE_NOT_FOUND", "审看记录不存在或不唯一。")
    item = matches[0]
    if item.get("type") != "annotation":
        raise ReviewEvidenceError(
            "REVIEW_EVIDENCE_NOT_ANNOTATION", "只有标注记录可以生成证据包。")
    item_revision = item.get("film_revision")
    if not isinstance(item_revision, str) or item_revision.strip() != revision:
        raise ReviewEvidenceError(
            "REVISION_CONFLICT", "审看记录声明的影片版本与当前版本不一致。")
    raw_geometry = item.get("geometry")
    if not isinstance(raw_geometry, dict):
        raise ReviewEvidenceError("REVIEW_EVIDENCE_INVALID", "标注缺少 geometry。")
    try:
        geometry = _validate_geometry(raw_geometry)
    except ReviewStateError:
        raise ReviewEvidenceError("REVIEW_EVIDENCE_INVALID", "标注 geometry 不合法。") from None
    clip_id = item.get("clip_id")
    if not isinstance(clip_id, str) or not clip_id.strip():
        raise ReviewEvidenceError("REVIEW_EVIDENCE_INVALID", "标注缺少 clip_id。")
    clip_id = clip_id.strip()
    raw_time = item.get("time")
    if (isinstance(raw_time, bool)
            or not isinstance(raw_time, (int, float))
            or not math.isfinite(float(raw_time))):
        raise ReviewEvidenceError("REVIEW_EVIDENCE_INVALID", "标注 time 必须是有限数字。")
    frame_time = float(raw_time)
    screenshot = item.get("screenshot")
    if not isinstance(screenshot, dict):
        raise ReviewEvidenceError("REVIEW_EVIDENCE_INVALID", "标注缺少 screenshot。")
    snapshot = item.get("resource_snapshot")
    if not isinstance(snapshot, dict) or not snapshot:
        raise ReviewEvidenceError(
            "REVIEW_EVIDENCE_INVALID", "标注缺少 resource_snapshot。")
    doc = film_state.get("doc") or {}
    clips = [
        clip
        for track in (doc.get("tracks") or [])
        if isinstance(track, dict)
        for clip in (track.get("clips") or [])
        if isinstance(clip, dict)
    ]
    clip_matches = [clip for clip in clips if clip.get("id") == clip_id]
    if (len(clip_matches) != 1
            or clip_matches[0].get("tag") not in {"video", "img", "iframe"}):
        raise ReviewEvidenceError(
            "REVIEW_EVIDENCE_CLIP_NOT_FOUND", "标注片段不在当前影片的可视轨道中。")
    clip = clip_matches[0]
    try:
        attrs = clip.get("attrs") or {}
        at = float(attrs.get("at", 0))
        end = fd.clip_end(clip)
    except (TypeError, ValueError, fd.FilmError):
        raise ReviewEvidenceError("REVIEW_EVIDENCE_INVALID", "标注片段区间不合法。") from None
    if end is None or not math.isfinite(at) or not math.isfinite(float(end)):
        raise ReviewEvidenceError("REVIEW_EVIDENCE_INVALID", "标注片段缺少明确源区间。")
    if not (at <= frame_time < float(end)):
        raise ReviewEvidenceError(
            "REVIEW_EVIDENCE_TIME_OUT_OF_RANGE", "标注时间不在片段区间内。")
    rel_path = screenshot.get("path")
    digest = screenshot.get("sha256")
    if not isinstance(rel_path, str) or not isinstance(digest, str):
        raise ReviewEvidenceError("REVIEW_EVIDENCE_INVALID", "截图字段不合法。")
    if not _EVIDENCE_SCREENSHOT_RE.fullmatch(rel_path):
        raise ReviewEvidenceError(
            "REVIEW_EVIDENCE_SCREENSHOT_INVALID", "截图路径不符合内容寻址格式。")
    if not _SHA_RE.fullmatch(digest) or rel_path != f"screenshots/{digest}.png":
        raise ReviewEvidenceError(
            "REVIEW_EVIDENCE_SCREENSHOT_INVALID", "截图摘要或路径摘要不匹配。")
    try:
        _validate_screenshot(reviews, {"path": rel_path, "sha256": digest})
        candidate, before_chain = _screenshot_path(reviews, rel_path)
        png_bytes = _read_screenshot(candidate, before_chain[-1][1])
        _, after_chain = _screenshot_path(reviews, rel_path)
    except ReviewStateError as exc:
        raise _evidence_unsafe_or_invalid(exc) from None
    if after_chain != before_chain:
        raise ReviewEvidenceError(
            "REVIEW_EVIDENCE_SCREENSHOT_INVALID", "截图路径链在读取期间发生变化。")
    if not isinstance(png_bytes, bytes) or hashlib.sha256(png_bytes).hexdigest() != digest:
        raise ReviewEvidenceError(
            "REVIEW_EVIDENCE_SCREENSHOT_INVALID", "截图 SHA-256 不匹配。")
    if not png_bytes.startswith(_PNG_SIGNATURE):
        raise ReviewEvidenceError(
            "REVIEW_EVIDENCE_SCREENSHOT_INVALID", "截图不是 PNG 字节。")
    try:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(png_bytes)) as image:
            if image.format != "PNG":
                raise ValueError("unexpected image format")
            image.verify()
    except Exception:
        raise ReviewEvidenceError(
            "REVIEW_EVIDENCE_SCREENSHOT_INVALID", "截图不是可解码的 PNG。") from None
    return {
        "project_id": pid,
        "film_revision": revision,
        "review_item_id": review_item_id,
        "clip_id": clip_id,
        "frame_time": frame_time,
        "geometry": geometry,
        "screenshot": {
            "path": rel_path,
            "sha256": digest,
            "byte_length": len(png_bytes),
            "mime_type": "image/png",
        },
        "resource_snapshot": copy.deepcopy(snapshot),
        "png_bytes": png_bytes,
    }
