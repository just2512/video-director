"""ProjectVersionStore: private-Git-DAG project versions for one project."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import time
from pathlib import Path
from typing import Any

from video_director import config
from video_director import film_document as fd
from video_director import history_git_store as git_store
from video_director import history_manifest as manifest_codec
from video_director import history_transaction as journal
from video_director.film_dependency_closure import compute_dependency_closure
from video_director.project_history import (
    GIT_DIRNAME,
    HEAD_REF,
    HISTORY_DIRNAME,
    MEDIA_THRESHOLD_BYTES,
    HistoryError,
    _closure_status,
    _git_dir,
    _history_root,
    _is_linked_entry,
    _is_symlink,
    _object_path,
    _parse_pointer,
    _pointer_bytes,
    _project_root,
    _read_stable,
    _safe_directory,
    _sha256_bytes,
    _store_object,
    _write_atomic_bytes,
)
from video_director.project_history import (
    _read_cas_object as _read_cas_leaf,
)
from video_director.storage_durability import atomic_replace

# Every saved version is pinned under its own ref so restoring an old version
# and saving again can never make the discarded tip unreachable.
VERSION_REF_PREFIX = "refs/heads/version"

logger = logging.getLogger(__name__)

# Shared Library assets live in the Asset Catalog, never inside the project
# root, so their manifest entry needs its own identity separate from project
# file refs.  The tree path is prefixed and the asset id syntax matches the
# catalog's own id contract.
ASSET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,127}$")
_ASSET_ENTRY_PREFIX = "asset-id/"
_ASSET_SCOPE_LIBRARY = "asset_library"
_AUDIO_LIBRARY_SCOPE = "audio_library"
_AUDIO_LIBRARY_DIRNAME = "audio_library"
_AUDIO_LIBRARY_REF_PREFIX = "../audio_library/"
_ASSET_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_SCOPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ORIGINAL_COMPOSER_STORAGE_ROOT = config.composer_storage_root
_POINTER_KINDS = ("object", "media")
_LIBRARY_ZONES = ("local", "generated", "stock")
_ASSET_SUFFIX_RE = re.compile(r"^\.[A-Za-z0-9]{1,16}$")
_ASSET_CATALOG_METADATA_KEYS = (
    "type", "source", "source_id", "source_page", "creator",
    "width", "height", "duration", "fps", "has_audio", "codec",
    "orientation", "tags", "description", "commercial_status",
    "license_note", "created_at", "content_hash",
)

_ASSET_MISSING_STATUSES = frozenset({"MISSING", "CATALOG_ENTRY_MISSING"})
_ASSET_INVALID_STATUSES = frozenset({
    "UNSAFE_PATH", "CONTENT_MISMATCH", "MANIFEST_CATALOG_MISMATCH", "INVALID",
})
_CLOSURE_STATUS_RANK = {
    "MISSING_FILM": 0,
    "MISSING_ASSETS": 1,
    "INVALID_ASSETS": 2,
    "UNKNOWN_ASSETS": 3,
    "UNRESOLVED_ASSETS": 4,
    "COMPLETE_WITH_EXTERNALS": 5,
    "COMPLETE": 6,
}


def _asset_entry_ref(asset_id: str) -> str:
    return f"{_ASSET_ENTRY_PREFIX}{asset_id}"


def _is_link_stat(info: os.stat_result) -> bool:
    mask = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(
        int(getattr(info, "st_file_attributes", 0) or 0) & mask
    )


def _validate_storage_root(root: Path) -> Path:
    """Reject a linked, reparse-point or non-directory raw storage root.

    Callers resolve the configured root afterwards; resolving first would
    follow a Windows NTFS junction and erase the reparse attribute, so the raw
    path is checked here before any ``resolve()``.  An absent root stays absent
    (read-only callers never create it).
    """
    from video_director import asset_catalog

    try:
        asset_catalog._ensure_library_path_has_no_redirects(root)
    except asset_catalog.AssetLibraryError as exc:
        raise HistoryError(f"共享素材存储根目录路径不安全，拒绝访问：{exc}") from exc
    except OSError as exc:
        raise HistoryError(f"共享素材存储根目录不可验证，拒绝访问：{exc}") from exc
    try:
        info = root.lstat()
    except FileNotFoundError:
        return root
    except OSError as exc:
        raise HistoryError(f"共享素材存储根目录不可读，拒绝访问：{exc}") from exc
    if _is_link_stat(info) or not stat.S_ISDIR(info.st_mode):
        raise HistoryError("共享素材存储根目录是符号链接、重解析点或不是目录，拒绝访问")
    return root


def _readonly_storage_root() -> Path:
    """Mirror ``config.composer_storage_root`` without creating directories.

    The raw configured root (including a legacy monkeypatched one) is
    validated before any caller resolves it.
    """
    if config.composer_storage_root is not _ORIGINAL_COMPOSER_STORAGE_ROOT:
        root = Path(config.composer_storage_root())
    else:
        configured = os.environ.get("VIDEO_DIRECTOR_STORAGE_ROOT", "").strip()
        if configured:
            root = Path(configured).expanduser()
        else:
            root = Path(config.__file__).resolve().parent.parent / "storage" / "composer"
    return _validate_storage_root(root)


def _load_catalog_readonly(storage: Path) -> dict[str, dict]:
    """Read ``assets/catalog.json`` without mkdir, locks or sidecars."""
    from video_director import asset_catalog

    assets_dir = storage / "assets"
    catalog_path = assets_dir / "catalog.json"
    try:
        asset_catalog._ensure_library_path_has_no_redirects(storage)
        asset_catalog._ensure_library_path_has_no_redirects(assets_dir)
        if (asset_catalog._is_library_redirect(storage)
                or asset_catalog._is_library_redirect(assets_dir)
                or asset_catalog._is_library_redirect(catalog_path)):
            raise asset_catalog.AssetLibraryError(
                "CATALOG_UNSAFE", "Asset Catalog path is redirected")
        storage_info = storage.lstat()
        assets_info = assets_dir.lstat()
        catalog_info = catalog_path.lstat()
    except FileNotFoundError as exc:
        raise HistoryError("共享素材台账不存在，拒绝保存历史版本") from exc
    except asset_catalog.AssetLibraryError as exc:
        code = getattr(exc, "code", "CATALOG_UNSAFE") or "CATALOG_UNSAFE"
        raise HistoryError(f"共享素材台账路径不安全，拒绝保存历史版本：{code}") from exc
    except OSError as exc:
        raise HistoryError("共享素材台账不可读，拒绝保存历史版本") from exc
    if (not stat.S_ISDIR(storage_info.st_mode)
            or not stat.S_ISDIR(assets_info.st_mode)
            or not stat.S_ISREG(catalog_info.st_mode)):
        raise HistoryError("共享素材台账不是可信的普通文件，拒绝保存历史版本")
    try:
        text = asset_catalog._read_catalog_text_verified(catalog_path)
        data = json.loads(text)
    except asset_catalog.AssetLibraryError as exc:
        code = getattr(exc, "code", "CATALOG_UNSAFE") or "CATALOG_UNSAFE"
        raise HistoryError(f"共享素材台账不可信，拒绝保存历史版本：{code}") from exc
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise HistoryError("共享素材台账损坏，拒绝保存历史版本") from exc
    if not isinstance(data, dict):
        raise HistoryError("共享素材台账损坏，拒绝保存历史版本")
    assets: dict[str, dict] = {}
    for key, item in data.items():
        if not isinstance(item, dict):
            continue
        asset_id = item.get("asset_id") or key
        if isinstance(asset_id, str) and asset_id:
            assets[asset_id] = item
    return assets


def _resolve_library_payload(
    asset_id: str, catalog: dict[str, dict], storage: Path,
) -> Path:
    """Validate a catalog entry's payload path without writing anything."""
    from video_director import asset_catalog

    entry = catalog.get(asset_id)
    if not isinstance(entry, dict):
        raise HistoryError(f"共享素材缺少 Asset Catalog 条目：{asset_id}")
    recorded_id = entry.get("asset_id")
    if isinstance(recorded_id, str) and recorded_id and recorded_id != asset_id:
        raise HistoryError(f"共享素材 Catalog 条目 ID 不一致：{asset_id}")
    raw = entry.get("file")
    if not isinstance(raw, str) or not raw.strip():
        raise HistoryError(f"共享素材 Catalog 条目缺少文件路径：{asset_id}")
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise HistoryError(f"共享素材文件路径不是绝对路径：{asset_id}")
    try:
        if asset_catalog._is_library_redirect(candidate):
            raise HistoryError(f"共享素材文件路径包含链接或重定向：{asset_id}")
        asset_catalog._ensure_library_path_has_no_redirects(candidate)
        info = candidate.lstat()
    except FileNotFoundError as exc:
        raise HistoryError(f"共享素材文件缺失：{asset_id}") from exc
    except asset_catalog.AssetLibraryError as exc:
        raise HistoryError(f"共享素材文件路径不安全：{asset_id}") from exc
    except OSError as exc:
        raise HistoryError(f"共享素材文件不可读：{asset_id}") from exc
    if _is_link_stat(info) or not stat.S_ISREG(info.st_mode):
        raise HistoryError(f"共享素材文件不是普通文件：{asset_id}")
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise HistoryError(f"共享素材文件缺失：{asset_id}") from exc
    except OSError as exc:
        raise HistoryError(f"共享素材文件无法解析：{asset_id}") from exc
    if os.path.normcase(str(candidate.absolute())) != os.path.normcase(str(resolved)):
        raise HistoryError(f"共享素材文件路径包含链接或重定向：{asset_id}")
    library_root = storage / "assets"
    allowed = {
        os.path.normcase(str((library_root / zone).resolve(strict=False)))
        for zone in ("local", "generated", "stock")
    }
    if os.path.normcase(str(resolved.parent)) not in allowed:
        raise HistoryError(f"共享素材文件不在 Library 分区内：{asset_id}")
    if resolved.stem != asset_id:
        raise HistoryError(f"共享素材文件名与 asset_id 不一致：{asset_id}")
    return resolved


def _path_within(base: Path, path: Path) -> str | None:
    """Return ``path`` relative to ``base`` as POSIX text, or None if outside.

    ``base`` itself returns None: a restore or save target must be a real
    descendant, never the directory root.
    """
    try:
        relative = path.relative_to(base)
    except ValueError:
        base_norm = os.path.normcase(os.path.abspath(str(base)))
        path_norm = os.path.normcase(os.path.abspath(str(path)))
        prefix = base_norm.rstrip("\\/") + os.sep
        if not path_norm.startswith(prefix):
            return None
        relative = Path(os.path.relpath(path_norm, base_norm))
    text = relative.as_posix()
    return None if text in ("", ".") else text


def _looks_like_audio_library_ref(ref: Any) -> bool:
    if not isinstance(ref, str):
        return False
    normalized = ref.replace("\\", "/")
    return (normalized.startswith(_AUDIO_LIBRARY_REF_PREFIX)
            or normalized == _AUDIO_LIBRARY_REF_PREFIX.rstrip("/"))


def _validate_audio_library_relative(relative: Any, asset_id: str) -> str:
    """Validate an ``audio_library`` relative payload path without traversal."""
    if not isinstance(relative, str) or not relative:
        raise HistoryError(
            f"audio_library 共享素材缺少合法相对路径：{asset_id}")
    try:
        rel = journal.validate_ref(relative)
    except journal.TransactionError as exc:
        raise HistoryError(
            f"audio_library 共享素材相对路径不安全，拒绝访问：{asset_id}：{exc}"
        ) from exc
    if not _ASSET_SUFFIX_RE.fullmatch(Path(rel).suffix):
        raise HistoryError(
            f"audio_library 共享素材扩展名不合法：{asset_id}")
    return rel


def _resolve_audio_library_target(
    storage: Path, relative: str, asset_id: str,
) -> Path:
    """Validate one ``storage/audio_library/<relative>`` target, read-only.

    Rejects absolute/traversal syntax, symlinked or reparse-point storage,
    audio_library root, ancestor directories and the target leaf itself, and
    proves the lexical target stays inside ``storage/audio_library``.  The
    lexical path is returned because ``resolve()`` would follow a link; a
    missing target is legal (restore creates it, save later fails on read).
    """
    from video_director import asset_catalog as ac

    rel = _validate_audio_library_relative(relative, asset_id)
    audio_root = storage / _AUDIO_LIBRARY_DIRNAME
    root_abs = Path(os.path.abspath(str(audio_root)))
    target = Path(os.path.abspath(
        str(audio_root.joinpath(*rel.split("/")))))
    if _path_within(root_abs, target) is None:
        raise HistoryError(f"audio_library 共享素材路径越界：{asset_id}")
    try:
        ac._ensure_library_path_has_no_redirects(storage)
        ac._ensure_library_path_has_no_redirects(audio_root)
        ac._ensure_library_path_has_no_redirects(target)
    except ac.AssetLibraryError as exc:
        raise HistoryError(
            f"audio_library 共享素材路径不安全：{asset_id}：{exc}") from exc
    except OSError as exc:
        raise HistoryError(
            f"audio_library 共享素材路径不可验证：{asset_id}：{exc}") from exc
    try:
        root_info = audio_root.lstat()
    except FileNotFoundError:
        root_info = None
    except OSError as exc:
        raise HistoryError(
            f"audio_library 根目录不可验证：{asset_id}：{exc}") from exc
    if root_info is not None and (
            _is_link_stat(root_info) or not stat.S_ISDIR(root_info.st_mode)):
        raise HistoryError(f"audio_library 根目录不是可信普通目录：{asset_id}")
    cursor = audio_root
    parts = rel.split("/")
    for index, part in enumerate(parts):
        cursor = cursor / part
        try:
            info = cursor.lstat()
        except FileNotFoundError:
            break
        except OSError as exc:
            raise HistoryError(
                f"audio_library 共享素材路径不可验证：{asset_id}：{exc}") from exc
        if _is_link_stat(info):
            raise HistoryError(
                f"audio_library 共享素材路径包含链接或重解析点：{asset_id}")
        if index == len(parts) - 1:
            if not stat.S_ISREG(info.st_mode):
                raise HistoryError(
                    f"audio_library 共享素材不是普通文件：{asset_id}")
        elif not stat.S_ISDIR(info.st_mode):
            raise HistoryError(
                f"audio_library 共享素材父路径不是目录：{asset_id}")
    try:
        resolved_root = audio_root.resolve(strict=False)
        resolved_target = target.resolve(strict=False)
    except OSError as exc:
        raise HistoryError(
            f"audio_library 共享素材路径无法解析：{asset_id}：{exc}") from exc
    if _path_within(resolved_root, resolved_target) is None:
        raise HistoryError(f"audio_library 共享素材路径越界：{asset_id}")
    return target


