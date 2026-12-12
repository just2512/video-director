"""Helpers shared by the project history store: head ref, message codec,
CAS reads, backups and the v1→v2 layout migration."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path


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

    return _git_dir(project_id).joinpath(*HEAD_REF.split("/"))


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

    if not re.fullmatch(r"[0-9a-zA-Z._-]{1,128}", str(transaction_id or "")):
        raise RuntimeError("invalid transaction id for backup")
    digest = _sha256_bytes(data)
    directory = _history_root(project_id) / "backups" / transaction_id
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{_safe_slug(ref)}.{digest}"
    if path.is_file() and not _is_symlink(path):
        return str(path)
    _write_atomic_bytes(path, data)
    return str(path)


def _validated_backup(project_id: str, record: dict, operation: dict) -> Path:
    """Return a backup path only when it is this transaction's and matches its digest."""
    from video_director.project_history import _history_root, _is_symlink, _sha256_bytes

    backup = operation.get("before_backup")
    if not isinstance(backup, str) or not backup:
        raise RuntimeError(f"journal backup path missing: {operation['ref']}")
    transaction_id = str(record.get("transaction_id") or "")
    if not re.fullmatch(r"[0-9a-zA-Z._-]{1,128}", transaction_id):
        raise RuntimeError("journal transaction id is invalid")
    directory = (_history_root(project_id) / "backups" / transaction_id).resolve()
    path = Path(backup)
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise RuntimeError(f"journal backup path unreadable: {exc}") from exc
    if resolved.parent != directory or path.name != resolved.name:
        raise RuntimeError(f"journal backup path outside this transaction: {operation['ref']}")
    if not resolved.is_file() or _is_symlink(resolved):
        raise RuntimeError(f"journal backup missing: {operation['ref']}")
    expected = operation.get("before_sha")
    if expected is not None and _sha256_bytes(resolved.read_bytes()) != expected:
        raise RuntimeError(f"journal backup checksum mismatch: {operation['ref']}")
    return resolved


def _complete_journal(project_id: str, record: dict,
                      resolve_destination) -> None:
    """Re-apply every file of a journaled restore that may be missing.

    The destination is always re-derived from the project id and the validated
    relative reference; the journal's own path data is never trusted.
    """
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
        destination = resolve_destination(operation["ref"])
        current = destination.read_bytes() if destination.is_file() else None
        if current is None or _sha256_bytes(current) != operation["after_sha"]:
            _write_atomic_bytes(destination, data)
    # Final pass: every destination must now hold exactly the recorded bytes.
    for operation in record.get("operations", []):
        destination = resolve_destination(operation["ref"])
        if (not destination.is_file()
                or _sha256_bytes(destination.read_bytes()) != operation["after_sha"]):
            raise RuntimeError(f"journal completion failed verification: {operation['ref']}")


