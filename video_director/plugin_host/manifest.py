"""B6 phase 1: strict schema and discovery for built-in plugin manifests.

This is a *manifest* layer, not a plugin execution sandbox.  It validates
fixed, path-free metadata for built-in plugins and never imports, resolves or
executes plugin code.  The existing AI capability registry
(``video_director.capability_registry``) stays the single capability catalogue;
here we only check that a plugin's declared capabilities belong to the host's
small supported workbench capability set.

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
MAX_CAPABILITIES = 64
MAX_ENTRYPOINT_LENGTH = 200
PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,127}$")
_VERSION_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
)
_CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*){1,4}$")
_ENTRY_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_REPARSE_POINT_ATTRIBUTE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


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
    extra = sorted(keys - MANIFEST_FIELDS)
    if missing:
        raise PluginManifestError(
            "INVALID_PLUGIN_MANIFEST",
            "插件 Manifest 缺少字段：" + ", ".join(missing))
    if extra:
        raise PluginManifestError(
            "INVALID_PLUGIN_MANIFEST",
            "插件 Manifest 包含未知字段：" + ", ".join(str(item) for item in extra))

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
            f"插件 API 版本 {api_version!r} 不受支持；当前仅支持 "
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
        key for key in permissions_raw if key not in PERMISSION_FIELDS)
    if unknown_permissions:
        raise PluginManifestError(
            "INVALID_PLUGIN_PERMISSIONS",
            "插件 permissions 包含未知字段："
            + ", ".join(str(item) for item in unknown_permissions))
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
            "PLUGIN_MANIFEST_UNREADABLE", f"插件 Manifest 无法读取：{exc}"
        ) from exc
    if _is_link(metadata) or not stat.S_ISREG(metadata.st_mode):
        raise PluginManifestError(
            "UNSAFE_PLUGIN_MANIFEST", "插件 Manifest 必须是普通文件")
    if metadata.st_size > MAX_MANIFEST_BYTES:
        raise PluginManifestError(
            "PLUGIN_MANIFEST_TOO_LARGE",
            f"插件 Manifest 超过 {MAX_MANIFEST_BYTES} 字节")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise PluginManifestError(
            "PLUGIN_MANIFEST_UNREADABLE", f"插件 Manifest 无法读取：{exc}"
        ) from exc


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
            "PLUGIN_DISCOVERY_FAILED", f"插件目录不可用：{exc}") from exc
    if _is_link(metadata) or not stat.S_ISDIR(metadata.st_mode):
        raise PluginManifestError(
            "PLUGIN_DISCOVERY_FAILED", "插件目录必须是普通目录")
    try:
        entries = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        raise PluginManifestError(
            "PLUGIN_DISCOVERY_FAILED", f"插件目录无法枚举：{exc}") from exc

    manifests: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    seen: dict[str, str] = {}
    for entry in entries:
        if entry.suffix.lower() != ".json":
            continue
        payload: Any = None
        try:
            data = _read_manifest_bytes(entry)
            payload = json.loads(data.decode("utf-8", errors="strict"))
            manifest = validate_manifest(payload)
        except PluginManifestError as exc:
            diagnostics.append({
                "source": entry.name,
                "plugin_id": _diagnostic_plugin_id(payload),
                "code": exc.code,
                "reason": str(exc),
            })
            continue
        except (UnicodeDecodeError, json.JSONDecodeError):
            diagnostics.append({
                "source": entry.name,
                "plugin_id": None,
                "code": "INVALID_PLUGIN_MANIFEST",
                "reason": "插件 Manifest 不是合法 UTF-8 JSON",
            })
            continue
        if manifest["id"] in seen:
            diagnostics.append({
                "source": entry.name,
                "plugin_id": manifest["id"],
                "code": "DUPLICATE_PLUGIN_ID",
                "reason": (
                    f"插件 ID 重复：{manifest['id']}"
                    f"（已从 {seen[manifest['id']]} 加载）"
                ),
            })
            continue
        seen[manifest["id"]] = entry.name
        manifests.append(manifest)
    return manifests, diagnostics