def _audio_library_relative_for_closure_ref(
    root: Path, storage: Path, ref: str,
) -> str:
    """Derive a safe ``audio_library`` relative path from a closure file ref."""
    if not isinstance(ref, str) or not ref:
        raise HistoryError("audio_library 闭包引用不合法")
    normalized = ref.replace("\\", "/")
    if Path(normalized).is_absolute() or re.match(r"^[A-Za-z]:", normalized):
        raise HistoryError(
            f"audio_library 闭包引用不是合法相对路径：{ref}")
    root_abs = Path(os.path.abspath(str(root)))
    candidate = Path(os.path.abspath(
        str(root_abs.joinpath(*normalized.split("/")))))
    audio_root_abs = Path(os.path.abspath(
        str(storage / _AUDIO_LIBRARY_DIRNAME)))
    relative = _path_within(audio_root_abs, candidate)
    if relative is None:
        raise HistoryError(
            f"audio_library 闭包引用不在 audio_library 内：{ref}")
    return _validate_audio_library_relative(relative, ref)


def _audio_library_closure_scopes(closure: dict) -> tuple[set[str], set[str]]:
    """Return (audio-scoped file refs, asset-id -> linked file refs)."""
    graph = closure.get("asset_graph") or {}
    if not isinstance(graph, dict):
        return set(), {}
    nodes = graph.get("nodes") if isinstance(graph.get("nodes"), list) else []
    edges = graph.get("edges") if isinstance(graph.get("edges"), list) else []
    audio_refs: set[str] = set()
    for node in nodes:
        if not isinstance(node, dict) or node.get("node_type") != "file":
            continue
        ref = node.get("ref")
        if not isinstance(ref, str):
            continue
        if (node.get("storage_scope") == _AUDIO_LIBRARY_SCOPE
                or _looks_like_audio_library_ref(ref)):
            audio_refs.add(ref)
    by_asset: dict[str, set[str]] = {}
    for edge in edges:
        if not isinstance(edge, dict) or edge.get("relation") != "references":
            continue
        source = edge.get("from")
        target = edge.get("to")
        if (not isinstance(source, str) or not isinstance(target, str)
                or not source.startswith("asset:")
                or not target.startswith("file:")):
            continue
        asset_id = source[len("asset:"):]
        ref = target[len("file:"):]
        if ref in audio_refs or _looks_like_audio_library_ref(ref):
            audio_refs.add(ref)
            by_asset.setdefault(asset_id, set()).add(ref)
    for node in closure.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        ref = node.get("ref")
        if isinstance(ref, str) and _looks_like_audio_library_ref(ref):
            audio_refs.add(ref)
    return audio_refs, {asset: refs for asset, refs in by_asset.items()}


def _audio_library_file_refs(
    closure: dict, present_audio_assets: list[dict], audio_refs: set[str],
    by_asset: dict[str, set[str]],
) -> dict[str, str]:
    """Map each present audio_library asset to exactly one closure file node."""
    closure_nodes = [
        node for node in (closure.get("nodes") or [])
        if isinstance(node, dict) and node.get("status") == "PRESENT"
        and node.get("ref") in audio_refs
    ]
    result: dict[str, str] = {}
    for asset in present_audio_assets:
        asset_id = asset["asset_id"]
        refs = by_asset.get(asset_id) or set()
        if len(refs) == 1:
            result[asset_id] = next(iter(refs))
            continue
        if len(refs) > 1:
            raise HistoryError(
                f"audio_library 共享资产对应多个闭包文件节点：{asset_id}")
        matches = [
            node for node in closure_nodes
            if node.get("sha256") == asset.get("sha256")
            and node.get("size_bytes") == asset.get("size_bytes")
        ]
        if len(matches) == 1:
            result[asset_id] = matches[0]["ref"]
            continue
        raise HistoryError(
            f"audio_library 共享资产缺少唯一闭包文件节点：{asset_id}")
    return result


def _shared_asset_nodes(closure: dict) -> tuple[list[dict], list[dict]]:
    """Split B1 ``asset_graph`` shared-library nodes into stored/degraded."""
    graph = closure.get("asset_graph")
    if graph is None:
        return [], []
    if not isinstance(graph, dict) or not isinstance(graph.get("nodes"), list):
        raise HistoryError("Asset Graph 结构不合法，拒绝保存工程版本")
    present: list[dict] = []
    degraded: list[dict] = []
    seen: set[str] = set()
    for node in graph["nodes"]:
        if not isinstance(node, dict):
            raise HistoryError("Asset Graph 节点结构不合法，拒绝保存工程版本")
        if node.get("node_type") != "asset":
            continue
        scope = node.get("storage_scope")
        # Real B1 graph nodes resolve an unresolved Asset ID reference (for
        # example a clip data-asset-id with no catalog entry) as scope
        # ``unknown``.  Those are shared Asset references too; degrade them
        # instead of silently omitting the dependency.
        if scope not in (
                _ASSET_SCOPE_LIBRARY, _AUDIO_LIBRARY_SCOPE, "unknown"):
            continue
        asset_id = node.get("asset_id")
        if not isinstance(asset_id, str) or not ASSET_ID_RE.fullmatch(asset_id):
            raise HistoryError("Asset Graph 共享资产节点缺少合法 asset_id")
        if asset_id in seen:
            raise HistoryError(f"Asset Graph 重复的共享资产节点：{asset_id}")
        seen.add(asset_id)
        if scope in (_ASSET_SCOPE_LIBRARY, _AUDIO_LIBRARY_SCOPE) and node.get("status") == "PRESENT":
            present.append(node)
        else:
            degraded.append(node)
    return present, degraded


def _asset_degradation_bucket(status: Any) -> tuple[str, str]:
    if status in _ASSET_MISSING_STATUSES:
        return "missing", "MISSING_ASSETS"
    if status in _ASSET_INVALID_STATUSES:
        return "invalid", "INVALID_ASSETS"
    return "unknown", "UNKNOWN_ASSETS"


def _degrade_closure_status(base: str, extra: str) -> str:
    base_rank = _CLOSURE_STATUS_RANK.get(base)
    extra_rank = _CLOSURE_STATUS_RANK.get(extra)
    if base_rank is None or extra_rank is None:
        return extra if base_rank is None else base
    return base if base_rank <= extra_rank else extra


def _sanitize_asset_catalog_metadata(entry: Any) -> dict:
    """Keep only path-free, bounded, JSON-finite Asset Catalog metadata."""
    if not isinstance(entry, dict):
        return {}
    result: dict[str, Any] = {}
    for key in _ASSET_CATALOG_METADATA_KEYS:
        if key not in entry:
            continue
        value = entry[key]
        if value is None or isinstance(value, (str, int, float, bool)):
            try:
                json.dumps(value, allow_nan=False)
            except (TypeError, ValueError):
                continue
            result[key] = value
        elif isinstance(value, list) and all(
            isinstance(item, (str, int, float, bool)) for item in value
        ):
            try:
                json.dumps(value, allow_nan=False)
            except (TypeError, ValueError):
                continue
            result[key] = list(value)
    return result


def _normalize_asset_metadata(
    metadata: Any, version_id: str, ref: str,
    storage_scope: str = _ASSET_SCOPE_LIBRARY,
) -> dict:
    if not isinstance(metadata, dict):
        raise HistoryError(
            f"version asset entry has invalid metadata: {version_id}: {ref}")
    if storage_scope == _AUDIO_LIBRARY_SCOPE:
        if set(metadata) - {"relative", "suffix", "catalog"}:
            raise HistoryError(
                f"version asset entry has unknown metadata fields: {version_id}: {ref}")
        relative = _validate_audio_library_relative(
            metadata.get("relative"), ref)
        suffix = metadata.get("suffix")
        if (not isinstance(suffix, str)
                or suffix != Path(relative).suffix
                or not _ASSET_SUFFIX_RE.fullmatch(suffix)):
            raise HistoryError(
                f"version asset entry has an invalid audio_library suffix: {version_id}: {ref}")
    else:
        if set(metadata) - {"zone", "suffix", "catalog"}:
            raise HistoryError(
                f"version asset entry has unknown metadata fields: {version_id}: {ref}")
        zone = metadata.get("zone")
        if not isinstance(zone, str) or zone not in _LIBRARY_ZONES:
            raise HistoryError(
                f"version asset entry has an invalid Library zone: {version_id}: {ref}")
        suffix = metadata.get("suffix")
        if not isinstance(suffix, str) or not _ASSET_SUFFIX_RE.fullmatch(suffix):
            raise HistoryError(
                f"version asset entry has an invalid file suffix: {version_id}: {ref}")
        relative = None
    catalog = metadata.get("catalog", {})
    if not isinstance(catalog, dict):
        raise HistoryError(
            f"version asset entry has invalid catalog metadata: {version_id}: {ref}")
    clean: dict[str, Any] = {}
    for key, value in catalog.items():
        if key not in _ASSET_CATALOG_METADATA_KEYS:
            raise HistoryError(
                f"version asset entry has unknown catalog metadata: {version_id}: {ref}")
        if (value is not None
                and not isinstance(value, (str, int, float, bool))
                and not (isinstance(value, list) and all(
                    isinstance(item, (str, int, float, bool)) for item in value
                ))):
            raise HistoryError(
                f"version asset entry has invalid catalog metadata: {version_id}: {ref}")
        try:
            json.dumps(value, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise HistoryError(
                f"version asset entry has invalid catalog metadata: {version_id}: {ref}") from exc
        clean[key] = list(value) if isinstance(value, list) else value
    if storage_scope == _AUDIO_LIBRARY_SCOPE:
        return {"relative": relative, "suffix": suffix, "catalog": clean}
    return {"zone": zone, "suffix": suffix, "catalog": clean}


def _recorded_content_hash_conflicts(recorded: Any, sha256: str) -> bool:
    if recorded is None:
        return False
    if not isinstance(recorded, str):
        return True
    text = recorded.strip().lower()
    if not text:
        return False
    if _HEX64_RE.fullmatch(text):
        return text != sha256
    if re.fullmatch(r"[0-9a-f]{24}", text):
        return not sha256.startswith(text)
    return True


def _normalize_entry(entry: Any, version_id: str) -> dict:
    """Validate and normalize one manifest entry (legacy or asset entry)."""
    if not isinstance(entry, dict):
        raise HistoryError(f"version manifest entry is not an object: {version_id}")
    ref = entry.get("ref")
    if not isinstance(ref, str) or not ref:
        raise HistoryError(f"version manifest entry has no ref: {version_id}")
    entry_type = entry.get("entry_type", manifest_codec.ENTRY_TYPE_PROJECT_FILE)
    if entry_type not in (
        manifest_codec.ENTRY_TYPE_PROJECT_FILE,
        manifest_codec.ENTRY_TYPE_ASSET_ID,
    ):
        raise HistoryError(f"version manifest entry has an unknown type: {version_id}: {ref}")
    kind = entry.get("kind")
    if kind not in _POINTER_KINDS:
        raise HistoryError(f"version manifest entry has an invalid kind: {version_id}: {ref}")
    sha = entry.get("sha256", entry.get("cas"))
    cas = entry.get("cas", sha)
    if (not isinstance(sha, str) or not _HEX64_RE.fullmatch(sha)
            or not isinstance(cas, str) or not _HEX64_RE.fullmatch(cas)
            or cas != sha):
        raise HistoryError(f"version manifest entry has an invalid digest: {version_id}: {ref}")
    size = entry.get("size_bytes")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise HistoryError(f"version manifest entry has an invalid size: {version_id}: {ref}")
    source = entry.get("source", "closure")
    if not isinstance(source, str):
        source = "closure"
    normalized: dict[str, Any] = {
        "ref": ref,
        "entry_type": entry_type,
        "kind": kind,
        "sha256": sha,
        "size_bytes": size,
        "cas": cas,
        "source": source,
    }
    if entry_type == manifest_codec.ENTRY_TYPE_ASSET_ID:
        asset_id = entry.get("asset_id")
        if not isinstance(asset_id, str) or not ASSET_ID_RE.fullmatch(asset_id):
            raise HistoryError(
                f"version asset entry has an invalid asset_id: {version_id}: {ref}")
        if ref != _asset_entry_ref(asset_id):
            raise HistoryError(
                f"version asset entry ref does not match asset_id: {version_id}: {ref}")
        asset_type = entry.get("asset_type")
        if not isinstance(asset_type, str) or not _ASSET_TYPE_RE.fullmatch(asset_type):
            raise HistoryError(
                f"version asset entry has an invalid asset_type: {version_id}: {ref}")
        storage_scope = entry.get("storage_scope")
        if not isinstance(storage_scope, str) or not _SCOPE_RE.fullmatch(storage_scope):
            raise HistoryError(
                f"version asset entry has an invalid storage_scope: {version_id}: {ref}")
        normalized.update({
            "asset_id": asset_id,
            "asset_type": asset_type,
            "storage_scope": storage_scope,
        })
        if "asset_metadata" in entry:
            normalized["asset_metadata"] = _normalize_asset_metadata(
                entry.get("asset_metadata"), version_id, ref, storage_scope)
    elif "asset_id" in entry and entry.get("asset_id") not in (None, ""):
        raise HistoryError(
            f"version project entry must not carry asset_id: {version_id}: {ref}")
    return normalized


def _manifest_entry_record(ref: str, item: dict) -> dict:
    entry_type = item.get("entry_type", manifest_codec.ENTRY_TYPE_PROJECT_FILE)
    record = {
        "ref": ref,
        "entry_type": entry_type,
        "kind": item["kind"],
        "sha256": item["sha256"],
        "size_bytes": item["size_bytes"],
        "cas": item["cas"],
    }
    if entry_type == manifest_codec.ENTRY_TYPE_ASSET_ID:
        record["asset_id"] = item["asset_id"]
        record["asset_type"] = item["asset_type"]
        record["storage_scope"] = item["storage_scope"]
        if item.get("asset_metadata") is not None:
            record["asset_metadata"] = item["asset_metadata"]
    return record


def _plugin_state_seed_sources(project_id: str) -> list[str]:
    """Return the plugin-state closure seed only when that file really exists.

    Missing plugin state is not a dependency and never creates directories.  A
    linked, reparse-point or non-regular state path fails closed through the
    plugin host's own path validation before any closure is computed.
    """
    from video_director.plugin_host import state as plugin_host_state

    try:
        state_path = plugin_host_state.plugin_state_path(
            project_id, create=False)
    except plugin_host_state.PluginStateError as exc:
        raise HistoryError(f"插件状态路径不安全，拒绝保存工程版本：{exc}") from exc
    if state_path is None:
        return []
    try:
        metadata = state_path.lstat()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise HistoryError(f"插件状态不可验证，拒绝保存工程版本：{exc}") from exc
    if _is_linked_entry(metadata) or not stat.S_ISREG(metadata.st_mode):
        raise HistoryError("插件状态不是可信的普通文件，拒绝保存工程版本")
    return [plugin_host_state.PLUGIN_STATE_REF]


_GIT_OBJECT_ID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_STREAM_CHUNK_BYTES = 1 << 20


def _read_pointer_blobs(
    git_dir: Path, work_tree: Path, object_ids: list[str],
) -> list[bytes]:
    """Read many Git blob objects with one ``git cat-file --batch`` process.

    Version pointer blobs are tiny, so one ``git cat-file blob`` subprocess per
    tree entry spent a Windows process launch (plus the private-layout scan in
    ``history_git_store.run_git``) for every pointer.  The batch request still
    goes through ``git_store.run_git``, keeping the same isolated environment,
    working directory and layout validation before the single subprocess.
    Every response is parsed strictly: the echoed object id, ``blob`` type,
    announced byte length and trailing newline must all agree.  A missing or
    malformed object fails closed with ``GitStoreError``, the same error type
    the per-blob ``read_blob`` call raised.
    """
    if not object_ids:
        return []
    for object_id in object_ids:
        if not isinstance(object_id, str) or not _GIT_OBJECT_ID_RE.fullmatch(object_id):
            raise git_store.GitStoreError(
                f"private history git failed: cat-file blob {object_id}: "
                "invalid object id")
    request = "".join(f"{object_id}\n" for object_id in object_ids).encode("ascii")
    result = git_store.run_git(
        git_dir, work_tree, "cat-file", "--batch", stdin=request)
    output = result.stdout
    offset = 0
    blobs: list[bytes] = []
    for object_id in object_ids:
        newline = output.find(b"\n", offset)
        if newline < 0:
            raise git_store.GitStoreError(
                "private history git failed: cat-file --batch: "
                f"truncated output for {object_id}")
        header = output[offset:newline].decode("ascii", "replace").split()
        if (len(header) != 3 or header[0] != object_id
                or header[1] != "blob" or not header[2].isdigit()):
            raise git_store.GitStoreError(
                f"private history git failed: cat-file blob {object_id}: "
                + " ".join(header))
        size = int(header[2])
        start = newline + 1
        end = start + size
        if end > len(output) or output[end:end + 1] != b"\n":
            raise git_store.GitStoreError(
                "private history git failed: cat-file --batch: "
                f"truncated object for {object_id}")
        blobs.append(output[start:end])
        offset = end + 1
    if offset != len(output):
        raise git_store.GitStoreError(
            "private history git failed: cat-file --batch: "
            "unexpected trailing output")
    return blobs


def _verify_cas_leaf_streaming(path: Path, expected_sha: str) -> None:
    """Re-hash an existing CAS leaf by streaming without loading it fully.

    Same checks and error messages as ``project_history._read_cas_object``:
    the leaf must be a regular, non-linked file whose SHA-256 matches.
    """
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise HistoryError(
            f"CAS object missing or unreadable: {path.name}: {exc}") from exc
    if _is_linked_entry(metadata) or not stat.S_ISREG(metadata.st_mode):
        raise HistoryError(
            f"CAS object is a link or not a regular file: {path.name}")
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(_STREAM_CHUNK_BYTES), b""):
                digest.update(chunk)
    except OSError as exc:
        raise HistoryError(
            f"CAS object unreadable: {path.name}: {exc}") from exc
    if digest.hexdigest() != expected_sha:
        raise HistoryError(f"content-addressed object corrupted: {path.name}")


