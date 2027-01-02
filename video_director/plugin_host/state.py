"""Project-scoped plugin enable/disable state for the plugin host.

State is plugin metadata only and lives at
``<project>/.video-director/plugin-state/state.json``.  It never stores or
modifies the film timeline, clips, revisions, media or review data.  Reads are
side-effect free; writes are atomic under the existing project lock.
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

from video_director import config
from video_director import film_document as fd
from video_director.plugin_host.manifest import PLUGIN_ID_RE
from video_director.project_lock import project_lock

PLUGIN_STATE_SCHEMA = "video-director-plugin-state/1"
PLUGIN_STATE_PARTS = (".video-director", "plugin-state")
PLUGIN_STATE_NAME = "state.json"
PLUGIN_STATE_REF = ".video-director/plugin-state/state.json"
LOCAL_PLUGIN_PARTS = (".video-director", "plugins")
MAX_STATE_BYTES = 64 * 1024
MAX_DISABLED_IDS = 256
_REPARSE_POINT_ATTRIBUTE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_ORIGINAL_COMPOSER_STORAGE_ROOT = config.composer_storage_root


class PluginStateError(RuntimeError):
    """Plugin state paths or contents failed a fail-closed validation."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _is_reparse_stat(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        int(getattr(info, "st_file_attributes", 0) or 0)
        & _REPARSE_POINT_ATTRIBUTE
    )


def _assert_real_directory(path: Path, root: Path) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise PluginStateError(
            "PLUGIN_PATH_UNSAFE", "插件状态路径不可验证。") from exc
    if _is_reparse_stat(info) or not stat.S_ISDIR(info.st_mode):
        raise PluginStateError(
            "PLUGIN_PATH_UNSAFE", "插件状态路径包含符号链接、junction 或非普通目录。")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise PluginStateError(
            "PLUGIN_PATH_UNSAFE", "插件状态路径不可解析。") from exc
    if os.path.normcase(str(resolved)) != os.path.normcase(str(path)):
        raise PluginStateError("PLUGIN_PATH_UNSAFE", "插件状态路径发生重定向。")
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise PluginStateError("PLUGIN_PATH_UNSAFE", "插件状态路径逃逸当前项目。") from exc


def _readonly_storage_root() -> Path:
    """Resolve the configured storage root to an absolute path without creating it.

    ``config.composer_storage_root`` accepts relative VIDEO_DIRECTOR_STORAGE_ROOT
    values.  Normalize those against the process working directory before the
    path-safety checks; do not use Path.resolve() here because it follows links.
    The later resolved-vs-absolute comparison rejects symlink/reparse redirection.
    """
    if config.composer_storage_root is not _ORIGINAL_COMPOSER_STORAGE_ROOT:
        configured_root = Path(config.composer_storage_root())
    else:
        configured = os.environ.get("VIDEO_DIRECTOR_STORAGE_ROOT", "").strip()
        if configured:
            configured_root = Path(configured).expanduser()
        else:
            configured_root = (
                Path(config.__file__).resolve().parent.parent / "storage" / "composer"
            )
    return Path(os.path.abspath(os.fspath(configured_root)))


