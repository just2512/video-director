"""B6 phase 1: strict schema and discovery for plugin manifests.

This is a *manifest* layer, not a plugin execution sandbox.  It validates
fixed, path-free metadata for built-in plugins and project-local extension
manifests and never imports, resolves or executes plugin code.  The existing AI
capability registry (``video_director.capability_registry``) stays the single
capability catalogue; here we only check that a plugin's declared capabilities
belong to the host's small supported workbench capability set.

Unknown fields, unsafe entrypoints, unsupported API versions or capabilities
and duplicate plugin IDs are rejected fail-closed with stable, readable codes.
"""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Any

SUPPORTED_API_VERSION = "1"
PLUGIN_TYPES = frozenset({"workbench", "service", "asset_provider", "workflow"})
HOST_CAPABILITIES = frozenset({
    "film.edit.timeline.read",
    "film.edit.timeline.write",
    "film.screening.view",
    "film.screening.annotate",
    "film.grade.read",
    "film.grade.preview",
    "film.grade.apply",
    "film.history.read",
    "film.history.restore",
})
MANIFEST_FIELDS = frozenset({
    "id", "version", "api_version", "type", "entrypoint", "capabilities",
    "permissions",
})
PERMISSION_FIELDS = ("project_read", "project_write", "network")
MAX_MANIFEST_BYTES = 16 * 1024
MAX_LOCAL_MANIFESTS = 32
LOCAL_PLUGIN_SOURCE = "project"
MAX_CAPABILITIES = 64
MAX_ENTRYPOINT_LENGTH = 200
PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,127}$")
_VERSION_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
)
_CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*){1,4}$")
_ENTRY_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SAFE_ECHO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,31}$")
_REPARSE_POINT_ATTRIBUTE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _safe_echo(value: Any) -> str:
    """Echo a manifest scalar only when it matches a bounded safe identifier.

    Diagnostics must stay readable for ordinary version/field values without
    echoing arbitrary manifest strings (paths, secrets or raw JSON content).
    """
    if isinstance(value, str) and _SAFE_ECHO_RE.fullmatch(value):
        return value
    return "<redacted>"