def _stream_stable_cas_object(
    project_id: str,
    path: Path,
    ref: str,
    *,
    temp_dir: Path,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
    mismatch_message: str | None = None,
) -> tuple[str, str, int]:
    """Stream one source file into the CAS with ``_read_stable`` + ``_store_object``
    contracts, without holding the whole file in memory.

    The file is read once in 1 MiB chunks into a private temp file while being
    hashed.  Descriptor identity is checked before and after the read and again
    against the current path, exactly like ``project_history._read_stable``, so
    a file that changes during the save still raises ``HistoryError`` with the
    same message.  The expected digest (and size, when given) is verified before
    anything is published.  An already-present CAS object is re-hashed by
    streaming; a new object is flushed, fsynced and atomically replaced, as in
    ``project_history._store_object``.  The temp file is always removed.
    """
    from video_director import project_history as history

    digest = hashlib.sha256()
    size = 0
    descriptor, temp_name = tempfile.mkstemp(prefix=".stream-", dir=str(temp_dir))
    temporary = Path(temp_name)
    try:
        try:
            staged = os.fdopen(descriptor, "wb")
        except OSError:
            os.close(descriptor)
            raise
        try:
            with path.open("rb") as source:
                before = history._identity(os.fstat(source.fileno()))
                for chunk in iter(lambda: source.read(_STREAM_CHUNK_BYTES), b""):
                    digest.update(chunk)
                    staged.write(chunk)
                    size += len(chunk)
                after = history._identity(os.fstat(source.fileno()))
            current = history._identity(path.stat())
            if (before != after or after != current
                    or size != int(path.stat().st_size)):
                raise HistoryError(f"素材在保存期间发生变化：{ref}")
            sha256 = digest.hexdigest()
            if expected_sha256 is not None and (
                    sha256 != expected_sha256
                    or (expected_size is not None and size != expected_size)):
                raise HistoryError(
                    mismatch_message
                    or f"素材在闭包计算与保存之间发生变化：{ref}")
            use_media = size >= MEDIA_THRESHOLD_BYTES
            root = (history._media_root(project_id) if use_media
                    else history._objects_root(project_id))
            target = root / sha256
            kind = "media" if use_media else "object"
            if target.is_file() and not history._is_symlink(target):
                staged.close()
                _verify_cas_leaf_streaming(target, sha256)
                return kind, sha256, size
            staged.flush()
            os.fsync(staged.fileno())
            staged.close()
            os.replace(temporary, target)
            return kind, sha256, size
        finally:
            if not staged.closed:
                staged.close()
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