def _validated_project_root(project_id: str) -> Path:
    pid = fd.validate_project_id(project_id)
    raw_storage = _readonly_storage_root()
    _assert_real_directory(raw_storage, raw_storage)
    raw_project = raw_storage / pid
    try:
        info = raw_project.lstat()
    except OSError as exc:
        raise PluginStateError(
            "PLUGIN_PATH_UNSAFE", "项目根目录不可验证或不存在。") from exc
    if _is_reparse_stat(info) or not stat.S_ISDIR(info.st_mode):
        raise PluginStateError(
            "PLUGIN_PATH_UNSAFE", "项目根目录是符号链接、junction 或其他重解析点。")
    try:
        resolved_storage = raw_storage.resolve(strict=True)
        resolved = raw_project.resolve(strict=True)
    except OSError as exc:
        raise PluginStateError(
            "PLUGIN_PATH_UNSAFE", "项目根目录不可解析。") from exc
    if os.path.normcase(str(resolved.parent)) != os.path.normcase(
            str(resolved_storage)):
        raise PluginStateError("PLUGIN_PATH_UNSAFE", "项目根目录不在当前 storage root 内。")
    if resolved.name.casefold() != pid.casefold():
        raise PluginStateError("PLUGIN_PATH_UNSAFE", "项目根目录解析到另一个项目。")
    try:
        expected = (resolved_storage / pid).resolve(strict=True)
    except OSError as exc:
        raise PluginStateError(
            "PLUGIN_PATH_UNSAFE", "项目根目录不可解析。") from exc
    if os.path.normcase(str(expected)) != os.path.normcase(str(resolved)):
        raise PluginStateError("PLUGIN_PATH_UNSAFE", "项目根目录归属不一致。")
    return resolved


def _state_dir(project_id: str, *, create: bool) -> Path | None:
    root = _validated_project_root(project_id)
    current = root
    for part in PLUGIN_STATE_PARTS:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if not create:
                return None
            try:
                current.mkdir()
            except FileExistsError:
                pass
            except OSError as exc:
                raise PluginStateError(
                    "PLUGIN_STATE_UNSAFE", "插件状态目录创建失败。") from exc
            info = None
        except OSError as exc:
            raise PluginStateError(
                "PLUGIN_STATE_UNSAFE", "插件状态目录不可验证。") from exc
        if info is not None and (
                _is_reparse_stat(info) or not stat.S_ISDIR(info.st_mode)):
            raise PluginStateError("PLUGIN_STATE_UNSAFE", "插件状态路径不是普通目录。")
        _assert_real_directory(current, root)
    return current


def local_plugin_manifest_dir(project_id: str) -> Path | None:
    """Resolve ``<project>/.video-director/plugins`` without side effects.

    Missing directories are normal and return ``None``; nothing is created.
    Linked, reparse, redirected or escaped paths fail closed with
    ``PLUGIN_PATH_UNSAFE`` and never include raw filesystem error paths.
    """
    pid = fd.validate_project_id(project_id)
    root = _validated_project_root(pid)
    current = root
    for part in LOCAL_PLUGIN_PARTS:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise PluginStateError(
                "PLUGIN_PATH_UNSAFE", "本地插件目录不可验证。") from exc
        if _is_reparse_stat(info) or not stat.S_ISDIR(info.st_mode):
            raise PluginStateError(
                "PLUGIN_PATH_UNSAFE",
                "本地插件目录不是普通目录或包含符号链接、junction 或重解析点。",
            )
        _assert_real_directory(current, root)
    return current


def plugin_state_path(project_id: str, *, create: bool = False) -> Path | None:
    directory = _state_dir(project_id, create=create)
    if directory is None:
        return None
    path = directory / PLUGIN_STATE_NAME
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    except OSError as exc:
        raise PluginStateError(
            "PLUGIN_STATE_UNSAFE", "插件状态不可验证。") from exc
    if _is_reparse_stat(info) or not stat.S_ISREG(info.st_mode):
        raise PluginStateError("PLUGIN_STATE_UNSAFE", "插件状态不是普通文件。")
    return path


def _default_state() -> dict[str, Any]:
    return {"schema": PLUGIN_STATE_SCHEMA, "disabled": []}