def _rollback_journal(project_id: str, record: dict,
                      resolve_destination) -> None:
    """Restore the journaled ``before`` state for every touched destination."""
    from video_director.project_history import _write_atomic_bytes

    for operation in reversed(list(record.get("operations", []))):
        destination = resolve_destination(operation["ref"])
        if operation.get("before_exists") is False:
            destination.unlink(missing_ok=True)
            continue
        backup = _validated_backup(project_id, record, operation)
        _write_atomic_bytes(destination, backup.read_bytes())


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
    elif closure_status == "MISSING_FILM":
        # A version saved without its film.html is never reported as an
        # external-dependency partial: the authoritative document is missing.
        restore_status = "MISSING_FILM"
    elif missing or closure_status == "MISSING_ASSETS":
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

    The v1 layout keeps one manifest per version under ``snapshots/<id>.json``
    and content-addressed bytes under ``objects/<sha>`` (small objects) or
    ``objects/media/<sha>`` (media).  ``head.json`` names the current version
    and every manifest names its ``parent``.

    Migration is lossless and fail-closed:

    * the *old* ``version_id`` (a v1 id, never a commit) is mapped to the new
      commit id, and that mapping is persisted in ``migration.json`` so an
      interrupted migration resumes instead of re-importing;
    * every entry is validated (kind, digest syntax, object presence, content
      digest, size) and every parent must resolve before a commit is created;
    * the parent chain and HEAD are rebuilt from the old topology;
    * ``git fsck`` must pass before ``format.json`` is switched to v2, so a
      partially written DAG can never be declared migrated;
    * the legacy ``snapshots/`` and ``objects/`` files are never deleted.
    """
    from video_director.project_history import (
        FORMAT_VERSION as _FORMAT_VERSION,
        HEAD_REF,
        HistoryError,
        VERSION_REF_PREFIX,
        _history_root,
        _object_path,
        _pointer_bytes,
        _project_root,
        _sha256_bytes,
        _write_atomic_bytes,
    )
    from video_director import history_git_store as git_store

    root = _history_root(project_id)
    snapshots = root / "snapshots"
    git_dir = root / "git"
    work_tree = _project_root(project_id)
    if not (git_dir / "HEAD").is_file():
        git_store.init_repository(git_dir, work_tree)

    def switch_format(imported: int, mapping: dict[str, str]) -> dict:
        problems = [
            line for line in git_store.fsck(git_dir, work_tree)
            if "dangling" not in line and "notice:" not in line
        ]
        if problems:
            raise HistoryError(
                "history migration produced an invalid Git database: "
                + "; ".join(problems[:5]))
        migrated = dict(descriptor, format_version=_FORMAT_VERSION,
                        migrated_from=1, migrated_ns=time.time_ns(),
                        legacy_snapshots_preserved=True,
                        imported_versions=imported,
                        version_id_map=mapping)
        # Atomic switch: until this write succeeds the store stays v1 and the
        # next start resumes from migration.json.
        _write_atomic_bytes(root / "format.json",
                            json.dumps(migrated, ensure_ascii=False).encode("utf-8"))
        return migrated

    if not snapshots.is_dir():
        # Nothing to import (a v2 database downgraded to a v1 descriptor, or a
        # v1 descriptor created before the first save).  Existing refs stay.
        return switch_format(0, {})

    # --- read and validate every legacy snapshot before writing anything. ----
    manifests: dict[str, dict] = {}
    for path in sorted(snapshots.glob("*.json")):
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise HistoryError(f"legacy snapshot unreadable: {path.name}: {exc}") from exc
        if not isinstance(manifest, dict):
            raise HistoryError(f"legacy snapshot is not an object: {path.name}")
        version_id = str(manifest.get("version_id") or path.stem)
        if version_id != path.stem:
            raise HistoryError(f"legacy snapshot id does not match its file: {path.name}")
        entries = manifest.get("entries")
        if not isinstance(entries, list):
            raise HistoryError(f"legacy snapshot has no entry list: {path.name}")
        manifests[version_id] = manifest

    # Parent order: emit a version only after its parent, fail on a cycle or an
    # unknown parent.
    order: list[str] = []
    emitted: set[str] = set()
    pending_ids = list(manifests)
    while pending_ids:
        progressed = False
        for version_id in list(pending_ids):
            parent = manifests[version_id].get("parent")
            if parent is None or parent in emitted:
                if parent is not None and parent not in manifests:
                    raise HistoryError(
                        f"legacy snapshot references an unknown parent: {version_id}")
                order.append(version_id)
                emitted.add(version_id)
                pending_ids.remove(version_id)
                progressed = True
        if not progressed:
            raise HistoryError("legacy snapshot parent chain contains a cycle")

    # --- resumable import: reuse commits recorded by an interrupted attempt. --
    migration_path = root / "migration.json"
    mapping: dict[str, str] = {}
    if migration_path.is_file():
        try:
            saved = json.loads(migration_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise HistoryError(f"history migration journal unreadable: {exc}") from exc
        if isinstance(saved, dict) and saved.get("source_format") == 1:
            raw_mapping = saved.get("mapping")
            if isinstance(raw_mapping, dict):
                for old_id, commit_id in raw_mapping.items():
                    if old_id in manifests and isinstance(commit_id, str):
                        mapping[old_id] = commit_id

    def save_migration_journal() -> None:
        payload = {"source_format": 1, "mapping": mapping, "updated_ns": time.time_ns()}
        _write_atomic_bytes(migration_path,
                            json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    for version_id in order:
        manifest = manifests[version_id]
        parent_old = manifest.get("parent")
        parent_commit = mapping.get(parent_old) if parent_old else None
        if version_id in mapping:
            # Already committed by a previous attempt; confirm it still exists.
            existing = mapping[version_id]
            probe = git_store.run_git(
                git_dir, work_tree, "cat-file", "-e", existing, check=False)
            if probe.returncode != 0:
                mapping.pop(version_id, None)
            else:
                if parent_old and parent_commit is None:
                    raise HistoryError(
                        f"legacy snapshot parent was not migrated: {version_id}")
                continue

        tree_entries: dict[str, str] = {}
        recorded: list[dict] = []
        for entry in manifest.get("entries") or []:
            if not isinstance(entry, dict):
                raise HistoryError(f"legacy snapshot entry is not an object: {version_id}")
            ref = str(entry.get("ref") or "")
            kind = entry.get("kind")
            digest = str(entry.get("sha256") or "")
            if not ref or kind not in ("object", "media"):
                raise HistoryError(
                    f"legacy snapshot entry has no valid ref/kind: {version_id}: {ref!r}")
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise HistoryError(
                    f"legacy snapshot entry has an invalid digest: {version_id}: {ref}")
            object_path = _object_path(project_id, kind, digest)
            if not object_path.is_file() or object_path.is_symlink():
                raise HistoryError(
                    f"legacy CAS object missing: {version_id}: {ref}")
            data = object_path.read_bytes()
            if _sha256_bytes(data) != digest:
                raise HistoryError(
                    f"legacy CAS object failed verification: {version_id}: {ref}")
            expected_size = entry.get("size_bytes")
            if expected_size is not None and expected_size != len(data):
                raise HistoryError(
                    f"legacy CAS object size mismatch: {version_id}: {ref}")
            blob = git_store.write_blob(
                git_dir, work_tree, _pointer_bytes(kind, digest, len(data)))
            tree_entries[ref] = blob
            recorded.append({
                "ref": ref,
                "kind": kind,
                "sha256": digest,
                "size_bytes": len(data),
                "cas": digest,
                "source": entry.get("source", "closure"),
            })

        tree_id = git_store.build_tree(git_dir, work_tree, tree_entries)
        message_manifest = {
            "parent": parent_commit,
            "parents": [parent_commit] if parent_commit else [],
            "film_revision": manifest.get("film_revision"),
            "film_sha256": manifest.get("film_sha256"),
            "label": manifest.get("label"),
            "created_ns": manifest.get("created_ns"),
            "entries": sorted(recorded, key=lambda item: item["ref"]),
            "total_bytes": manifest.get("total_bytes"),
            "closure_status": manifest.get("closure_status"),
            "closure_summary": manifest.get("closure_summary") or {},
            "migrated_from_version": version_id,
        }
        commit_id = git_store.commit_tree(
            git_dir, work_tree, tree_id,
            message=_message_from_manifest(message_manifest),
            parents=[parent_commit] if parent_commit else [],
        )
        git_store.update_ref(
            git_dir, work_tree, f"{VERSION_REF_PREFIX}/{commit_id}", commit_id)
        mapping[version_id] = commit_id
        save_migration_journal()

    # --- rebuild HEAD from the old head pointer (or the unique tip). ---------
    head_old: str | None = None
    head_path = root / "head.json"
    if head_path.is_file():
        try:
            head_data = json.loads(head_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise HistoryError(f"legacy head unreadable: {exc}") from exc
        if isinstance(head_data, dict):
            head_old = str(head_data.get("version_id") or "") or None
    if head_old is None and order:
        children = {manifests[vid].get("parent") for vid in manifests}
        tips = [vid for vid in order if vid not in children]
        if len(tips) != 1:
            tips.sort(key=lambda vid: (manifests[vid].get("created_ns") or 0, vid))
        head_old = tips[-1] if tips else None
    if head_old is not None:
        if head_old not in mapping:
            raise HistoryError(f"legacy head references an unknown version: {head_old}")
        git_store.update_ref(git_dir, work_tree, HEAD_REF, mapping[head_old])

    return switch_format(len(mapping), mapping)