class PluginManifestError(ValueError):
    """A plugin manifest failed schema, compatibility or safety validation."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def builtin_manifest_dir() -> Path:
    """Fixed, package-owned directory for built-in plugin manifests."""
    return Path(__file__).resolve().parent / "builtin"


def _is_link(metadata: os.stat_result) -> bool:
    return stat.S_ISLNK(metadata.st_mode) or bool(
        int(getattr(metadata, "st_file_attributes", 0) or 0)
        & _REPARSE_POINT_ATTRIBUTE
    )


def _validate_entrypoint(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise PluginManifestError(
            "INVALID_PLUGIN_ENTRYPOINT", "插件 entrypoint 必须是非空字符串")
    if len(value) > MAX_ENTRYPOINT_LENGTH:
        raise PluginManifestError(
            "INVALID_PLUGIN_ENTRYPOINT",
            f"插件 entrypoint 超过 {MAX_ENTRYPOINT_LENGTH} 字符")
    if "\\" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise PluginManifestError(
            "INVALID_PLUGIN_ENTRYPOINT", "插件 entrypoint 不能包含反斜杠或控制字符")
    if value.startswith("/") or ":" in value:
        raise PluginManifestError(
            "INVALID_PLUGIN_ENTRYPOINT", "插件 entrypoint 必须是相对引用")
    segments = value.split("/")
    if not (1 <= len(segments) <= 4):
        raise PluginManifestError(
            "INVALID_PLUGIN_ENTRYPOINT", "插件 entrypoint 路径层级必须为 1–4 段")
    for segment in segments:
        if segment in {".", ".."} or not _ENTRY_SEGMENT_RE.fullmatch(segment):
            raise PluginManifestError(
                "INVALID_PLUGIN_ENTRYPOINT",
                "插件 entrypoint 包含不安全或非法路径段")
    return value


def validate_manifest(payload: Any) -> dict[str, Any]:
    """Validate and normalize one plugin manifest. Strict, fail-closed."""
    if not isinstance(payload, dict):
        raise PluginManifestError(
            "INVALID_PLUGIN_MANIFEST", "插件 Manifest 必须是 JSON 对象")
    keys = set(payload)
    missing = sorted(MANIFEST_FIELDS - keys)
    extra = sorted(keys - MANIFEST_FIELDS, key=str)
    if missing:
        raise PluginManifestError(
            "INVALID_PLUGIN_MANIFEST",
            "插件 Manifest 缺少字段：" + ", ".join(missing))
    if extra:
        raise PluginManifestError(
            "INVALID_PLUGIN_MANIFEST",
            "插件 Manifest 包含未知字段："
            + ", ".join(_safe_echo(item) for item in extra))

    plugin_id = payload["id"]
    if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.fullmatch(plugin_id):
        raise PluginManifestError(
            "INVALID_PLUGIN_ID",
            "插件 id 必须由小写字母/数字/._- 组成且长度为 3–128")

    version = payload["version"]
    if (not isinstance(version, str) or len(version) > 64
            or not _VERSION_RE.fullmatch(version)):
        raise PluginManifestError(
            "INVALID_PLUGIN_VERSION",
            "插件 version 必须是合法语义化版本（major.minor.patch）")

    api_version = payload["api_version"]
    if not isinstance(api_version, str):
        raise PluginManifestError(
            "UNSUPPORTED_PLUGIN_API_VERSION",
            f"插件 API 版本必须是字符串；当前仅支持 {SUPPORTED_API_VERSION!r}")
    if api_version != SUPPORTED_API_VERSION:
        raise PluginManifestError(
            "UNSUPPORTED_PLUGIN_API_VERSION",
            f"插件 API 版本 {_safe_echo(api_version)!r} 不受支持；当前仅支持 "
            f"{SUPPORTED_API_VERSION!r}")

    plugin_type = payload["type"]
    if not isinstance(plugin_type, str) or plugin_type not in PLUGIN_TYPES:
        raise PluginManifestError(
            "INVALID_PLUGIN_TYPE",
            "插件 type 必须是 " + ", ".join(sorted(PLUGIN_TYPES)) + " 之一")

    entrypoint = _validate_entrypoint(payload["entrypoint"])

    capabilities = payload["capabilities"]
    if (not isinstance(capabilities, list)
            or not (1 <= len(capabilities) <= MAX_CAPABILITIES)):
        raise PluginManifestError(
            "INVALID_PLUGIN_CAPABILITIES",
            f"插件 capabilities 必须是 1–{MAX_CAPABILITIES} 项的列表")
    normalized_capabilities: list[str] = []
    for item in capabilities:
        if (not isinstance(item, str) or len(item) > 64
                or not _CAPABILITY_RE.fullmatch(item)):
            raise PluginManifestError(
                "INVALID_PLUGIN_CAPABILITIES",
                "插件 capability 必须是小写点分标识符")
        if item in normalized_capabilities:
            raise PluginManifestError(
                "INVALID_PLUGIN_CAPABILITIES",
                f"插件 capability 重复：{item}")
        if item not in HOST_CAPABILITIES:
            raise PluginManifestError(
                "UNSUPPORTED_PLUGIN_CAPABILITY",
                f"插件声明的 capability 不受宿主支持：{item}")
        normalized_capabilities.append(item)

    permissions_raw = payload["permissions"]
    if not isinstance(permissions_raw, dict):
        raise PluginManifestError(
            "INVALID_PLUGIN_PERMISSIONS", "插件 permissions 必须是对象")
    unknown_permissions = sorted(
        (key for key in permissions_raw if key not in PERMISSION_FIELDS),
        key=str,
    )
    if unknown_permissions:
        raise PluginManifestError(
            "INVALID_PLUGIN_PERMISSIONS",
            "插件 permissions 包含未知字段："
            + ", ".join(_safe_echo(item) for item in unknown_permissions))
    permissions: dict[str, bool] = {}
    for name in PERMISSION_FIELDS:
        raw_value = permissions_raw.get(name, False)
        if not isinstance(raw_value, bool):
            raise PluginManifestError(
                "INVALID_PLUGIN_PERMISSIONS",
                f"插件权限 {name} 必须是布尔值")
        permissions[name] = raw_value

    return {
        "id": plugin_id,
        "version": version,
        "api_version": api_version,
        "type": plugin_type,
        "entrypoint": entrypoint,
        "capabilities": normalized_capabilities,
        "permissions": permissions,
    }


def _read_manifest_bytes(path: Path) -> bytes:
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise PluginManifestError(
            "PLUGIN_MANIFEST_UNREADABLE", "插件 Manifest 无法读取"
        ) from exc
    if _is_link(metadata) or not stat.S_ISREG(metadata.st_mode):
        raise PluginManifestError(
            "UNSAFE_PLUGIN_MANIFEST", "插件 Manifest 必须是普通文件")
    if metadata.st_size > MAX_MANIFEST_BYTES:
        raise PluginManifestError(
            "PLUGIN_MANIFEST_TOO_LARGE",
            f"插件 Manifest 超过 {MAX_MANIFEST_BYTES} 字节")
    try:
        with path.open("rb") as handle:
            info = os.fstat(handle.fileno())
            if _is_link(info) or not stat.S_ISREG(info.st_mode):
                raise PluginManifestError(
                    "UNSAFE_PLUGIN_MANIFEST", "插件 Manifest 必须是普通文件")
            # Bounded read: never trust the earlier lstat size against a swap.
            data = handle.read(MAX_MANIFEST_BYTES + 1)
    except OSError as exc:
        raise PluginManifestError(
            "PLUGIN_MANIFEST_UNREADABLE", "插件 Manifest 无法读取"
        ) from exc
    if len(data) > MAX_MANIFEST_BYTES:
        raise PluginManifestError(
            "PLUGIN_MANIFEST_TOO_LARGE",
            f"插件 Manifest 超过 {MAX_MANIFEST_BYTES} 字节")
    return data


def load_manifest_file(path: Path) -> dict[str, Any]:
    """Read and strictly validate one manifest JSON file."""
    if not isinstance(path, Path):
        path = Path(path)
    data = _read_manifest_bytes(path)
    try:
        payload = json.loads(data.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PluginManifestError(
            "INVALID_PLUGIN_MANIFEST", "插件 Manifest 不是合法 UTF-8 JSON"
        ) from exc
    return validate_manifest(payload)


def _diagnostic_plugin_id(payload: Any) -> str | None:
    if (isinstance(payload, dict) and isinstance(payload.get("id"), str)
            and PLUGIN_ID_RE.fullmatch(payload["id"])):
        return payload["id"]
    return None


def _load_manifest_entry(
    entry: Path,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Load one candidate manifest file into ``(manifest, diagnostic)``.

    Diagnostics carry only the file name, a fixed code and a fixed reason;
    never an absolute path or raw manifest content.
    """
    payload: Any = None
    try:
        data = _read_manifest_bytes(entry)
        payload = json.loads(data.decode("utf-8", errors="strict"))
        manifest = validate_manifest(payload)
    except PluginManifestError as exc:
        return None, {
            "source": entry.name,
            "plugin_id": _diagnostic_plugin_id(payload),
            "code": exc.code,
            "reason": str(exc),
        }
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return None, {
            "source": entry.name,
            "plugin_id": None,
            "code": "INVALID_PLUGIN_MANIFEST",
            "reason": "插件 Manifest 不是合法 UTF-8 JSON",
        }
    return manifest, None