def validate_plugin_state(payload: Any) -> dict[str, Any]:
    """Validate and normalize the persisted plugin-state document."""
    if not isinstance(payload, dict):
        raise PluginStateError("INVALID_PLUGIN_STATE", "插件状态必须是 JSON 对象")
    if set(payload) != {"schema", "disabled"}:
        raise PluginStateError("INVALID_PLUGIN_STATE", "插件状态字段不合法")
    if payload.get("schema") != PLUGIN_STATE_SCHEMA:
        raise PluginStateError("INVALID_PLUGIN_STATE", "插件状态 schema 不受支持")
    disabled = payload.get("disabled")
    if (not isinstance(disabled, list)
            or len(disabled) > MAX_DISABLED_IDS):
        raise PluginStateError(
            "INVALID_PLUGIN_STATE",
            f"插件状态 disabled 必须是 0–{MAX_DISABLED_IDS} 项的列表")
    normalized: set[str] = set()
    for item in disabled:
        if not isinstance(item, str) or not PLUGIN_ID_RE.fullmatch(item):
            raise PluginStateError("INVALID_PLUGIN_STATE", "插件状态包含非法插件 ID")
        normalized.add(item)
    return {"schema": PLUGIN_STATE_SCHEMA, "disabled": sorted(normalized)}


def _read_state_bytes(path: Path) -> bytes:
    try:
        with path.open("rb") as handle:
            info = os.fstat(handle.fileno())
            if _is_reparse_stat(info) or not stat.S_ISREG(info.st_mode):
                raise PluginStateError("PLUGIN_STATE_UNSAFE", "插件状态不是普通文件。")
            # Bounded read: never trust an earlier lstat size against a swap.
            data = handle.read(MAX_STATE_BYTES + 1)
    except OSError as exc:
        raise PluginStateError(
            "PLUGIN_STATE_UNREADABLE", "插件状态无法读取。") from exc
    if len(data) > MAX_STATE_BYTES:
        raise PluginStateError(
            "INVALID_PLUGIN_STATE", f"插件状态超过 {MAX_STATE_BYTES} 字节")
    return data


def _load_state_unlocked(project_id: str) -> dict[str, Any]:
    path = plugin_state_path(project_id, create=False)
    if path is None:
        return _default_state()
    try:
        path.lstat()
    except FileNotFoundError:
        return _default_state()
    except OSError as exc:
        raise PluginStateError(
            "PLUGIN_STATE_UNREADABLE", "插件状态无法读取。") from exc
    raw = _read_state_bytes(path)
    try:
        payload = json.loads(raw.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise PluginStateError(
            "INVALID_PLUGIN_STATE", "插件状态不是合法 UTF-8 JSON") from exc
    return validate_plugin_state(payload)


def read_plugin_state(project_id: str) -> dict[str, Any]:
    """Read one project's plugin state without creating any directory/file."""
    pid = fd.validate_project_id(project_id)
    _validated_project_root(pid)
    return _load_state_unlocked(pid)


def set_plugin_enabled(
    project_id: str, plugin_id: str, *, enabled: bool,
) -> dict[str, Any]:
    """Persist one plugin's enabled/disabled flag atomically under project lock."""
    pid = fd.validate_project_id(project_id)
    if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.fullmatch(plugin_id):
        raise PluginStateError("INVALID_PLUGIN_ID", "插件 ID 格式无效")
    if not isinstance(enabled, bool):
        raise PluginStateError("INVALID_PLUGIN_STATE", "enabled 必须是布尔值")
    _validated_project_root(pid)
    with project_lock(pid):
        _validated_project_root(pid)
        state = _load_state_unlocked(pid)
        disabled = set(state["disabled"])
        if enabled:
            disabled.discard(plugin_id)
        else:
            disabled.add(plugin_id)
        normalized = validate_plugin_state({
            "schema": PLUGIN_STATE_SCHEMA,
            "disabled": sorted(disabled),
        })
        path = plugin_state_path(pid, create=True)
        if path is None:
            raise PluginStateError("PLUGIN_STATE_UNSAFE", "插件状态路径不可用")
        from video_director.project_history import _write_atomic_bytes
        try:
            _write_atomic_bytes(
                path,
                json.dumps(normalized, ensure_ascii=False, sort_keys=True, indent=2)
                .encode("utf-8"),
            )
        except OSError as exc:
            raise PluginStateError(
                "PLUGIN_STATE_UNSAFE", "插件状态写入失败。") from exc
        return normalized
