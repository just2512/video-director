"""Serialized, atomic updates to a project's shared assets/manifest.json."""
from __future__ import annotations

import inspect
import json
import os
import stat
import tempfile
from contextlib import nullcontext
from pathlib import Path
from typing import Callable, Iterable

from video_director import config
from video_director.project_lock import project_lock, validate_project_id
from video_director.storage_durability import atomic_replace


class ProjectManifestError(RuntimeError):
    """The project's asset manifest cannot be safely read or updated."""


def _is_reparse_redirect(path: Path) -> bool:
    """Detect symlinks and Windows junctions/reparse points without following them."""
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ProjectManifestError(
            f"项目素材清单路径无法安全核验：{path}：{exc}"
        ) from exc
    if stat.S_ISLNK(metadata.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if int(getattr(metadata, "st_file_attributes", 0) or 0) & reparse_flag:
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def _storage_root_without_creating() -> Path:
    """Resolve the storage root without creating it; support legacy test stubs."""
    resolver = config.composer_storage_root
    try:
        parameters = inspect.signature(resolver).parameters
    except (TypeError, ValueError):
        try:
            return Path(resolver(create=False))
        except TypeError:
            return Path(resolver())
    accepts_create = "create" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )
    # Real config.composer_storage_root(create=False) never creates directories.
    # Legacy monkeypatched ``lambda: root`` stubs predate the ``create`` keyword.
    return Path(resolver(create=False) if accepts_create else resolver())


def _validated_manifest_path(project_id: str, *, create_assets: bool = False) -> Path:
    """Resolve the manifest only inside a real project/assets directory.

    Validate the storage root before config.project_dir(): project_dir creates
    the storage root and project directory, so a storage-root junction would
    otherwise mint directories inside its external target before rejection.
    Then validate before acquiring project_lock: project_lock creates plans/ and
    its lock file, so a project-root symlink/junction must be rejected before
    that side effect. Revalidate after directory creation to close simple
    path-swap windows.
    """
    pid = validate_project_id(project_id)
    try:
        storage_root = _storage_root_without_creating()
    except (OSError, ValueError) as exc:
        raise ProjectManifestError("项目目录不是可信的普通目录，已拒绝访问") from exc
    if _is_reparse_redirect(storage_root):
        raise ProjectManifestError("项目目录不是可信的普通目录，已拒绝访问")
    try:
        base = config.project_dir(pid)
    except (OSError, ValueError) as exc:
        raise ProjectManifestError("项目目录不是可信的普通目录，已拒绝访问") from exc
    if (
        _is_reparse_redirect(base.parent)
        or _is_reparse_redirect(base)
        or not base.is_dir()
    ):
        raise ProjectManifestError("项目目录不是可信的普通目录，已拒绝访问")
    assets = base / "assets"
    if _is_reparse_redirect(assets):
        raise ProjectManifestError("项目 assets 目录是符号链接或重解析点，已拒绝访问")
    if assets.exists() and not assets.is_dir():
        raise ProjectManifestError("项目 assets 路径不是目录，已拒绝访问")
    if create_assets:
        assets.mkdir(parents=False, exist_ok=True)
        if _is_reparse_redirect(assets) or not assets.is_dir():
            raise ProjectManifestError("项目 assets 目录发生路径变化，已拒绝写入")
    return assets / "manifest.json"


def manifest_path(project_id: str) -> Path:
    return _validated_manifest_path(project_id)


def _read_unlocked(project_id: str) -> list[dict]:
    path = _validated_manifest_path(project_id)
    # A symlink or non-regular manifest is not a trustworthy reference record.
    if _is_reparse_redirect(path):
        raise ProjectManifestError("项目素材清单是符号链接或重解析点，已拒绝读取")
    if path.exists() and not path.is_file():
        raise ProjectManifestError("项目素材清单不是普通文件，已拒绝读取")
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError) as exc:
        raise ProjectManifestError(
            f"项目素材清单无法读取，已拒绝覆盖：{exc}"
        ) from exc
    try:
        entries = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProjectManifestError(
            f"项目素材清单 JSON 损坏，已拒绝覆盖：{exc}"
        ) from exc
    if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
        raise ProjectManifestError("项目素材清单结构无效；预期为对象数组，已拒绝覆盖")
    return entries