class ProjectVersionStore:
    """Immutable project versions backed by a private Git DAG."""

    def __init__(self, project_id: str):
        self.project_id = fd.validate_project_id(project_id)

    @property
    def git_dir(self) -> Path:
        return _git_dir(self.project_id)

    @property
    def work_tree(self) -> Path:
        return _project_root(self.project_id)

    def _ensure_git(self) -> None:
        git_dir = self.git_dir
        if not (git_dir / "HEAD").is_file():
            git_store.init_repository(git_dir, self.work_tree)

    def existing_git_dir(self) -> Path:
        """Return the private Git database only when it already exists.

        Read-only callers must never use :meth:`_ensure_git`/``git_dir``: those
        create the directory and may ``git init`` an empty repository.  This
        method only walks existing components (``create=False``) and validates
        that ``HEAD`` is a real regular file, so a GET-like read cannot change
        project state.  A symlink/reparse ``HEAD`` fails closed.
        """
        git_dir = _safe_directory(
            self.project_id, *HISTORY_DIRNAME.split("/"), GIT_DIRNAME,
            create=False)
        if git_dir is None:
            raise HistoryError("history is not initialized")
        try:
            metadata = (git_dir / "HEAD").lstat()
        except FileNotFoundError:
            raise HistoryError("history is not initialized") from None
        except OSError as exc:
            raise HistoryError(
                f"history git database is unreadable: {exc}") from exc
        if _is_linked_entry(metadata) or not stat.S_ISREG(metadata.st_mode):
            raise HistoryError("history git HEAD is a link or not a regular file")
        return git_dir

    # ----------------------------------------------------------------- format

    def ensure_format(self) -> dict:
        return manifest_codec.migrate_format(self.project_id)

    # -------------------------------------------------------------------- head

    def head(self) -> str | None:
        """Return the current version commit id; None only for a truly new store."""
        self._ensure_git()
        head_ref = manifest_codec._head_ref_path(self.project_id)
        if head_ref.is_symlink():
            raise HistoryError("history head ref is a symlink; refusing to read it")
        commit_id, health = manifest_codec.read_head_ref(self.project_id)
        if health == "missing":
            return None
        if health == "corrupt":
            raise HistoryError(
                "history head ref is unreadable or dangling; refusing to invent empty history"
            )
        return commit_id

    def _write_head(self, commit_id: str) -> None:
        git_store.update_ref(self.git_dir, self.work_tree, HEAD_REF, commit_id)

    # ------------------------------------------------------------------ graph

    def versions(self) -> list[dict]:
        """All versions reachable from every ref, newest first (DAG view)."""
        self._ensure_git()
        refs = git_store.list_refs(self.git_dir, self.work_tree)
        rows: dict[str, dict] = {}
        for commit_id in refs.values():
            result = git_store.run_git(
                self.git_dir, self.work_tree, "log", "--format=%H", commit_id, check=False
            )
            if result.returncode != 0:
                continue
            for line in result.stdout.decode("utf-8", "replace").split():
                if line not in rows:
                    rows[line] = {
                        "version_id": line,
                        "parents": git_store.commit_parents(self.git_dir, self.work_tree, line),
                    }
        ordered = sorted(rows.values(), key=lambda row: row["version_id"], reverse=True)
        for row in ordered:
            row["refs"] = [ref for ref, cid in refs.items() if cid == row["version_id"]]
            try:
                manifest = self.load(row["version_id"])
            except HistoryError:
                row["label"] = None
                row["film_revision"] = None
                row["entry_count"] = 0
                row["total_bytes"] = None
                row["closure_status"] = None
                continue
            row["label"] = manifest.get("label")
            row["film_revision"] = manifest.get("film_revision")
            row["entry_count"] = len(manifest.get("entries") or [])
            row["total_bytes"] = manifest.get("total_bytes")
            row["closure_status"] = manifest.get("closure_status")
        return ordered

    def parents(self, version_id: str) -> list[str]:
        self._ensure_git()
        if not _commit_id(version_id):
            raise HistoryError(f"invalid version id: {version_id}")
        return git_store.commit_parents(self.git_dir, self.work_tree, version_id)

    def history(self) -> list[dict]:
        return self.versions()

    # -------------------------------------------------------------------- load

    def load(self, version_id: str) -> dict:
        self._ensure_git()
        return self._load_version(version_id, self.git_dir)

    def load_existing(self, version_id: str) -> dict:
        """Read one version manifest without initializing the Git database.

        Unlike :meth:`load`, this never creates ``.video-director/history`` and
        never runs ``git init``; it requires an existing store and is therefore
        safe for read-only history queries.
        """
        return self._load_version(version_id, self.existing_git_dir())

    def _load_version(self, version_id: str, git_dir: Path) -> dict:
        if not _commit_id(version_id):
            raise HistoryError(f"invalid version id: {version_id}")
        # Read-only: never create the storage root or project directories even
        # when this is reached through ``load_existing``.
        work_tree = _project_root(self.project_id, create=False)
        message = git_store.commit_message(git_dir, work_tree, version_id)
        manifest = manifest_codec._manifest_from_message(message)
        if manifest is None:
            raise HistoryError(f"version manifest is unreadable: {version_id}")
        raw_entries = manifest.get("entries", [])
        # A forged/corrupt commit message must fail as a typed HistoryError
        # before entry indexing; otherwise ``entries: null`` escapes the read
        # service as an untyped TypeError.
        if not isinstance(raw_entries, list) or any(
                not isinstance(entry, dict)
                or not isinstance(entry.get("ref"), str)
                for entry in raw_entries):
            raise HistoryError(f"version manifest is unreadable: {version_id}")
        tree_id = manifest_codec._require_tree(git_dir, work_tree, version_id)
        tree_files = git_store.list_tree_files(git_dir, work_tree, tree_id)
        # The manifest itself is the version's authoritative entry list; the
        # git tree is the content pointer.  Cross-check them so neither drifts:
        # every ref must exist in both, and every tree blob must be a CAS
        # pointer naming exactly the manifest entry's kind, digest and size.
        manifest_entries = manifest.get("entries", [])
        if not isinstance(manifest_entries, list):
            raise HistoryError(f"version manifest has no entry list: {version_id}")
        recorded: dict[str, dict] = {}
        for raw_entry in manifest_entries:
            entry = _normalize_entry(raw_entry, version_id)
            if entry["ref"] in recorded:
                raise HistoryError(
                    f"version manifest repeats a reference: {version_id}: {entry['ref']}"
                )
            recorded[entry["ref"]] = entry

        if set(recorded) != set(tree_files):
            raise HistoryError(
                f"version manifest and git tree disagree: {version_id}"
            )
        entries = []
        ordered_refs = sorted(tree_files)
        pointer_blobs = _read_pointer_blobs(
            git_dir, work_tree, [tree_files[ref] for ref in ordered_refs])
        for ref, blob in zip(ordered_refs, pointer_blobs):
            entry = recorded[ref]
            pointer = _parse_pointer(blob)
            if (pointer["kind"] != entry["kind"]
                    or pointer["sha256"] != entry["sha256"]
                    or pointer["size_bytes"] != entry["size_bytes"]):
                raise HistoryError(
                    f"version manifest and CAS pointer disagree: {version_id}: {ref}"
                )
            entries.append(entry)

        manifest = dict(manifest)
        manifest.update({
            "version_id": version_id,
            "parents": git_store.commit_parents(git_dir, work_tree, version_id),
            "entries": entries,
        })
        return manifest

    def _read_cas_entry_bytes(self, entry: dict) -> bytes:
        """Read one entry's CAS object after path, identity, size and SHA checks."""
        kind = entry.get("kind")
        cas = entry.get("cas")
        if kind not in _POINTER_KINDS or not isinstance(cas, str) or not _HEX64_RE.fullmatch(cas):
            raise HistoryError(f"工程版本 CAS 引用不合法：{entry.get('ref')}")
        object_path = _object_path(self.project_id, kind, cas)
        try:
            info = object_path.lstat()
        except FileNotFoundError as exc:
            raise HistoryError(f"工程版本对象缺失：{entry.get('ref')}") from exc
        except OSError as exc:
            raise HistoryError(f"工程版本对象不可读：{entry.get('ref')}") from exc
        if _is_link_stat(info) or not stat.S_ISREG(info.st_mode):
            raise HistoryError(f"工程版本对象不是普通文件：{entry.get('ref')}")
        try:
            data = _read_stable(object_path, str(entry.get("ref") or ""))
        except OSError as exc:
            raise HistoryError(f"工程版本对象不可读：{entry.get('ref')}") from exc
        digest = _sha256_bytes(data)
        if (digest != entry.get("sha256") or digest != cas
                or len(data) != entry.get("size_bytes")):
            raise HistoryError(f"工程版本对象校验失败：{entry.get('ref')}")
        return data

    def read_asset_bytes(self, version_id: str, asset_id: str) -> bytes:
        """Return the exact historical CAS bytes for one shared Library asset.

        Read-only: the global Asset Catalog is never consulted or modified.
        """
        self._ensure_git()
        if not _commit_id(version_id):
            raise HistoryError(f"invalid version id: {version_id}")
        if not isinstance(asset_id, str) or not ASSET_ID_RE.fullmatch(asset_id):
            raise HistoryError("invalid asset id")
        manifest = self.load(version_id)
        entry = next((
            item for item in manifest["entries"]
            if item.get("entry_type") == manifest_codec.ENTRY_TYPE_ASSET_ID
            and item.get("asset_id") == asset_id
        ), None)
        if entry is None:
            raise HistoryError(
                f"version has no shared asset entry: {version_id}: {asset_id}")
        return self._read_cas_entry_bytes(entry)

    # -------------------------------------------------------------------- save

    def save(self, *, label: str | None = None,
             _catalog_lock_held: bool = False) -> dict:
        """Store the current film version as a new commit on the DAG.

        The catalog lock is acquired before any catalog/source read so a
        concurrent delete cannot remove a Library asset between closure
        calculation and snapshot. Public callers acquire catalog -> project;
        direct callers still receive the catalog lock here.
        """
        _readonly_storage_root()
        if not _catalog_lock_held:
            from video_director.asset_catalog import _catalog_lock
            with _catalog_lock():
                return self.save(
                    label=label, _catalog_lock_held=True)
        self.ensure_format()
        # A save must never run over a half-applied restore.
        self.recover_interrupted()
        film_state = fd.read_project_film(self.project_id)
        if not film_state["exists"]:
            raise HistoryError("当前项目没有 film.html，不能保存工程版本")
        film_text = film_state["text"]
        film_revision = film_state["rev"]
        film_digest = _sha256_bytes(film_text.encode("utf-8"))

        seed_sources = _plugin_state_seed_sources(self.project_id)
        if seed_sources:
            closure = compute_dependency_closure(
                self.project_id, seed_sources=seed_sources)
        else:
            closure = compute_dependency_closure(self.project_id)
        film_record = closure.get("film") or {}
        closure_film_sha = film_record.get("sha256")
        if film_record.get("status") != "PRESENT":
            raise HistoryError("film.html 闭包状态不是 PRESENT，拒绝保存工程版本")
        if (not isinstance(closure_film_sha, str)
                or not re.fullmatch(r"[0-9a-f]{64}", closure_film_sha)):
            raise HistoryError("film.html 闭包 SHA-256 缺失或不合法，拒绝保存工程版本")
        if closure_film_sha != film_digest:
            raise HistoryError("film.html 在闭包计算与保存之间发生变化，请重试")
        closure_status = _closure_status(closure)
        present_assets, degraded_assets = _shared_asset_nodes(closure)
        present_library_assets = [
            node for node in present_assets
            if node.get("storage_scope") == _ASSET_SCOPE_LIBRARY
        ]
        present_audio_assets = [
            node for node in present_assets
            if node.get("storage_scope") == _AUDIO_LIBRARY_SCOPE
        ]
        audio_scoped_refs, audio_refs_by_asset = (
            _audio_library_closure_scopes(closure))
        audio_file_refs: dict[str, str] = {}
        if present_audio_assets:
            audio_file_refs = _audio_library_file_refs(
                closure, present_audio_assets,
                audio_scoped_refs, audio_refs_by_asset)
        audio_skip_refs = set(audio_file_refs.values())
        asset_missing: list[str] = []
        asset_invalid: list[dict] = []
        asset_unknown: list[dict] = []
        for node in degraded_assets:
            asset_id = node["asset_id"]
            node_ref = f"asset:{asset_id}"
            reason = node.get("reason")
            bucket, degraded_status = _asset_degradation_bucket(node.get("status"))
            closure_status = _degrade_closure_status(closure_status, degraded_status)
            if bucket == "missing":
                asset_missing.append(node_ref)
            elif bucket == "invalid":
                asset_invalid.append({"ref": node_ref, "reason": reason})
            else:
                asset_unknown.append({"ref": node_ref, "reason": reason})

        tree_entries: dict[str, str] = {}
        cas_index: dict[str, dict] = {}
        total = 0
        stream_temp_dir = _history_root(self.project_id)
        for node in closure["nodes"]:
            if node["status"] != "PRESENT":
                continue
            ref = node["ref"]
            if isinstance(ref, str) and ref in audio_skip_refs:
                # This audio_library file is stored once as asset-id/<id> from
                # its registered shared asset node; never as a "../" tree path.
                continue
            if (isinstance(ref, str)
                    and (ref in audio_scoped_refs
                         or _looks_like_audio_library_ref(ref))):
                raise HistoryError(
                    "audio_library 共享文件缺少登记的资产身份，拒绝保存工程版本："
                    f"{ref}")
            try:
                journal.validate_ref(ref)
            except journal.TransactionError as exc:
                raise HistoryError(
                    f"工程版本引用不是合法的项目相对路径，拒绝保存：{ref}") from exc
            if ref == fd.FILM_NAME:
                data = film_text.encode("utf-8")
                digest = _sha256_bytes(data)
                expected_digest = node.get("sha256")
                if expected_digest and digest != expected_digest:
                    raise HistoryError(f"素材在闭包计算与保存之间发生变化：{ref}")
                kind, cas_digest = _store_object(self.project_id, data)
                size = len(data)
            else:
                path = fd.media_path_for_src(self.project_id, ref)
                kind, digest, size = _stream_stable_cas_object(
                    self.project_id, path, ref,
                    temp_dir=stream_temp_dir,
                    expected_sha256=node.get("sha256") or None,
                )
                cas_digest = digest
            # The Git tree holds a pointer, never the bytes: media stays in the
            # CAS once, so a multi-MB asset cannot be duplicated into Git.
            blob_id = git_store.write_blob(
                self.git_dir, self.work_tree,
                _pointer_bytes(kind, cas_digest, size),
            )
            tree_entries[ref] = blob_id
            cas_index[ref] = {
                "kind": kind, "sha256": digest,
                "size_bytes": size, "cas": cas_digest,
            }
            total += size

        if fd.FILM_NAME not in tree_entries:
            data = film_text.encode("utf-8")
            kind, cas_digest = _store_object(self.project_id, data)
            blob_id = git_store.write_blob(
                self.git_dir, self.work_tree,
                _pointer_bytes(kind, cas_digest, len(data)),
            )
            tree_entries[fd.FILM_NAME] = blob_id
            cas_index[fd.FILM_NAME] = {
                "kind": kind, "sha256": film_digest,
                "size_bytes": len(data), "cas": cas_digest,
            }
            total += len(data)

        if present_assets:
            storage = _readonly_storage_root().resolve()
            catalog = (
                _load_catalog_readonly(storage) if present_library_assets else {}
            )
            for node in present_library_assets:
                asset_id = node["asset_id"]
                asset_sha = node.get("sha256")
                asset_size = node.get("size_bytes")
                if not isinstance(asset_sha, str) or not _HEX64_RE.fullmatch(asset_sha):
                    raise HistoryError(
                        f"共享资产 {asset_id} 的图谱 SHA-256 不合法，拒绝保存工程版本")
                if (not isinstance(asset_size, int) or isinstance(asset_size, bool)
                        or asset_size < 0):
                    raise HistoryError(
                        f"共享资产 {asset_id} 的图谱大小不合法，拒绝保存工程版本")
                asset_type = node.get("asset_type")
                if isinstance(asset_type, str):
                    asset_type = asset_type.strip().lower()
                if not isinstance(asset_type, str) or not _ASSET_TYPE_RE.fullmatch(asset_type):
                    asset_type = "other"
                payload_path = _resolve_library_payload(asset_id, catalog, storage)
                zone = payload_path.parent.name
                suffix = payload_path.suffix
                if zone not in _LIBRARY_ZONES or not _ASSET_SUFFIX_RE.fullmatch(suffix):
                    raise HistoryError(
                        f"共享素材 {asset_id} 的 Library 分区或扩展名不合法，拒绝保存工程版本")
                asset_metadata = {
                    "zone": zone,
                    "suffix": suffix,
                    "catalog": _sanitize_asset_catalog_metadata(
                        catalog.get(asset_id) or {}),
                }
                ref = _asset_entry_ref(asset_id)
                if ref in tree_entries or ref in cas_index:
                    raise HistoryError(f"共享素材引用与项目文件冲突：{asset_id}")
                kind, digest, size = _stream_stable_cas_object(
                    self.project_id, payload_path, ref,
                    temp_dir=stream_temp_dir,
                    expected_sha256=asset_sha, expected_size=asset_size,
                    mismatch_message=f"共享素材在闭包计算与保存之间发生变化：{asset_id}",
                )
                cas_digest = digest
                blob_id = git_store.write_blob(
                    self.git_dir, self.work_tree,
                    _pointer_bytes(kind, cas_digest, size),
                )
                tree_entries[ref] = blob_id
                cas_index[ref] = {
                    "kind": kind,
                    "sha256": digest,
                    "size_bytes": size,
                    "cas": cas_digest,
                    "entry_type": manifest_codec.ENTRY_TYPE_ASSET_ID,
                    "asset_id": asset_id,
                    "asset_type": asset_type,
                    "storage_scope": _ASSET_SCOPE_LIBRARY,
                    "asset_metadata": asset_metadata,
                }
                total += size
            if present_audio_assets:
                root = _project_root(self.project_id, create=False)
                for node in present_audio_assets:
                    asset_id = node["asset_id"]
                    asset_sha = node.get("sha256")
                    asset_size = node.get("size_bytes")
                    if (not isinstance(asset_sha, str)
                            or not _HEX64_RE.fullmatch(asset_sha)):
                        raise HistoryError(
                            f"共享资产 {asset_id} 的图谱 SHA-256 不合法，拒绝保存工程版本")
                    if (not isinstance(asset_size, int)
                            or isinstance(asset_size, bool) or asset_size < 0):
                        raise HistoryError(
                            f"共享资产 {asset_id} 的图谱大小不合法，拒绝保存工程版本")
                    asset_type = node.get("asset_type")
                    if isinstance(asset_type, str):
                        asset_type = asset_type.strip().lower()
                    if (not isinstance(asset_type, str)
                            or not _ASSET_TYPE_RE.fullmatch(asset_type)):
                        asset_type = "other"
                    closure_ref = audio_file_refs[asset_id]
                    relative = _audio_library_relative_for_closure_ref(
                        root, storage, closure_ref)
                    payload_path = _resolve_audio_library_target(
                        storage, relative, asset_id)
                    try:
                        info = payload_path.lstat()
                    except FileNotFoundError as exc:
                        raise HistoryError(
                            f"audio_library 共享素材缺失：{asset_id}") from exc
                    except OSError as exc:
                        raise HistoryError(
                            f"audio_library 共享素材不可读：{asset_id}：{exc}") from exc
                    if _is_link_stat(info) or not stat.S_ISREG(info.st_mode):
                        raise HistoryError(
                            f"audio_library 共享素材不是普通文件：{asset_id}")
                    suffix = Path(relative).suffix
                    if not _ASSET_SUFFIX_RE.fullmatch(suffix):
                        raise HistoryError(
                            f"audio_library 共享素材扩展名不合法：{asset_id}")
                    asset_metadata = {
                        "relative": relative,
                        "suffix": suffix,
                        "catalog": {},
                    }
                    ref = _asset_entry_ref(asset_id)
                    if ref in tree_entries or ref in cas_index:
                        raise HistoryError(f"共享素材引用与项目文件冲突：{asset_id}")
                    kind, digest, size = _stream_stable_cas_object(
                        self.project_id, payload_path, ref,
                        temp_dir=stream_temp_dir,
                        expected_sha256=asset_sha, expected_size=asset_size,
                        mismatch_message=f"共享素材在闭包计算与保存之间发生变化：{asset_id}",
                    )
                    cas_digest = digest
                    blob_id = git_store.write_blob(
                        self.git_dir, self.work_tree,
                        _pointer_bytes(kind, cas_digest, size),
                    )
                    tree_entries[ref] = blob_id
                    cas_index[ref] = {
                        "kind": kind,
                        "sha256": digest,
                        "size_bytes": size,
                        "cas": cas_digest,
                        "entry_type": manifest_codec.ENTRY_TYPE_ASSET_ID,
                        "asset_id": asset_id,
                        "asset_type": asset_type,
                        "storage_scope": _AUDIO_LIBRARY_SCOPE,
                        "asset_metadata": asset_metadata,
                    }
                    total += size

        # The new commit's parent is the current head itself, so the DAG grows
        # even when the head is a restored (non-linear) version.
        head = self.head()
        parents = [head] if head else []
        tree_id = git_store.build_tree(self.git_dir, self.work_tree, tree_entries)
        manifest = {
            "parent": (parents[0] if parents else None),
            "parents": parents,
            "film_revision": film_revision,
            "film_sha256": film_digest,
            "label": str(label) if label else None,
            "created_ns": time.time_ns(),
            "entries": [
                _manifest_entry_record(ref, cas_index[ref])
                for ref in sorted(tree_entries)
            ],
            "total_bytes": total,
            "closure_status": closure_status,
            "closure_summary": {
                "node_count": closure["node_count"],
                "missing": [item["ref"] for item in closure["missing"]] + asset_missing,
                "external": [item["ref"] for item in closure["external"]],
                "unresolved": [item["ref"] for item in closure["unresolved"]],
                "invalid": [
                    {"ref": node["ref"], "reason": node.get("reason")}
                    for node in closure["nodes"] if node["status"] == "INVALID"
                ] + asset_invalid,
                "unknown": [
                    {"ref": node["ref"], "reason": node.get("reason")}
                    for node in closure["nodes"] if node["status"] == "UNKNOWN"
                ] + asset_unknown,
                "duplicate_content": closure["duplicate_content"],
            },
        }
        message = manifest_codec._message_from_manifest(manifest)
        commit_id = git_store.commit_tree(
            self.git_dir, self.work_tree, tree_id, message=message, parents=parents
        )
        manifest["version_id"] = commit_id
        # Pin every version under its own ref: restoring an old version and
        # saving again must not make the discarded tip unreachable.
        git_store.update_ref(
            self.git_dir, self.work_tree, f"{VERSION_REF_PREFIX}/{commit_id}", commit_id
        )
        self._write_head(commit_id)
        return manifest

    def parents_of(self, commit_id: str | None) -> list[str]:
        if not commit_id:
            return []
        try:
            return self.parents(commit_id)
        except HistoryError:
            return []

    # -------------------------------------------------------------------- diff

    def diff(self, base_id: str, target_id: str) -> dict:
        base = self.load(base_id)
        target = self.load(target_id)
        base_map = {entry["ref"]: entry for entry in base["entries"]}
        target_map = {entry["ref"]: entry for entry in target["entries"]}

        def summarize(entry_map: dict) -> dict:
            return {ref: {"kind": item["kind"], "sha256": item["sha256"],
                         "size_bytes": item["size_bytes"]}
                    for ref, item in sorted(entry_map.items())}

        added = sorted(set(target_map) - set(base_map))
        removed = sorted(set(base_map) - set(target_map))
        changed = sorted(
            ref for ref in set(base_map) & set(target_map)
            if (base_map[ref]["sha256"], base_map[ref]["kind"]) != (target_map[ref]["sha256"], target_map[ref]["kind"])
        )
        return {
            "base_version": base_id,
            "target_version": target_id,
            "film_revision_changed": base["film_revision"] != target["film_revision"],
            "base_film_revision": base["film_revision"],
            "target_film_revision": target["film_revision"],
            "added": added,
            "removed": removed,
            "changed": changed,
            "base_entries": summarize(base_map),
            "target_entries": summarize(target_map),
        }

    # ------------------------------------------------------------------ verify

    def verify(self) -> dict:
        """Re-hash every stored object and fsck the private Git database."""
        problems: list[dict] = []
        checked = 0
        for version in self.versions():
            try:
                manifest = self.load(version["version_id"])
            except HistoryError as exc:
                problems.append({"version_id": version["version_id"], "ref": None,
                                 "problem": str(exc)})
                continue
            for entry in manifest["entries"]:
                object_path = _object_path(self.project_id, entry["kind"], entry["cas"])
                try:
                    metadata = object_path.lstat()
                except OSError:
                    problems.append({"version_id": version["version_id"], "ref": entry["ref"],
                                     "problem": "OBJECT_MISSING"})
                    continue
                if _is_reparse_point(metadata) or not stat.S_ISREG(metadata.st_mode):
                    problems.append({"version_id": version["version_id"], "ref": entry["ref"],
                                     "problem": "OBJECT_MISSING"})
                    continue
                data = object_path.read_bytes()
                checked += 1
                if (len(data) != entry["size_bytes"]
                        or _sha256_bytes(data) != entry["sha256"]):
                    problems.append({"version_id": version["version_id"], "ref": entry["ref"],
                                     "problem": "DIGEST_MISMATCH"})
                elif len(data) != entry["size_bytes"]:
                    problems.append({"version_id": version["version_id"], "ref": entry["ref"],
                                     "problem": "SIZE_MISMATCH"})
        fsck_problems = [
            line for line in git_store.fsck(self.git_dir, self.work_tree)
            if "dangling" not in line and "notice:" not in line
        ]
        return {
            "checked_objects": checked,
            "problems": problems,
            "git_problems": fsck_problems,
        }

    # ------------------------------------------------------- crash-safe restore

    def pending_transactions(self) -> list[dict]:
        return journal.list_pending(self.project_id)

    def _validate_version_commit(self, version_id: str) -> None:
        """Require a full commit id naming an existing commit object."""
        if not _commit_id(version_id):
            raise HistoryError(f"journal version id is not a full commit id: {version_id}")
        probe = git_store.run_git(
            self.git_dir, self.work_tree, "cat-file", "-t", version_id, check=False)
        if probe.returncode != 0:
            raise HistoryError(f"journal version is missing: {version_id}")
        if probe.stdout.decode("utf-8", "replace").strip() != "commit":
            raise HistoryError(f"journal version is not a commit object: {version_id}")

    def _head_ref(self) -> str | None:
        return git_store.read_ref(self.git_dir, self.work_tree, HEAD_REF)

    def _validate_journal_objects(self, record: dict) -> None:
        """Reject a pre-planted link/tampered journaled CAS object.

        A journal operation records the SHA-256 but no distinct length, so this
        verifies exactly what the journal records: regular-file/no-link leaf
        plus digest.  ``history_manifest._complete_journal`` re-reads the source
        through the same safe leaf reader; validating here first lets recovery
        roll back before any destination is touched.  The check-then-use window
        remains (the journal helper reopens the path), which only a
        handle-relative read there could close.
        """
        for operation in record.get("operations", []):
            _read_cas_object(
                self.project_id, operation["kind"], operation["cas"],
                sha256=operation["after_sha"])

    def _finish_transaction(self, transaction_id: str) -> bool:
        """Mark COMMITTED and clear the journal after HEAD is durable.

        Returns False when the terminal bookkeeping could not be completed.  The
        files and HEAD are already correct at this point, so the caller must not
        roll anything back: the journal stays PENDING/IN_PROGRESS and the next
        recovery re-applies the same idempotent steps.
        """
        try:
            journal.mark_state(self.project_id, transaction_id, "COMMITTED")
            journal.clear(self.project_id, transaction_id)
        except Exception:  # noqa: BLE001 - terminal bookkeeping keeps journal pending
            return False
        try:
            manifest_codec._cleanup_backups(self.project_id, transaction_id)
        except Exception as exc:  # noqa: BLE001 - a stale backup copy is not a correctness failure
            logger.warning(
                f"history backup cleanup failed for {transaction_id}: {exc}")
        return True

    def _rollback_transaction(self, transaction_id: str, record: dict) -> dict:
        outcome = manifest_codec._rollback_journal(
            self.project_id, record, self._restore_destination)
        if outcome["result"] != "ROLLED_BACK":
            # Some destinations could not be restored (blocked link, failed
            # write, unreadable backup).  Keep the journal for a retry and never
            # claim ROLLED_BACK; the caller surfaces the failed relative refs.
            return {
                "transaction_id": transaction_id,
                "result": "ROLLBACK_INCOMPLETE",
                "failed_refs": outcome["failed_refs"],
                "rolled_back_refs": outcome["successes"],
                "errors": outcome["failures"],
            }
        journal.mark_state(self.project_id, transaction_id, "ROLLED_BACK")
        journal.clear(self.project_id, transaction_id)
        try:
            manifest_codec._cleanup_backups(self.project_id, transaction_id)
        except Exception as exc:  # noqa: BLE001 - a stale backup copy is not a correctness failure
            logger.warning(
                f"history backup cleanup failed for {transaction_id}: {exc}")
        return {"transaction_id": transaction_id, "result": "ROLLED_BACK"}

    def _rollback_after_failure(self, transaction_id: str,
                                cause: BaseException) -> None:
        """Roll back a failed restore; raise when the rollback is incomplete."""
        record = journal.read(self.project_id, transaction_id)
        outcome = self._rollback_transaction(transaction_id, record)
        if outcome["result"] != "ROLLED_BACK":
            raise HistoryError(_rollback_incomplete_message([outcome])) from cause

    def recover_interrupted(self) -> dict:
        """Resume or roll back a journaled restore that never finished.

        The transaction has three explicit phases:

        * materialize every file and verify its bytes -- failure rolls back;
        * validate the target commit and move HEAD -- failure still rolls back,
          because HEAD has not moved;
        * mark COMMITTED and clear the journal -- once HEAD is durable a failure
          here must never roll the files back.  The record stays for the next
          start, which re-applies the same idempotent steps.

        A terminal record left over from a crash between "committed" and
        "cleared" is simply removed.  A journal that cannot be interpreted
        raises; it is never skipped.  A rollback that cannot restore every file
        keeps its journal and raises ``ROLLBACK_INCOMPLETE`` after the other
        independent transactions were processed.
        """
        from video_director.asset_catalog import _catalog_lock
        _readonly_storage_root()
        with _catalog_lock():
            return self._recover_interrupted_locked()

    def _recover_interrupted_locked(self) -> dict:
        self._ensure_git()
        outcomes = []
        incomplete: list[dict] = []
        for record in journal.list_records(self.project_id):
            transaction_id = record["transaction_id"]
            if record["state"] in {"COMMITTED", "ROLLED_BACK"}:
                journal.clear(self.project_id, transaction_id)
                try:
                    manifest_codec._cleanup_backups(self.project_id, transaction_id)
                except Exception as exc:  # noqa: BLE001 - stale backup copy only
                    logger.warning(
                        f"history backup cleanup failed for {transaction_id}: {exc}")
                outcomes.append({"transaction_id": transaction_id,
                                 "result": "CLEARED_TERMINAL"})
                continue

            version_id = str(record.get("version_id") or "")
            journal.mark_state(self.project_id, transaction_id, "IN_PROGRESS")

            # Phase 1: every destination must hold exactly the recorded bytes,
            # and any shared Library asset in that version is restored from
            # verified CAS before HEAD can move.
            plans: list[dict] = []
            try:
                self._validate_journal_objects(record)
                manifest_codec._complete_journal(
                    self.project_id, record, self._restore_destination)
                manifest = self.load_existing(version_id)
                asset_entries = [
                    entry for entry in manifest.get("entries") or []
                    if entry.get("entry_type") == manifest_codec.ENTRY_TYPE_ASSET_ID
                ]
                if asset_entries:
                    prepared = [
                        (entry, self._read_cas_entry_bytes(entry))
                        for entry in asset_entries
                    ]
                    plans, catalog_work, storage = (
                        self._prepare_shared_asset_restores(prepared, manifest)
                    )
                    self._apply_shared_asset_restores(
                        plans, catalog_work, storage, transaction_id)
            except Exception:  # noqa: BLE001 - materialization failure rolls back
                audio_errors = self._rollback_applied_audio_plans(plans)
                outcome = self._rollback_transaction(transaction_id, record)
                if audio_errors and outcome["result"] == "ROLLED_BACK":
                    outcome = {
                        "transaction_id": transaction_id,
                        "result": "ROLLBACK_INCOMPLETE",
                        "failed_refs": audio_errors,
                        "rolled_back_refs": [],
                        "errors": audio_errors,
                    }
                outcomes.append(outcome)
                if outcome["result"] == "ROLLBACK_INCOMPLETE":
                    incomplete.append(outcome)
                continue

            # Phase 2: commit point.  Validate first, then move HEAD.
            try:
                self._validate_version_commit(version_id)
                self._write_head(version_id)
            except Exception:  # noqa: BLE001 - commit-point failure rolls back
                # If the ref already points at the version, the restore is
                # committed and a file rollback would contradict HEAD.
                if self._head_ref() != version_id:
                    audio_errors = self._rollback_applied_audio_plans(plans)
                    outcome = self._rollback_transaction(transaction_id, record)
                    if audio_errors and outcome["result"] == "ROLLED_BACK":
                        outcome = {
                            "transaction_id": transaction_id,
                            "result": "ROLLBACK_INCOMPLETE",
                            "failed_refs": audio_errors,
                            "rolled_back_refs": [],
                            "errors": audio_errors,
                        }
                    outcomes.append(outcome)
                    if outcome["result"] == "ROLLBACK_INCOMPLETE":
                        incomplete.append(outcome)
                else:
                    outcomes.append({"transaction_id": transaction_id,
                                     "result": "HEAD_COMMITTED_JOURNAL_PENDING"})
                continue

            # Phase 3: HEAD is durable; never roll files back from here.
            if self._finish_transaction(transaction_id):
                outcomes.append({"transaction_id": transaction_id, "result": "RESUMED"})
            else:
                outcomes.append({"transaction_id": transaction_id,
                                 "result": "HEAD_COMMITTED_JOURNAL_INCOMPLETE"})
        if incomplete:
            error = HistoryError(_rollback_incomplete_message(incomplete))
            error.outcome = {"recovered": outcomes}
            raise error
        return {"recovered": outcomes}

    def _restore_destination(self, ref: str) -> Path:
        """Derive a safe in-project restore destination from a relative ref.

        Validation is syntactic first (no backslash, no drive/UNC/URI, no
        traversal segment), then every path component below *this* project root
        is inspected with ``lstat``.  The lexical path is returned -- never a
        resolved one -- because ``.resolve()`` follows symlinks/junctions: a
        link inside the project that points at another project file would then
        pass a resolved boundary check and the write would land on the target.

        A component that is a symlink or Windows reparse point/junction is
        refused, existing parents must be directories, and an existing final
        component must be a regular file.  Hard links are allowed: an atomic
        ``os.replace`` rebinds the directory entry instead of writing through
        the link, and ``save`` accepts hard-linked media, so rejecting them
        would only create a save/restore asymmetry.  The first missing
        component allows the rest of the (not yet created) path, which is the
        legal first or nested restore.  Shared asset-library roots are
        intentionally not allowed here: a restore only ever writes back into
        the project it came from.
        """
        try:
            raw = journal.validate_ref(ref)
        except journal.TransactionError as exc:
            raise HistoryError(f"工程版本引用不是合法的项目相对路径：{ref}") from exc
        if os.name == "nt":
            # Windows paths compare case-insensitively; do not let
            # .VIDEO-DIRECTOR/HISTORY slip past the reserved-subtree check.
            normalized = raw.casefold()
            blocked = HISTORY_DIRNAME.casefold()
        else:
            normalized = raw
            blocked = HISTORY_DIRNAME
        if normalized == blocked or normalized.startswith(blocked + "/"):
            # The history engine's metadata tree (format.json, transactions,
            # private Git DB) is never a restorable project file.  Only that
            # subtree is reserved; other .video-director state may live there.
            raise HistoryError(f"工程版本引用指向历史元数据目录，拒绝恢复：{ref}")
        root = _project_root(self.project_id)
        destination = root / raw
        try:
            destination.relative_to(root)
        except ValueError:
            raise HistoryError(f"工程版本引用解析到项目之外：{ref}") from None

        parts = raw.split("/")
        cursor = root
        for index, part in enumerate(parts):
            cursor = cursor / part
            try:
                info = cursor.lstat()
            except FileNotFoundError:
                break
            except OSError as exc:
                raise HistoryError(f"工程版本引用无法解析：{ref}") from exc
            if _is_reparse_point(info):
                raise HistoryError(f"恢复目标是链接或重解析点，拒绝恢复：{ref}")
            if index == len(parts) - 1:
                if not stat.S_ISREG(info.st_mode):
                    raise HistoryError(f"恢复目标不是普通文件：{ref}")
            elif not stat.S_ISDIR(info.st_mode):
                raise HistoryError(f"恢复目标的父路径不是目录：{ref}")

        # Defense in depth after the walk: Windows also resolves 8.3 short names
        # (``HISTOR~1``) and case aliases, so the literal comparison above can
        # miss the metadata tree.  Resolve only now, once every existing
        # component was proven not to be a link/reparse point.
        try:
            resolved = destination.resolve()
            history_root = (root / HISTORY_DIRNAME).resolve()
        except OSError as exc:
            raise HistoryError(f"工程版本引用无法解析：{ref}") from exc
        try:
            resolved.relative_to(history_root)
        except ValueError:
            pass
        else:
            raise HistoryError(f"工程版本引用指向历史元数据目录，拒绝恢复：{ref}")

        if raw != fd.FILM_NAME:
            try:
                fd._assert_media_path_allowed(self.project_id, destination)
            except fd.FilmError as exc:
                raise HistoryError(f"工程版本引用不在允许范围内：{ref}: {exc}") from exc
        return destination

    def _load_catalog_for_restore(self, storage: Path) -> dict[str, Any]:
        """Read the existing Asset Catalog without creating Library dirs."""
        from video_director import asset_catalog as ac

        assets_dir = storage / "assets"
        try:
            ac._ensure_library_path_has_no_redirects(storage)
            ac._ensure_library_path_has_no_redirects(assets_dir)
        except (ac.AssetLibraryError, OSError) as exc:
            raise HistoryError(f"共享素材库路径不安全，拒绝恢复：{exc}") from exc
        try:
            assets_info = assets_dir.lstat()
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise HistoryError(f"共享素材库不可读，拒绝恢复：{exc}") from exc
        if _is_link_stat(assets_info) or not stat.S_ISDIR(assets_info.st_mode):
            raise HistoryError("共享素材库不是可信普通目录，拒绝恢复")
        catalog_path = assets_dir / "catalog.json"
        try:
            catalog_info = catalog_path.lstat()
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise HistoryError(f"共享素材台账不可读，拒绝恢复：{exc}") from exc
        if _is_link_stat(catalog_info) or not stat.S_ISREG(catalog_info.st_mode):
            raise HistoryError("共享素材台账不是可信普通文件，拒绝恢复")
        try:
            raw = ac._read_catalog_text_verified(catalog_path)
            catalog = json.loads(raw)
        except (ac.AssetLibraryError, OSError, UnicodeError, ValueError) as exc:
            raise HistoryError(f"共享素材台账损坏或不可读，拒绝恢复：{exc}") from exc
        if not isinstance(catalog, dict):
            raise HistoryError("共享素材台账结构无效，拒绝恢复")
        return catalog

    def _restore_library_target(
        self, asset_id: str, entry: dict, storage: Path, library_root: Path,
    ) -> Path:
        """Validate an existing catalog row's payload path without writing it."""
        from video_director import asset_catalog as ac

        if not isinstance(entry, dict):
            raise HistoryError(f"共享素材 Catalog 条目无效：{asset_id}")
        recorded_id = entry.get("asset_id")
        if isinstance(recorded_id, str) and recorded_id and recorded_id != asset_id:
            raise HistoryError(f"共享素材 Catalog 条目 ID 不一致：{asset_id}")
        raw = entry.get("file")
        if not isinstance(raw, str) or not raw.strip():
            raise HistoryError(f"共享素材 Catalog 条目缺少文件路径：{asset_id}")
        candidate = Path(raw)
        if not candidate.is_absolute():
            raise HistoryError(f"共享素材文件路径不是绝对路径：{asset_id}")
        try:
            ac._ensure_library_path_has_no_redirects(candidate)
            if ac._is_library_redirect(candidate):
                raise HistoryError(f"共享素材文件路径包含链接或重定向：{asset_id}")
            allowed = {
                os.path.normcase(str((library_root / zone).resolve(strict=False)))
                for zone in _LIBRARY_ZONES
            }
            parent_resolved = candidate.parent.resolve(strict=False)
            lexical_parent = Path(os.path.abspath(str(candidate.parent)))
        except HistoryError:
            raise
        except (ac.AssetLibraryError, OSError, ValueError) as exc:
            raise HistoryError(f"共享素材文件路径无法安全核验：{asset_id}") from exc
        if os.path.normcase(str(parent_resolved)) not in allowed:
            raise HistoryError(f"共享素材文件不在 Library 分区内：{asset_id}")
        if os.path.normcase(str(parent_resolved)) != os.path.normcase(str(lexical_parent)):
            raise HistoryError(f"共享素材文件路径包含链接或重定向：{asset_id}")
        if candidate.stem != asset_id or not _ASSET_SUFFIX_RE.fullmatch(candidate.suffix):
            raise HistoryError(f"共享素材文件名与 asset_id 不一致：{asset_id}")
        return candidate

    def _restore_asset_metadata(
        self, entry: dict, manifest: dict,
    ) -> tuple[str, str, dict[str, Any]]:
        """Resolve validated Library backend metadata for one historical asset."""
        metadata = entry.get("asset_metadata")
        if isinstance(metadata, dict):
            normalized = _normalize_asset_metadata(
                metadata, "restore", str(entry.get("ref") or ""))
            return (
                normalized["zone"],
                normalized["suffix"],
                dict(normalized["catalog"]),
            )
        # Legacy version without asset_metadata: derive only from the version's
        # own assets/manifest.json row, never from the live project or guesswork.
        asset_id = entry["asset_id"]
        manifest_entry = next((
            item for item in manifest.get("entries") or []
            if item.get("ref") == "assets/manifest.json"
            and item.get("entry_type", manifest_codec.ENTRY_TYPE_PROJECT_FILE)
            == manifest_codec.ENTRY_TYPE_PROJECT_FILE
        ), None)
        if manifest_entry is not None:
            try:
                raw = self._read_cas_entry_bytes(manifest_entry)
                rows = json.loads(raw.decode("utf-8"))
            except (HistoryError, OSError, UnicodeError, ValueError):
                rows = None
            if isinstance(rows, list):
                row = next((
                    item for item in rows
                    if isinstance(item, dict)
                    and (item.get("id") == asset_id or item.get("asset_id") == asset_id)
                ), None)
                if isinstance(row, dict):
                    raw_file = row.get("file")
                    suffix = Path(raw_file).suffix if isinstance(raw_file, str) else ""
                    zone = None
                    if isinstance(raw_file, str):
                        parts = Path(raw_file).parts
                        for candidate_zone in _LIBRARY_ZONES:
                            if candidate_zone in parts:
                                zone = candidate_zone
                                break
                    if zone is None:
                        if asset_id.startswith("generated-"):
                            zone = "generated"
                        elif asset_id.startswith("stock-"):
                            zone = "stock"
                        elif asset_id.startswith("local-"):
                            zone = "local"
                    if zone in _LIBRARY_ZONES and _ASSET_SUFFIX_RE.fullmatch(suffix):
                        metadata = {
                            "zone": zone,
                            "suffix": suffix,
                            "catalog": _sanitize_asset_catalog_metadata(row),
                        }
                        normalized = _normalize_asset_metadata(
                            metadata, "restore", str(entry.get("ref") or ""))
                        return (
                            normalized["zone"],
                            normalized["suffix"],
                            dict(normalized["catalog"]),
                        )
        raise HistoryError(f"历史版本缺少共享素材恢复元数据：{asset_id}")

    def _prepare_audio_library_restore(
        self, entry: dict, data: bytes, sha256: str, storage: Path,
    ) -> dict:
        """Preflight one historical audio_library shared asset, read-only."""
        asset_id = entry["asset_id"]
        metadata = entry.get("asset_metadata")
        if not isinstance(metadata, dict):
            raise HistoryError(
                f"历史版本缺少 audio_library 共享素材恢复元数据：{asset_id}")
        try:
            normalized = _normalize_asset_metadata(
                metadata, "restore", str(entry.get("ref") or ""),
                _AUDIO_LIBRARY_SCOPE)
        except HistoryError as exc:
            raise HistoryError(
                f"历史版本 audio_library 共享素材元数据不合法：{asset_id}：{exc}"
            ) from exc
        relative = normalized["relative"]
        suffix = normalized["suffix"]
        target = _resolve_audio_library_target(storage, relative, asset_id)
        try:
            info = target.lstat()
        except FileNotFoundError:
            info = None
        except OSError as exc:
            raise HistoryError(
                f"audio_library 共享素材目标无法核验：{asset_id}：{exc}") from exc
        if info is not None:
            if _is_link_stat(info) or not stat.S_ISREG(info.st_mode):
                raise HistoryError(f"audio_library 共享素材目标不是普通文件：{asset_id}")
            try:
                digest = _sha256_bytes(_read_stable(target, f"asset:{asset_id}"))
            except Exception as exc:
                raise HistoryError(
                    f"audio_library 共享素材目标不可读：{asset_id}：{exc}") from exc
            need_file = digest != sha256
            before_exists = True
            before_sha = digest
        else:
            need_file = True
            before_exists = False
            before_sha = None
        return {
            "scope": _AUDIO_LIBRARY_SCOPE,
            "asset_id": asset_id,
            "data": data,
            "sha256": sha256,
            "relative": relative,
            "suffix": suffix,
            "target": target,
            "storage": storage,
            "need_file": need_file,
            "need_catalog": False,
            "catalog_entry": None,
            "before_exists": before_exists,
            "before_sha": before_sha,
            "applied": False,
        }

    def _prepare_shared_asset_restores(
        self, prepared: list[tuple[dict, bytes]], manifest: dict,
    ) -> tuple[list[dict], dict[str, Any], Path]:
        """Preflight every historical shared asset before any mutation."""
        from video_director import asset_catalog as ac

        storage = _readonly_storage_root().resolve()
        library_root = storage / "assets"
        catalog = self._load_catalog_for_restore(storage)
        catalog_work = dict(catalog)
        plans: list[dict] = []
        seen: set[str] = set()
        for entry, data in prepared:
            asset_id = entry.get("asset_id")
            if not isinstance(asset_id, str) or not ASSET_ID_RE.fullmatch(asset_id):
                raise HistoryError("历史版本共享素材 asset_id 不合法")
            scope = entry.get("storage_scope")
            if scope not in (_ASSET_SCOPE_LIBRARY, _AUDIO_LIBRARY_SCOPE):
                raise HistoryError(f"共享素材条目作用域不受支持：{asset_id}")
            if asset_id in seen:
                raise HistoryError(f"历史版本重复共享素材条目：{asset_id}")
            seen.add(asset_id)
            sha256 = entry["sha256"]
            if _sha256_bytes(data) != sha256:
                raise HistoryError(f"共享素材历史 CAS 校验失败：{asset_id}")
            if scope == _AUDIO_LIBRARY_SCOPE:
                plans.append(self._prepare_audio_library_restore(
                    entry, data, sha256, storage))
                continue
            existing = catalog_work.get(asset_id)
            catalog_entry: dict[str, Any] | None = None
            if existing is not None:
                if not isinstance(existing, dict):
                    raise HistoryError(f"共享素材 Catalog 条目无效：{asset_id}")
                if _recorded_content_hash_conflicts(existing.get("content_hash"), sha256):
                    raise HistoryError(
                        f"共享素材 {asset_id} 已存在但内容 SHA 不一致，拒绝恢复")
                target = self._restore_library_target(
                    asset_id, existing, storage, library_root)
                zone = target.parent.name
                suffix = target.suffix
                need_catalog = False
            else:
                zone, suffix, catalog_fields = self._restore_asset_metadata(
                    entry, manifest)
                target = library_root / zone / f"{asset_id}{suffix}"
                try:
                    ac._ensure_library_path_has_no_redirects(target)
                except (ac.AssetLibraryError, OSError) as exc:
                    raise HistoryError(
                        f"共享素材恢复路径不安全：{asset_id}：{exc}") from exc
                if _recorded_content_hash_conflicts(
                    catalog_fields.get("content_hash"), sha256
                ):
                    raise HistoryError(
                        f"历史版本共享素材元数据 SHA 不一致：{asset_id}")
                catalog_entry = dict(catalog_fields)
                catalog_entry["asset_id"] = asset_id
                if not isinstance(catalog_entry.get("type"), str) or not catalog_entry["type"]:
                    catalog_entry["type"] = entry.get("asset_type") or "other"
                catalog_entry["file"] = str(target)
                if not catalog_entry.get("content_hash"):
                    catalog_entry["content_hash"] = sha256[:24]
                catalog_work[asset_id] = catalog_entry
                need_catalog = True
            try:
                info = target.lstat()
            except FileNotFoundError:
                info = None
            except OSError as exc:
                raise HistoryError(f"共享素材目标无法核验：{asset_id}：{exc}") from exc
            if info is not None:
                if _is_link_stat(info) or not stat.S_ISREG(info.st_mode):
                    raise HistoryError(f"共享素材目标不是普通文件：{asset_id}")
                try:
                    digest = _sha256_bytes(_read_stable(target, f"asset:{asset_id}"))
                except Exception as exc:
                    raise HistoryError(f"共享素材目标不可读：{asset_id}：{exc}") from exc
                if digest != sha256:
                    raise HistoryError(
                        f"共享素材 {asset_id} 已存在但内容 SHA 不一致，拒绝覆盖")
                need_file = False
            else:
                need_file = True
            plans.append({
                "scope": _ASSET_SCOPE_LIBRARY,
                "asset_id": asset_id,
                "data": data,
                "sha256": sha256,
                "zone": zone,
                "suffix": suffix,
                "target": target,
                "need_file": need_file,
                "need_catalog": need_catalog,
                "catalog_entry": catalog_entry,
            })
        return plans, catalog_work, storage

    def _write_library_payload(
        self, target: Path, data: bytes, asset_id: str,
    ) -> None:
        """Publish one missing Library payload without overwriting existing bytes."""
        from video_director import asset_catalog as ac

        parent = target.parent
        try:
            ac._ensure_library_path_has_no_redirects(parent)
            ac._ensure_library_path_has_no_redirects(target)
            parent_info = parent.lstat()
        except (ac.AssetLibraryError, OSError) as exc:
            raise HistoryError(f"共享素材目标目录不安全：{asset_id}：{exc}") from exc
        if _is_link_stat(parent_info) or not stat.S_ISDIR(parent_info.st_mode):
            raise HistoryError(f"共享素材目标目录不是可信普通目录：{asset_id}")
        try:
            target.lstat()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise HistoryError(f"共享素材目标无法核验：{asset_id}：{exc}") from exc
        else:
            raise HistoryError(f"共享素材目标已存在，拒绝覆盖：{asset_id}")
        descriptor: int | None = None
        temporary: Path | None = None
        try:
            descriptor, temp_name = tempfile.mkstemp(
                prefix=f".{asset_id}.", suffix=".tmp", dir=str(parent))
            temporary = Path(temp_name)
            ac._ensure_library_path_has_no_redirects(temporary)
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise HistoryError(f"共享素材临时文件不是普通文件：{asset_id}")
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = None
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            ac._ensure_library_path_has_no_redirects(parent)
            ac._ensure_library_path_has_no_redirects(target)
            try:
                target.lstat()
            except FileNotFoundError:
                pass
            else:
                raise HistoryError(f"共享素材目标已存在，拒绝覆盖：{asset_id}")
            if not atomic_replace(temporary, target):
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
                raise HistoryError(f"共享素材文件持久化未确认：{asset_id}")
            temporary = None
        except HistoryError:
            raise
        except (OSError, ac.AssetLibraryError) as exc:
            raise HistoryError(f"共享素材文件恢复失败：{asset_id}：{exc}") from exc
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

    def _cleanup_new_library_files(
        self, created: list[Path], storage: Path,
    ) -> None:
        """Remove only files this restore created and no catalog row references."""
        current: dict[str, Any] | None
        try:
            current = self._load_catalog_for_restore(storage)
        except HistoryError:
            current = None
        referenced = {
            os.path.normcase(os.path.abspath(str(item.get("file"))))
            for item in (current or {}).values()
            if isinstance(item, dict) and isinstance(item.get("file"), str)
        }
        for path in created:
            if os.path.normcase(os.path.abspath(str(path))) in referenced:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def _ensure_audio_library_parent(
        self, storage: Path, relative: str, asset_id: str,
    ) -> Path:
        """Create missing ``storage/audio_library`` parent directories safely."""
        from video_director import asset_catalog as ac

        rel = _validate_audio_library_relative(relative, asset_id)
        audio_root = storage / _AUDIO_LIBRARY_DIRNAME
        try:
            ac._ensure_library_path_has_no_redirects(storage)
            ac._ensure_library_path_has_no_redirects(audio_root)
            root_info = audio_root.lstat()
        except FileNotFoundError:
            root_info = None
        except (ac.AssetLibraryError, OSError) as exc:
            raise HistoryError(
                f"audio_library 根目录不安全：{asset_id}：{exc}") from exc
        if root_info is None:
            try:
                audio_root.mkdir()
            except FileExistsError:
                pass
            except OSError as exc:
                raise HistoryError(
                    f"audio_library 根目录无法创建：{asset_id}：{exc}") from exc
            try:
                ac._ensure_library_path_has_no_redirects(audio_root)
                root_info = audio_root.lstat()
            except (ac.AssetLibraryError, OSError) as exc:
                raise HistoryError(
                    f"audio_library 根目录无法核验：{asset_id}：{exc}") from exc
        if _is_link_stat(root_info) or not stat.S_ISDIR(root_info.st_mode):
            raise HistoryError(f"audio_library 根目录不是可信普通目录：{asset_id}")
        cursor = audio_root
        for part in rel.split("/")[:-1]:
            cursor = cursor / part
            try:
                ac._ensure_library_path_has_no_redirects(cursor)
                info = cursor.lstat()
            except FileNotFoundError:
                try:
                    cursor.mkdir()
                except FileExistsError:
                    pass
                except OSError as exc:
                    raise HistoryError(
                        f"audio_library 目录无法创建：{asset_id}：{exc}") from exc
                try:
                    ac._ensure_library_path_has_no_redirects(cursor)
                    info = cursor.lstat()
                except (ac.AssetLibraryError, OSError) as exc:
                    raise HistoryError(
                        f"audio_library 目录无法核验：{asset_id}：{exc}") from exc
            except (ac.AssetLibraryError, OSError) as exc:
                raise HistoryError(
                    f"audio_library 目录不安全：{asset_id}：{exc}") from exc
            if _is_link_stat(info) or not stat.S_ISDIR(info.st_mode):
                raise HistoryError(
                    f"audio_library 父路径不是可信目录：{asset_id}")
        return _resolve_audio_library_target(storage, rel, asset_id)

    def _write_audio_library_payload(
        self, storage: Path, relative: str, data: bytes, asset_id: str, *,
        replace: bool, expected_before_sha: str | None = None,
    ) -> Path:
        """Atomically create or replace one audio_library payload file."""
        from video_director import asset_catalog as ac

        target = self._ensure_audio_library_parent(storage, relative, asset_id)
        try:
            info = target.lstat()
        except FileNotFoundError:
            info = None
        except OSError as exc:
            raise HistoryError(
                f"audio_library 共享素材目标无法核验：{asset_id}：{exc}") from exc
        if info is not None:
            if _is_link_stat(info) or not stat.S_ISREG(info.st_mode):
                raise HistoryError(
                    f"audio_library 共享素材目标不是普通文件：{asset_id}")
            if not replace:
                raise HistoryError(
                    f"audio_library 共享素材目标已存在，拒绝覆盖：{asset_id}")
            try:
                current_sha = _sha256_bytes(
                    _read_stable(target, f"asset:{asset_id}"))
            except Exception as exc:
                raise HistoryError(
                    f"audio_library 共享素材目标不可读：{asset_id}：{exc}") from exc
            if expected_before_sha is None or current_sha != expected_before_sha:
                raise HistoryError(
                    f"audio_library 共享素材在恢复前发生变化，拒绝覆盖：{asset_id}")
        elif replace:
            raise HistoryError(
                f"audio_library 共享素材目标在恢复前缺失，拒绝继续：{asset_id}")
        parent = target.parent
        descriptor: int | None = None
        temporary: Path | None = None
        try:
            ac._ensure_library_path_has_no_redirects(parent)
            ac._ensure_library_path_has_no_redirects(target)
            descriptor, temp_name = tempfile.mkstemp(
                prefix=f".{asset_id}.", suffix=".tmp", dir=str(parent))
            temporary = Path(temp_name)
            ac._ensure_library_path_has_no_redirects(temporary)
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise HistoryError(f"audio_library 临时文件不是普通文件：{asset_id}")
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = None
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            ac._ensure_library_path_has_no_redirects(parent)
            ac._ensure_library_path_has_no_redirects(target)
            if not atomic_replace(temporary, target):
                if not replace:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise HistoryError(
                    f"audio_library 共享素材文件持久化未确认：{asset_id}")
            temporary = None
        except HistoryError:
            raise
        except (OSError, ac.AssetLibraryError) as exc:
            raise HistoryError(
                f"audio_library 共享素材文件恢复失败：{asset_id}：{exc}") from exc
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
        return target

    def _rollback_audio_plan(self, plan: dict) -> None:
        """Restore one audio_library target to its exact pre-restore state."""
        asset_id = plan["asset_id"]
        storage = plan.get("storage")
        if not isinstance(storage, Path):
            raise HistoryError(f"audio_library 回滚缺少存储根信息：{asset_id}")
        relative = plan["relative"]
        target = _resolve_audio_library_target(storage, relative, asset_id)
        try:
            info = target.lstat()
        except FileNotFoundError:
            info = None
        except OSError as exc:
            raise HistoryError(
                f"audio_library 回滚目标无法核验：{asset_id}：{exc}") from exc
        if info is not None and (
                _is_link_stat(info) or not stat.S_ISREG(info.st_mode)):
            raise HistoryError(f"audio_library 回滚目标不是普通文件：{asset_id}")
        current_sha: str | None = None
        if info is not None:
            try:
                current_sha = _sha256_bytes(
                    _read_stable(target, f"asset:{asset_id}"))
            except Exception as exc:
                raise HistoryError(
                    f"audio_library 回滚目标不可读：{asset_id}：{exc}") from exc
        if plan.get("before_exists"):
            before = plan.get("before_bytes")
            expected_before = plan.get("before_sha")
            if (not isinstance(before, (bytes, bytearray))
                    or not isinstance(expected_before, str)
                    or _sha256_bytes(bytes(before)) != expected_before):
                raise HistoryError(f"audio_library 回滚备份校验失败：{asset_id}")
            if current_sha == expected_before:
                # The write never replaced the target (or was already undone).
                return
            if current_sha is not None and current_sha != plan["sha256"]:
                raise HistoryError(
                    f"audio_library 回滚目标已被外部修改，拒绝覆盖：{asset_id}")
            self._write_audio_library_payload(
                storage, relative, bytes(before), asset_id,
                replace=current_sha is not None,
                expected_before_sha=current_sha)
            actual = _sha256_bytes(_read_stable(target, f"asset:{asset_id}"))
            if actual != expected_before:
                raise HistoryError(f"audio_library 回滚后文件校验失败：{asset_id}")
        else:
            if info is None:
                return
            if current_sha != plan["sha256"]:
                raise HistoryError(
                    f"audio_library 回滚目标已被外部修改，拒绝删除：{asset_id}")
            try:
                target.unlink()
            except OSError as exc:
                raise HistoryError(
                    f"audio_library 新建文件回滚失败：{asset_id}：{exc}") from exc

    def _rollback_applied_audio_plans(self, plans: list[dict]) -> list[str]:
        errors: list[str] = []
        for plan in reversed(list(plans or [])):
            if (plan.get("scope") != _AUDIO_LIBRARY_SCOPE
                    or not plan.get("applied")):
                continue
            try:
                self._rollback_audio_plan(plan)
            except Exception as exc:  # noqa: BLE001 - collect every rollback failure
                errors.append(f"{plan.get('asset_id')}: {exc}")
            else:
                plan["applied"] = False
        return errors

    def _apply_audio_library_restores(
        self, plans: list[dict], storage: Path, transaction_id: str | None,
    ) -> list[str]:
        """Create or replace audio_library payloads with backup + rollback."""
        pending = [plan for plan in plans if plan.get("need_file")]
        if not pending:
            return []
        if not transaction_id:
            raise HistoryError("audio_library 共享素材恢复缺少事务标识，拒绝写入")
        applied: list[dict] = []
        try:
            for plan in pending:
                asset_id = plan["asset_id"]
                target = _resolve_audio_library_target(
                    storage, plan["relative"], asset_id)
                try:
                    info = target.lstat()
                except FileNotFoundError:
                    info = None
                except OSError as exc:
                    raise HistoryError(
                        f"audio_library 共享素材目标无法核验：{asset_id}：{exc}") from exc
                if info is not None:
                    if _is_link_stat(info) or not stat.S_ISREG(info.st_mode):
                        raise HistoryError(
                            f"audio_library 共享素材目标不是普通文件：{asset_id}")
                    try:
                        before = _read_stable(target, f"asset:{asset_id}")
                    except Exception as exc:
                        raise HistoryError(
                            f"audio_library 共享素材目标不可读：{asset_id}：{exc}") from exc
                    before_sha = _sha256_bytes(before)
                    if (not plan["before_exists"]
                            or before_sha != plan["before_sha"]):
                        raise HistoryError(
                            f"audio_library 共享素材在恢复前发生变化，拒绝覆盖：{asset_id}")
                    backup_path = manifest_codec._backup_before_bytes(
                        self.project_id, transaction_id,
                        f"audio:{asset_id}:{plan['relative']}", before)
                    plan["backup_path"] = backup_path
                    plan["before_bytes"] = before
                else:
                    if plan["before_exists"]:
                        raise HistoryError(
                            f"audio_library 共享素材在恢复前被移除，拒绝继续：{asset_id}")
                    plan["before_bytes"] = None
                plan["target"] = target
                plan["storage"] = storage
            for plan in pending:
                plan["applied"] = True
                applied.append(plan)
                self._write_audio_library_payload(
                    storage, plan["relative"], plan["data"], plan["asset_id"],
                    replace=plan["before_exists"],
                    expected_before_sha=plan["before_sha"])
            for plan in applied:
                target = _resolve_audio_library_target(
                    storage, plan["relative"], plan["asset_id"])
                try:
                    digest = _sha256_bytes(
                        _read_stable(target, f"asset:{plan['asset_id']}"))
                except Exception as exc:
                    raise HistoryError(
                        f"audio_library 共享素材恢复后不可读：{plan['asset_id']}：{exc}"
                    ) from exc
                if digest != plan["sha256"]:
                    raise HistoryError(
                        f"audio_library 共享素材恢复后校验失败：{plan['asset_id']}")
        except Exception as exc:
            errors = self._rollback_applied_audio_plans(pending)
            if errors:
                raise HistoryError(
                    "audio_library 共享素材恢复失败且回滚不完整："
                    + "；".join(errors)) from exc
            if isinstance(exc, HistoryError):
                raise
            raise HistoryError(
                f"audio_library 共享素材恢复失败：{exc}") from exc
        return [plan["asset_id"] for plan in pending]

    def _apply_shared_asset_restores(
        self, plans: list[dict], catalog_work: dict[str, Any], storage: Path,
        transaction_id: str | None = None,
    ) -> list[str]:
        if not plans:
            return []
        from video_director import asset_catalog as ac

        library_plans = [
            plan for plan in plans
            if plan.get("scope", _ASSET_SCOPE_LIBRARY) == _ASSET_SCOPE_LIBRARY
        ]
        audio_plans = [
            plan for plan in plans
            if plan.get("scope") == _AUDIO_LIBRARY_SCOPE
        ]
        restored: list[str] = []
        # audio_library targets are outside the project and Asset Catalog; write
        # them first so a later Library failure can still roll them back from
        # the per-plan backups instead of leaving a half-restored version.
        restored.extend(
            self._apply_audio_library_restores(
                audio_plans, storage, transaction_id))
        needs_file = [plan for plan in library_plans if plan["need_file"]]
        needs_catalog = any(plan["need_catalog"] for plan in library_plans)
        if needs_file or needs_catalog:
            created: list[Path] = []
            try:
                if needs_file:
                    root = ac.library_root()
                    for plan in needs_file:
                        ac._ensure_library_subdir(root, plan["zone"])
                        ac._ensure_library_path_has_no_redirects(plan["target"])
                        self._write_library_payload(
                            plan["target"], plan["data"], plan["asset_id"])
                        created.append(plan["target"])
                if needs_catalog:
                    ac._save_catalog(catalog_work)
            except Exception as exc:
                self._cleanup_new_library_files(created, storage)
                if isinstance(exc, HistoryError):
                    raise
                raise HistoryError(
                    f"共享素材恢复失败，已清理新建且未被引用的文件：{exc}") from exc
            restored.extend(
                plan["asset_id"] for plan in library_plans
                if plan["need_file"] or plan["need_catalog"]
            )
        return restored

    def restore(self, version_id: str, *,
                _catalog_lock_held: bool = False) -> dict:
        """Restore a version with a durable, crash-safe transaction.

        Ordering is the crash-safety contract: the journal is persisted before
        the first project byte changes, then all files are written and
        re-verified, then HEAD moves, then the transaction is marked COMMITTED
        and only then cleared.  A kill at any point leaves either the complete
        target version (resumed on the next start) or the complete original
        bytes (rolled back), never a partial file.

        Shared Library assets are restored from the version's verified private
        CAS when missing, or refused without overwriting when the same Asset ID
        now maps to different content.
        """
        _readonly_storage_root()
        if not _catalog_lock_held:
            from video_director.asset_catalog import _catalog_lock
            with _catalog_lock():
                return self.restore(version_id, _catalog_lock_held=True)
        self.ensure_format()
        self.recover_interrupted()
        if not _commit_id(version_id):
            raise HistoryError(f"invalid version id: {version_id}")
        manifest = self.load(version_id)
        # Set-level preflight before any before-read, backup or journal write:
        # a parent/child pair (``media`` + ``media/clip.mp4``) can pass per-ref
        # validation and then fail only after the journal exists.  Reject it
        # while the project is still untouched.
        try:
            journal.validate_ref_set([entry["ref"] for entry in manifest["entries"]])
        except journal.TransactionError as exc:
            raise HistoryError(f"工程版本引用集合不合法：{exc}") from exc

        asset_entries = [
            entry for entry in manifest["entries"]
            if entry.get("entry_type") == manifest_codec.ENTRY_TYPE_ASSET_ID
        ]
        project_entries = [
            entry for entry in manifest["entries"]
            if entry.get("entry_type", manifest_codec.ENTRY_TYPE_PROJECT_FILE)
            == manifest_codec.ENTRY_TYPE_PROJECT_FILE
        ]
        prepared_assets = [
            (entry, self._read_cas_entry_bytes(entry))
            for entry in asset_entries
        ]
        if prepared_assets:
            asset_plans, catalog_work, library_storage = (
                self._prepare_shared_asset_restores(prepared_assets, manifest)
            )
        else:
            asset_plans, catalog_work, library_storage = (
                [], {}, _readonly_storage_root().resolve()
            )

        transaction_id = journal.new_transaction_id()
        operations: list[dict[str, Any]] = []
        # Sizes are kept in memory for the immediate write/re-verify only.  The
        # restore journal format records SHA-256 but no length, and this batch
        # must not change that persisted shape.
        sizes: dict[str, int] = {}
        for entry in project_entries:

            destination = self._restore_destination(entry["ref"])
            if _is_symlink(destination):
                raise HistoryError(f"恢复目标不是普通文件：{entry['ref']}")
            _read_cas_object(
                self.project_id, entry["kind"], entry["cas"],
                sha256=entry["sha256"], size_bytes=entry["size_bytes"])
            before = destination.read_bytes() if destination.is_file() else None
            sizes[entry["ref"]] = entry["size_bytes"]
            operations.append({
                "ref": entry["ref"],
                "kind": entry["kind"],
                "cas": entry["cas"],
                "before_sha": _sha256_bytes(before) if before is not None else None,
                "before_exists": before is not None,
                "before_backup": manifest_codec._backup_before_bytes(
                    self.project_id, transaction_id, entry["ref"], before),
                "after_sha": entry["sha256"],
            })

        journal.begin(self.project_id, transaction_id, version_id=version_id,
                      operations=operations)
        try:
            for operation in operations:
                data = _read_cas_object(
                    self.project_id, operation["kind"], operation["cas"],
                    sha256=operation["after_sha"],
                    size_bytes=sizes[operation["ref"]])
                _write_atomic_bytes(self._restore_destination(operation["ref"]), data)
            # Verify the complete file set before HEAD moves: a write that
            # silently produced different bytes must roll the whole restore
            # back, not be committed as success.
            for operation in operations:
                destination = self._restore_destination(operation["ref"])
                if (not destination.is_file()
                        or _sha256_bytes(destination.read_bytes()) != operation["after_sha"]):
                    raise HistoryError(f"恢复后文件校验失败：{operation['ref']}")
            restored_library_assets = self._apply_shared_asset_restores(
                asset_plans, catalog_work, library_storage, transaction_id)
        except Exception as exc:
            audio_errors = self._rollback_applied_audio_plans(asset_plans)
            self._rollback_after_failure(transaction_id, exc)
            if audio_errors:
                raise HistoryError(
                    "恢复失败且 audio_library 共享素材回滚不完整："
                    + "；".join(audio_errors)) from exc
            raise

        # Phase 2: validate the target commit, then move HEAD.  A failure here
        # has not moved HEAD, so the whole restore may still be rolled back.
        try:
            self._validate_version_commit(version_id)
            self._write_head(version_id)
        except Exception as exc:
            audio_errors = self._rollback_applied_audio_plans(asset_plans)
            self._rollback_after_failure(transaction_id, exc)
            if audio_errors:
                raise HistoryError(
                    "恢复失败且 audio_library 共享素材回滚不完整："
                    + "；".join(audio_errors)) from exc
            raise

        # Phase 3: HEAD is durable.  A terminal-bookkeeping failure must not
        # roll the files back; the journal stays and the next recovery resumes.
        report = manifest_codec._restore_report(version_id, manifest)
        report["restored_library_assets"] = restored_library_assets
        report["journal_pending"] = not self._finish_transaction(transaction_id)
        return report


