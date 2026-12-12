"""Helpers shared by the project history store: head ref, message codec,
CAS reads, backups and the v1→v2 layout migration."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any


def migrate_format(project_id: str) -> dict:
    """Create, validate or migrate the history store format descriptor.

    A missing file initializes a fresh v2 store; an unparsable or symlinked
    file is a corruption signal that fails closed instead of being treated as
    "no history yet".  A v1 layout is migrated to the Git DAG in place while
    keeping the legacy snapshots directory untouched.
    """
    from video_director.project_history import (
        FORMAT_VERSION,
        HistoryError,
        _format_path,
        _git_dir,
        _history_root,
        _write_atomic_bytes,
    )
    from video_director import history_git_store as git_store

    path = _format_path(project_id)
    if path.is_symlink():
        raise HistoryError("history format file is a symlink; refusing to use it")
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise HistoryError(f"history format file corrupt: {exc}") from exc
        version = data.get("format_version")
        if not isinstance(version, int):
            raise HistoryError("history format_version must be an integer")
        if version == FORMAT_VERSION:
            return data
        if version == 1:
            return _migrate_v1_to_v2(project_id, data)
        raise HistoryError(
            f"history format_version {version} is newer than this build supports"
        )
    descriptor = {"format_version": FORMAT_VERSION, "created_ns": time.time_ns()}
    _write_atomic_bytes(path, json.dumps(descriptor, ensure_ascii=False).encode("utf-8"))
    git_store.init_repository(_git_dir(project_id), _history_root(project_id).parent)
    # The journal directory exists from the first save so a later crash is
    # always recoverable, even before the first version is written.
    (_history_root(project_id) / "transactions").mkdir(parents=True, exist_ok=True)
    return descriptor


def _head_ref_path(project_id: str) -> Path:
    """Packed/loose-ref aware path for the store's head ref.

    ``git update-ref`` may write the value into ``packed-refs`` instead of a
    loose file, so this returns the loose path *and* the packed refs path is
    consulted by :func:`read_head_ref`.
    """
    from video_director.project_history import HEAD_REF, _git_dir

    parts = HEAD_REF.split("/") if HEAD_REF.startswith("refs/") else HEAD_REF.split("/")
    return _git_dir(project_id).joinpath(*parts)


def read_head_ref(project_id: str) -> tuple[str | None, str]:
    """Return ``(commit_id, health)`` for the head ref.

    ``health`` is ``missing`` (no history yet), ``ok`` or ``corrupt`` (the ref
    exists but does not resolve to a commit).
    """
    from video_director import history_git_store as git_store
    from video_director.project_history import HEAD_REF, _git_dir, _project_root

    loose = _head_ref_path(project_id)
    if loose.is_symlink():
        return None, "corrupt"
    if not loose.exists():
        packed = _git_dir(project_id) / "packed-refs"
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1] == HEAD_REF:
                    return parts[0], "ok"
        return None, "missing"
    try:
        raw = loose.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None, "corrupt"
    if not raw:
        return None, "corrupt"
    commit_id = git_store.read_ref(_git_dir(project_id), _project_root(project_id), HEAD_REF)
    if commit_id is None:
        return None, "corrupt"
    return commit_id, "ok"


def _message_from_manifest(manifest: dict) -> str:
    """Serialize a version manifest into a Git commit message.

    The manifest is the single source of truth for a version's metadata; the
    commit message keeps it as one JSON line per field so ``git log`` stays
    greppable while ``load()`` can rebuild the manifest deterministically.
    """
    serializable = dict(manifest)
    serializable.pop("version_id", None)
    return "VERSION " + json.dumps(serializable, ensure_ascii=False, sort_keys=True)


def _manifest_from_message(message: str) -> dict | None:
    if not message.startswith("VERSION "):
        return None
    try:
        data = json.loads(message[len("VERSION "):].strip())
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _label_from_message(message: str) -> str | None:
    manifest = _manifest_from_message(message)
    if manifest is None:
        return message or None
    return manifest.get("label")


def _require_tree(git_dir: Path, work_tree: Path, commit_id: str):
    from video_director import history_git_store as git_store

    result = git_store.run_git(
        git_dir, work_tree, "rev-parse", "--verify", "--quiet", f"{commit_id}^{{tree}}"
    )
    if result.returncode != 0:
        raise RuntimeError(f"commit tree missing for {commit_id}")
    return result.stdout.decode("utf-8").strip()


def _read_cas_verified(path: Path, expected_cas: str) -> bytes:
    """Read a CAS object and confirm its file name still matches its content."""
    import hashlib

    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected_cas:
        raise RuntimeError(f"content-addressed object corrupted: {expected_cas}")
    return data


def _backup_before_bytes(project_id: str, transaction_id: str, ref: str,
                         data: bytes | None) -> str | None:
    """Persist the pre-restore bytes so a rollback can restore them exactly."""
    if data is None:
        return None
    from video_director.project_history import (
        _history_root, _is_symlink, _sha256_bytes, _write_atomic_bytes,
    )

    digest = _sha256_bytes(data)
    directory = _history_root(project_id) / "backups" / transaction_id
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{_safe_slug(ref)}.{digest}"
    if path.is_file() and not _is_symlink(path):
        return str(path)
    _write_atomic_bytes(path, data)
    return str(path)


def _complete_journal(project_id: str, record: dict) -> None:
    """Re-apply every file of a journaled restore that may be missing."""
    from video_director.project_history import (
        _object_path, _sha256_bytes, _write_atomic_bytes,
    )

    for operation in record.get("operations", []):
        source = _object_path(project_id, operation["kind"], operation["cas"])
        if not source.is_file():
            raise RuntimeError(f"journal object missing: {operation['ref']}")
        data = source.read_bytes()
        if _sha256_bytes(data) != operation["after_sha"]:
            raise RuntimeError(f"journal object checksum mismatch: {operation['ref']}")
        destination = Path(operation["destination"])
        current = destination.read_bytes() if destination.is_file() else None
        if current is None or _sha256_bytes(current) != operation["after_sha"]:
            _write_atomic_bytes(destination, data)


def _rollback_journal(project_id: str, record: dict) -> None:
    """Restore the journaled ``before`` state for every touched destination."""
    from video_director.project_history import _write_atomic_bytes

    for operation in reversed(list(record.get("operations", []))):
        destination = Path(operation["destination"])
        backup = operation.get("before_backup")
        if backup and Path(backup).is_file():
            _write_atomic_bytes(destination, Path(backup).read_bytes())
        elif operation.get("before_exists") is False:
            destination.unlink(missing_ok=True)


def _restore_report(version_id: str, manifest: dict) -> dict:
    """A restore never claims completeness the closure never had."""
    closure_status = manifest.get("closure_status")
    complete = closure_status == "COMPLETE"
    summary = manifest.get("closure_summary") or {}
    missing = list(summary.get("missing") or [])
    external = list(summary.get("external") or [])
    unresolved = list(summary.get("unresolved") or [])
    if complete:
        restore_status = "COMPLETE"
    elif missing:
        restore_status = "PARTIAL_MISSING_ASSETS"
    else:
        restore_status = "PARTIAL_EXTERNAL_DEPENDENCIES"
    return {
        "version_id": version_id,
        "film_revision": manifest.get("film_revision"),
        "restored_entries": len(manifest.get("entries") or []),
        "restore_status": restore_status,
        "complete": complete,
        "missing": missing,
        "external": external,
        "unresolved": unresolved,
    }


def _safe_slug(ref: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(ref or "").strip())[:80] or "ref"


def _migrate_v1_to_v2(project_id: str, descriptor: dict) -> dict:
    """Upgrade the JSON snapshot-chain layout to the Git DAG layout.

    The old ``snapshots/*.json`` manifests are imported as headless commits so
    history is preserved and remains restorable; the legacy directory is kept
    (never deleted) until the owner removes it.
    """
    from video_director.project_history import (
        HistoryError, _history_root, _sha256_bytes, _write_atomic_bytes,
    )
    from video_director import history_git_store as git_store

    root = _history_root(project_id)
    snapshots = root / "snapshots"
    git_dir = root / "git"
    work_tree = root.parent
    if not snapshots.is_dir():
        git_store.init_repository(git_dir, work_tree)
        migrated = dict(descriptor, format_version=2, migrated_from=1,
                        migrated_ns=time.time_ns())
        _write_atomic_bytes(root / "format.json",
                            json.dumps(migrated, ensure_ascii=False).encode("utf-8"))
        return migrated

    git_store.init_repository(git_dir, work_tree)
    imported = 0
    for path in sorted(snapshots.glob("*.json")):
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise HistoryError(f"legacy snapshot unreadable: {path.name}")
        tree_entries: dict[str, str] = {}
        for entry in manifest.get("entries", []):
            cas = root / "objects" / entry.get("sha256", "")
            if cas.is_file():
                blob = git_store.write_blob(git_dir, work_tree, cas.read_bytes())
                tree_entries[entry["ref"]] = blob
        tree_id = git_store.build_tree(git_dir, work_tree, tree_entries)
        manifest["film_sha256"] = manifest.get("film_sha256") or _sha256_bytes(b"")
        message = _message_from_manifest(manifest)
        commit_id = git_store.commit_tree(git_dir, work_tree, tree_id, message=message)
        git_store.update_ref(
            git_dir, work_tree,
            f"refs/heads/migrated/{path.stem}", commit_id,
        )
        imported += 1

    migrated = dict(descriptor, format_version=2, migrated_from=1,
                    migrated_ns=time.time_ns(), legacy_snapshots_preserved=True)
    _write_atomic_bytes(root / "format.json",
                        json.dumps(migrated, ensure_ascii=False).encode("utf-8"))
    migrated["imported_versions"] = imported
    return migrated