def read_project_manifest(project_id: str) -> list[dict]:
    """Return a consistent copy of the project's current asset manifest."""
    _validated_manifest_path(project_id)
    with project_lock(project_id):
        _validated_manifest_path(project_id)
        return _read_unlocked(project_id)


def _write_atomic(path: Path, entries: list[dict]) -> None:
    # Revalidate the parent immediately before creating the temporary file.
    project_id = path.parent.parent.name
    validated = _validated_manifest_path(project_id, create_assets=True)
    if validated != path:
        raise ProjectManifestError("项目素材清单路径发生变化，已拒绝写入")
    payload = json.dumps(entries, ensure_ascii=False, indent=2)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        # Check again immediately before replacing the destination.
        if _is_reparse_redirect(path.parent) or _is_reparse_redirect(path):
            raise ProjectManifestError("项目素材清单路径不安全，已拒绝替换")
        if not atomic_replace(temp, path):
            raise ProjectManifestError("项目素材清单已原子替换，但目录持久化未确认；请安全重试")
    except Exception:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def mutate_project_manifest(
    project_id: str,
    mutate: Callable[[list[dict]], object],
    *,
    _catalog_lock_held: bool = False,
) -> object:
    """Run a read/modify/write transaction under catalog + project locks."""
    # Do this before the catalog/project locks: both can create persistent files.
    _validated_manifest_path(project_id)
    if _catalog_lock_held:
        catalog_lock = nullcontext()
    else:
        from video_director.asset_catalog import _catalog_lock
        catalog_lock = _catalog_lock()
    with catalog_lock:
        with project_lock(project_id):
            _validated_manifest_path(project_id)
            entries = _read_unlocked(project_id)
            before = json.dumps(entries, ensure_ascii=False, sort_keys=True)
            result = mutate(entries)
            after = json.dumps(entries, ensure_ascii=False, sort_keys=True)
            if after != before:
                _write_atomic(_validated_manifest_path(project_id, create_assets=True), entries)
            return result


def merge_project_manifest_entries(
    project_id: str,
    additions: Iterable[dict],
    *,
    replace_ids: Iterable[str] = (),
    reject_conflicting_ids: bool = False,
    _catalog_lock_held: bool = False,
) -> list[str]:
    """Merge rows without dropping concurrent additions; replacement is explicit."""
    rows = [dict(item) for item in additions]
    replacements = {str(item) for item in replace_ids}
    for item in rows:
        asset_id = item.get("id")
        if not isinstance(asset_id, str) or not asset_id.strip():
            raise ProjectManifestError("素材清单条目缺少有效 id")

    added: list[str] = []

    def apply(entries: list[dict]) -> list[str]:
        index_by_id = {
            item.get("id"): index
            for index, item in enumerate(entries)
            if isinstance(item.get("id"), str)
        }
        for item in rows:
            asset_id = item["id"]
            index = index_by_id.get(asset_id)
            if index is not None and asset_id in replacements:
                entries[index] = item
                added.append(asset_id)
                continue
            if index is not None:
                if reject_conflicting_ids and entries[index] != item:
                    raise ProjectManifestError(
                        f"素材 ID 冲突：{asset_id} 已指向另一条素材记录"
                    )
                continue
            index_by_id[asset_id] = len(entries)
            entries.append(item)
            added.append(asset_id)
        return list(added)

    return mutate_project_manifest(
        project_id, apply, _catalog_lock_held=_catalog_lock_held
    )  # type: ignore[return-value]