def _collect_entry(
    entry: Path,
    seen: dict[str, str],
    diagnostics: list[dict[str, Any]],
    *,
    origin: str | None = None,
) -> dict[str, Any] | None:
    manifest, diagnostic = _load_manifest_entry(entry)
    if diagnostic is not None:
        if origin is not None:
            diagnostic["origin"] = origin
        diagnostics.append(diagnostic)
        return None
    assert manifest is not None
    existing = seen.get(manifest["id"])
    if existing is not None:
        duplicate = {
            "source": entry.name,
            "plugin_id": manifest["id"],
            "code": "DUPLICATE_PLUGIN_ID",
            "reason": f"插件 ID 重复：{manifest['id']}（已从 {existing} 加载）",
        }
        if origin is not None:
            duplicate["origin"] = origin
        diagnostics.append(duplicate)
        return None
    seen[manifest["id"]] = entry.name
    return manifest


def discover_manifests(
    directory: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Discover built-in manifests from one fixed directory.

    Returns ``(manifests, diagnostics)``. Invalid or incompatible manifests are
    never loaded: they become fixed-code diagnostics without absolute paths or
    raw content. Duplicate IDs are rejected after the first sorted valid file.
    """
    root = builtin_manifest_dir() if directory is None else Path(directory)
    try:
        metadata = root.lstat()
    except OSError as exc:
        raise PluginManifestError(
            "PLUGIN_DISCOVERY_FAILED", "插件目录不可用") from exc
    if _is_link(metadata) or not stat.S_ISDIR(metadata.st_mode):
        raise PluginManifestError(
            "PLUGIN_DISCOVERY_FAILED", "插件目录必须是普通目录")
    try:
        entries = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        raise PluginManifestError(
            "PLUGIN_DISCOVERY_FAILED", "插件目录无法枚举") from exc

    manifests: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    seen: dict[str, str] = {}
    for entry in entries:
        if entry.suffix.lower() != ".json":
            continue
        manifest = _collect_entry(entry, seen, diagnostics)
        if manifest is not None:
            manifests.append(manifest)
    return manifests, diagnostics


def discover_local_manifests(
    directory: Path | None,
    *,
    reserved_ids: frozenset[str] | set[str] = frozenset(),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Discover project-local manifests from one validated directory.

    Missing directory is normal and side-effect free.  Only ``.json`` entries
    are considered, scanned in sorted filename order and capped at
    ``MAX_LOCAL_MANIFESTS``.  Built-in IDs and earlier sorted local IDs are
    authoritative: duplicates become ``DUPLICATE_PLUGIN_ID`` diagnostics and
    are never loaded.  Non-directory, linked or unreadable roots fail closed.
    """
    if directory is None:
        return [], []
    root = Path(directory)
    try:
        metadata = root.lstat()
    except FileNotFoundError:
        return [], []
    except OSError as exc:
        raise PluginManifestError(
            "PLUGIN_DISCOVERY_FAILED", "本地插件目录不可用") from exc
    if _is_link(metadata) or not stat.S_ISDIR(metadata.st_mode):
        raise PluginManifestError(
            "PLUGIN_DISCOVERY_FAILED", "本地插件目录必须是普通目录")
    try:
        entries = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        raise PluginManifestError(
            "PLUGIN_DISCOVERY_FAILED", "本地插件目录无法枚举") from exc

    json_entries = [
        entry for entry in entries if entry.suffix.lower() == ".json"
    ]
    diagnostics: list[dict[str, Any]] = []
    if len(json_entries) > MAX_LOCAL_MANIFESTS:
        skipped_count = len(json_entries) - MAX_LOCAL_MANIFESTS
        diagnostics.append({
            "origin": LOCAL_PLUGIN_SOURCE,
            "source": json_entries[MAX_LOCAL_MANIFESTS].name,
            "plugin_id": None,
            "code": "PLUGIN_MANIFEST_LIMIT_EXCEEDED",
            "reason": (
                f"本地插件 Manifest 数量超过上限 {MAX_LOCAL_MANIFESTS}，"
                f"其余 {skipped_count} 个文件已忽略"
            ),
        })
        json_entries = json_entries[:MAX_LOCAL_MANIFESTS]

    manifests: list[dict[str, Any]] = []
    seen: dict[str, str] = {plugin_id: "内置插件" for plugin_id in reserved_ids}
    for entry in json_entries:
        manifest = _collect_entry(
            entry, seen, diagnostics, origin=LOCAL_PLUGIN_SOURCE)
        if manifest is not None:
            manifests.append(manifest)
    return manifests, diagnostics