_40_HEX = None


def _rollback_incomplete_message(incomplete: list[dict]) -> str:
    """One clear message listing the sanitized relative refs still not restored."""
    refs = sorted({str(ref) for outcome in incomplete
                   for ref in outcome.get("failed_refs") or []})
    return ("ROLLBACK_INCOMPLETE：以下文件未能回滚，事务日志已保留以便重试："
            + ", ".join(refs))


def _is_reparse_point(info: Any) -> bool:
    """A symlink or Windows reparse point/junction is never a legal target."""
    mask = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(
        int(getattr(info, "st_file_attributes", 0) or 0) & mask)


def _read_cas_object(project_id: str, kind: str, digest: str, *,
                     sha256: str, size_bytes: int | None = None) -> bytes:
    """Read one content-addressed object through the shared safe leaf reader.

    The path is derived from the validated project id + kind + digest; the leaf
    itself is read by ``project_history._read_cas_object``, which inspects it
    with ``lstat`` first (symlink/reparse/non-regular fails closed) and verifies
    the size (when the manifest records one) and SHA-256.  Restore preflight and
    immediate re-verification pass the manifest size; a restore journal records
    no size, so recovery verifies only the digest and regular/no-link, exactly
    as ``history_manifest._complete_journal`` does.
    """
    if kind not in ("object", "media"):
        raise HistoryError(f"未知的工程版本对象类型：{kind}")
    if not re.fullmatch(r"[0-9a-f]{64}", str(digest or "")):
        raise HistoryError("工程版本对象摘要不合法")
    if not re.fullmatch(r"[0-9a-f]{64}", str(sha256 or "")):
        raise HistoryError("工程版本对象期望摘要不合法")
    return _read_cas_leaf(
        _object_path(project_id, kind, digest), sha256, size_bytes)


def _commit_id(value: str) -> bool:
    import re

    return bool(re.fullmatch(r"[0-9a-f]{40}", str(value or "")))