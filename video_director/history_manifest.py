"""Helpers shared by the project history store: head ref, message codec,
CAS reads, backups and the v1→v2 layout migration."""
from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path

ENTRY_TYPE_PROJECT_FILE = "project_file"
ENTRY_TYPE_ASSET_ID = "asset_id"


def migrate_format(project_id: str) -> dict:
    """Create, validate or migrate the history store format descriptor.

    A missing file initializes a fresh v2 store; an unparsable or symlinked
    file is a corruption signal that fails closed instead of being treated as
    "no history yet".  A v1 layout is migrated to the Git DAG in place while
    keeping the legacy snapshots directory untouched.
    """
    from video_director import history_git_store as git_store
    from video_director.project_history import (
        FORMAT_VERSION,
        HISTORY_DIRNAME,
        HistoryError,
        _format_path,
        _git_dir,
        _history_root,
        _read_regular_text,
        _safe_directory,
        _write_atomic_bytes,
    )

    path = _format_path(project_id)
    raw = _read_regular_text(path, missing_ok=True)
    if raw is not None:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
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
    _safe_directory(
        project_id, *HISTORY_DIRNAME.split("/"), "transactions", create=True)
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
    from video_director.project_history import (
        HEAD_REF,
        HistoryError,
        _git_dir,
        _project_root,
        _read_regular_text,
    )

    loose = _head_ref_path(project_id)
    try:
        raw = _read_regular_text(loose, missing_ok=True)
    except HistoryError:
        return None, "corrupt"
    if raw is None:
        packed = _git_dir(project_id) / "packed-refs"
        try:
            packed_text = _read_regular_text(
                packed, missing_ok=True, errors="replace")
        except HistoryError:
            return None, "corrupt"
        if packed_text is not None:
            for line in packed_text.splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1] == HEAD_REF:
                    return parts[0], "ok"
        return None, "missing"
    raw = raw.strip()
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
    """Read a CAS object and confirm its file name still matches its content.

    Delegates to the shared lstat-first reader, so a file symlink/reparse point
    at the object leaf fails closed instead of being followed.
    """
    from video_director.project_history import _read_cas_object

    return _read_cas_object(path, expected_cas)


def _backup_before_bytes(project_id: str, transaction_id: str, ref: str,
                         data: bytes | None) -> str | None:
    """Persist the pre-restore bytes so a rollback can restore them exactly."""
    if data is None:
        return None
    from video_director.project_history import (
        HISTORY_DIRNAME,
        HistoryError,
        _is_symlink,
        _safe_directory,
        _sha256_bytes,
        _write_atomic_bytes,
    )

    if not re.fullmatch(r"[0-9a-zA-Z._-]{1,128}", str(transaction_id or "")):
        raise RuntimeError("invalid transaction id for backup")
    digest = _sha256_bytes(data)
    try:
        directory = _safe_directory(
            project_id, *HISTORY_DIRNAME.split("/"), "backups", transaction_id,
            create=True)
    except HistoryError as exc:
        raise RuntimeError(str(exc)) from exc
    if directory is None:  # pragma: no cover - create=True never returns None
        raise RuntimeError("backup directory is missing")
    path = directory / f"{_safe_slug(ref)}.{digest}"
    if path.is_file() and not _is_symlink(path):
        return str(path)
    _write_atomic_bytes(path, data)
    return str(path)


def _validated_backup(project_id: str, record: dict, operation: dict) -> Path:
    """Return a backup path only when it is this transaction's and matches its digest."""
    from video_director.project_history import (
        HISTORY_DIRNAME,
        HistoryError,
        _is_linked_entry,
        _safe_directory,
        _sha256_bytes,
    )

    backup = operation.get("before_backup")
    if not isinstance(backup, str) or not backup:
        raise RuntimeError(f"journal backup path missing: {operation['ref']}")
    expected = operation.get("before_sha")
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise RuntimeError(f"journal before digest missing: {operation['ref']}")
    transaction_id = str(record.get("transaction_id") or "")
    if not re.fullmatch(r"[0-9a-zA-Z._-]{1,128}", transaction_id):
        raise RuntimeError("journal transaction id is invalid")
    try:
        directory = _safe_directory(
            project_id, *HISTORY_DIRNAME.split("/"), "backups", transaction_id,
            create=False)
    except HistoryError as exc:
        raise RuntimeError(str(exc)) from exc
    if directory is None:
        raise RuntimeError(
            f"journal backup directory missing: {operation['ref']}")
    path = Path(backup)
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise RuntimeError(f"journal backup path unreadable: {exc}") from exc
    if _is_linked_entry(metadata) or not stat.S_ISREG(metadata.st_mode):
        raise RuntimeError(
            f"journal backup is not a regular file: {operation['ref']}")
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise RuntimeError(f"journal backup path unreadable: {exc}") from exc
    if resolved.parent != directory.resolve() or path.name != resolved.name:
        raise RuntimeError(f"journal backup path outside this transaction: {operation['ref']}")
    if not resolved.is_file():
        raise RuntimeError(f"journal backup missing: {operation['ref']}")
    if _sha256_bytes(resolved.read_bytes()) != expected:
        raise RuntimeError(f"journal backup checksum mismatch: {operation['ref']}")
    return resolved


def _complete_journal(project_id: str, record: dict,
                      resolve_destination) -> None:
    """Re-apply every file of a journaled restore that may be missing.

    The destination is always re-derived from the project id and the validated
    relative reference; the journal's own path data is never trusted.
    """
    from video_director.project_history import (
        HistoryError,
        _object_path,
        _read_cas_object,
        _sha256_bytes,
        _write_atomic_bytes,
    )

    for operation in record.get("operations", []):
        source = _object_path(project_id, operation["kind"], operation["cas"])
        try:
            # The journal records the digest but not a distinct length, so the
            # shared reader enforces regular-file/no-link plus the SHA-256.
            data = _read_cas_object(source, operation["after_sha"])
        except HistoryError as exc:
            raise RuntimeError(
                f"journal object unreadable: {operation['ref']}: {exc}") from exc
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
                      resolve_destination) -> dict:
    """Restore the journaled ``before`` state for every touched destination.

    Every operation is attempted independently, in the exact reverse order of
    the journal: one blocked or unsafe path must not strand the other already
    safe files.  A file restored from a backup is re-hashed and a deletion is
    verified absent, so a partial external repair is detected instead of being
    reported as a successful rollback.  The caller keeps the journal unless
    every operation succeeded.
    """
    successes: list[str] = []
    failures: list[dict] = []
    for operation in reversed(list(record.get("operations", []))):
        ref = str(operation.get("ref") or "")
        try:
            _rollback_operation(project_id, record, operation, resolve_destination)
        except Exception as exc:  # noqa: BLE001 - isolate each operation
            failures.append({"ref": ref, "error": f"{type(exc).__name__}: {exc}"})
        else:
            successes.append(ref)
    return {
        "result": "ROLLED_BACK" if not failures else "ROLLBACK_INCOMPLETE",
        "successes": successes,
        "failures": failures,
        "failed_refs": [failure["ref"] for failure in failures],
    }


def _rollback_operation(project_id: str, record: dict, operation: dict,
                        resolve_destination) -> None:
    """Restore one destination and prove the recorded before-state holds."""
    from video_director.project_history import _sha256_bytes, _write_atomic_bytes

    ref = operation["ref"]
    destination = resolve_destination(ref)
    if operation.get("before_exists") is False:
        destination.unlink(missing_ok=True)
        try:
            destination.lstat()
        except FileNotFoundError:
            return
        raise RuntimeError(f"回滚后文件仍然存在：{ref}")
    backup = _validated_backup(project_id, record, operation)
    data = backup.read_bytes()
    expected = operation["before_sha"]
    if _sha256_bytes(data) != expected:
        raise RuntimeError(f"回滚备份校验失败：{ref}")
    _write_atomic_bytes(destination, data)
    try:
        restored = destination.read_bytes() if destination.is_file() else None
    except OSError as exc:
        raise RuntimeError(f"回滚后文件不可读：{ref}: {exc}") from exc
    if restored is None or _sha256_bytes(restored) != expected:
        raise RuntimeError(f"回滚后文件校验失败：{ref}")


def _restore_report(version_id: str, manifest: dict) -> dict:
    """A restore never claims completeness the closure never had.

    UNKNOWN, INVALID and UNRESOLVED nodes are reported separately from
    EXTERNAL references: none of them may be presented as a complete or an
    externally-satisfied restore.
    """
    closure_status = manifest.get("closure_status")
    complete = closure_status == "COMPLETE"
    summary = manifest.get("closure_summary") or {}
    missing = list(summary.get("missing") or [])
    external = list(summary.get("external") or [])
    unresolved = list(summary.get("unresolved") or [])
    invalid = list(summary.get("invalid") or [])
    unknown = list(summary.get("unknown") or [])
    if complete:
        restore_status = "COMPLETE"
    elif closure_status == "MISSING_FILM":
        # A version saved without its film.html is never reported as an
        # external-dependency partial: the authoritative document is missing.
        restore_status = "MISSING_FILM"
    elif missing or closure_status == "MISSING_ASSETS":
        restore_status = "PARTIAL_MISSING_ASSETS"
    elif invalid or closure_status == "INVALID_ASSETS":
        restore_status = "PARTIAL_INVALID_ASSETS"
    elif unknown or closure_status == "UNKNOWN_ASSETS":
        restore_status = "PARTIAL_UNKNOWN_ASSETS"
    elif unresolved or closure_status == "UNRESOLVED_ASSETS":
        restore_status = "PARTIAL_UNRESOLVED_DEPENDENCIES"
    else:
        restore_status = "PARTIAL_EXTERNAL_DEPENDENCIES"
    entries = [
        entry for entry in (manifest.get("entries") or [])
        if isinstance(entry, dict)
    ]
    asset_entries = sum(
        1 for entry in entries
        if entry.get("entry_type") == ENTRY_TYPE_ASSET_ID
    )
    return {
        "version_id": version_id,
        "film_revision": manifest.get("film_revision"),
        "restored_entries": len(entries) - asset_entries,
        "asset_entries": asset_entries,
        "restore_status": restore_status,
        "complete": complete,
        "missing": missing,
        "external": external,
        "unresolved": unresolved,
        "invalid": invalid,
        "unknown": unknown,
    }


def _cleanup_backups(project_id: str, transaction_id: str) -> None:
    """Delete one transaction's before-copy directory after a terminal state.

    The copies exist only to undo this transaction, so once COMMITTED or
    ROLLED_BACK is durable they are dead weight.  The transaction directory is
    resolved through the shared safe-directory walk, so a symlink, junction or
    reparse point anywhere from the project root down leaves the whole tree
    untouched and nothing is created or read through the link.  Nothing is
    removed recursively, so a planted reparse point cannot redirect deletion
    outside the project.
    """
    from video_director.project_history import (
        HISTORY_DIRNAME,
        HistoryError,
        _safe_directory,
    )

    if not re.fullmatch(r"[0-9a-zA-Z._-]{1,128}", str(transaction_id or "")):
        return
    try:
        directory = _safe_directory(
            project_id, *HISTORY_DIRNAME.split("/"), "backups", transaction_id,
            create=False)
    except HistoryError:
        return
    if directory is None:
        return
    try:
        resolved = directory.resolve()
        if resolved.parent != directory.parent.resolve() or resolved.name != transaction_id:
            return
        entries = list(os.scandir(resolved))
    except OSError:
        return
    for entry in entries:
        try:
            if not entry.is_file(follow_symlinks=False):
                return
        except OSError:
            return
    try:
        for entry in entries:
            os.unlink(entry.path)
        os.rmdir(resolved)
    except OSError:
        return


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
    from video_director import history_git_store as git_store
    from video_director.project_history import (
        FORMAT_VERSION as _FORMAT_VERSION,
    )
    from video_director.project_history import (
        HEAD_REF,
        HISTORY_DIRNAME,
        VERSION_REF_PREFIX,
        HistoryError,
        _git_dir,
        _history_root,
        _object_path,
        _parse_pointer,
        _pointer_bytes,
        _project_root,
        _read_cas_object,
        _read_regular_text,
        _safe_directory,
        _write_atomic_bytes,
    )

    root = _history_root(project_id)
    git_dir = _git_dir(project_id)
    work_tree = _project_root(project_id)
    if not (git_dir / "HEAD").is_file():
        git_store.init_repository(git_dir, work_tree)
    snapshots = _safe_directory(
        project_id, *HISTORY_DIRNAME.split("/"), "snapshots", create=False)

    def validated_entries(manifest: dict, version_id: str) -> dict[str, dict]:
        """Validate one legacy manifest's entries against the legacy CAS.

        Returns ``ref -> {kind, sha256, size_bytes, cas, source}``.  Every
        digest, object presence, content hash and size is checked here, so the
        same rules apply to a fresh import and to a resumed mapping's target.
        """
        entries = manifest.get("entries")
        if not isinstance(entries, list):
            raise HistoryError(f"legacy snapshot has no entry list: {version_id}")
        validated: dict[str, dict] = {}
        for entry in entries:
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
            if ref in validated:
                raise HistoryError(
                    f"legacy snapshot repeats a reference: {version_id}: {ref}")
            object_path = _object_path(project_id, kind, digest)
            try:
                # The legacy manifest records size_bytes, so the shared reader
                # enforces regular-file/no-link, the recorded length and the
                # content digest in one place.
                data = _read_cas_object(object_path, digest, entry.get("size_bytes"))
            except HistoryError as exc:
                raise HistoryError(
                    f"legacy CAS object invalid: {version_id}: {ref}: {exc}") from exc
            validated[ref] = {
                "ref": ref,
                "kind": kind,
                "sha256": digest,
                "size_bytes": len(data),
                "cas": digest,
                "source": entry.get("source", "closure"),
            }
        return validated

    def validate_resumed_commit(old_id: str, commit_id: str) -> None:
        """Prove a journal-mapped commit really is this old version's import.

        A pre-existing Git object is not evidence: the object must be a commit,
        its manifest must name the old version, its parent chain must match the
        old manifest's parent mapping, its tree must contain exactly the old
        references, every tree blob must be the matching CAS pointer, and every
        CAS object must still verify.  Anything else fails the migration closed
        instead of switching ``format.json``.
        """
        old_manifest = manifests[old_id]
        kind_probe = git_store.run_git(
            git_dir, work_tree, "cat-file", "-t", commit_id, check=False)
        if kind_probe.returncode != 0:
            raise HistoryError(f"migrated commit is missing: {old_id}")
        if kind_probe.stdout.decode("utf-8", "replace").strip() != "commit":
            raise HistoryError(f"migration mapping target is not a commit: {old_id}")
        migrated_manifest = _manifest_from_message(
            git_store.commit_message(git_dir, work_tree, commit_id))
        if migrated_manifest is None:
            raise HistoryError(f"migrated commit has no version manifest: {old_id}")
        if str(migrated_manifest.get("migrated_from_version") or "") != old_id:
            raise HistoryError(
                f"migrated commit belongs to another legacy version: {old_id}")

        parent_old = old_manifest.get("parent")
        expected_parent = mapping.get(parent_old) if parent_old else None
        if parent_old and expected_parent is None:
            raise HistoryError(f"legacy snapshot parent was not migrated: {old_id}")
        actual_parents = git_store.commit_parents(git_dir, work_tree, commit_id)
        expected_parents = [expected_parent] if expected_parent else []
        if actual_parents != expected_parents:
            raise HistoryError(f"migrated commit parent chain mismatch: {old_id}")
        if (migrated_manifest.get("parent") or None) != expected_parent:
            raise HistoryError(f"migrated commit manifest parent mismatch: {old_id}")

        expected = validated_entries(old_manifest, old_id)
        try:
            tree_id = _require_tree(git_dir, work_tree, commit_id)
        except RuntimeError as exc:
            raise HistoryError(f"migrated commit tree missing: {old_id}") from exc
        tree_files = git_store.list_tree_files(git_dir, work_tree, tree_id)
        if set(tree_files) != set(expected):
            raise HistoryError(f"migrated commit tree does not match its manifest: {old_id}")
        message_entries = {
            str(entry.get("ref") or ""): entry
            for entry in (migrated_manifest.get("entries") or [])
            if isinstance(entry, dict)
        }
        if set(message_entries) != set(expected):
            raise HistoryError(f"migrated commit manifest entries mismatch: {old_id}")
        for ref, entry in expected.items():
            record = message_entries[ref]
            if (str(record.get("cas") or "") != entry["cas"]
                    or str(record.get("sha256") or "") != entry["sha256"]
                    or record.get("kind") != entry["kind"]
                    or record.get("size_bytes") != entry["size_bytes"]):
                raise HistoryError(
                    f"migrated commit manifest entry mismatch: {old_id}: {ref}")
            pointer = _parse_pointer(
                git_store.read_blob(git_dir, work_tree, tree_files[ref]))
            if (pointer["kind"] != entry["kind"]
                    or pointer["sha256"] != entry["sha256"]
                    or pointer["size_bytes"] != entry["size_bytes"]):
                raise HistoryError(
                    f"migrated commit CAS pointer mismatch: {old_id}: {ref}")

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

    if snapshots is None:
        # Nothing to import (a v2 database downgraded to a v1 descriptor, or a
        # v1 descriptor created before the first save).  Existing refs stay.
        return switch_format(0, {})

    # --- read and validate every legacy snapshot before writing anything. ----
    manifests: dict[str, dict] = {}
    for path in sorted(snapshots.glob("*.json")):
        try:
            manifest = json.loads(_read_regular_text(path))
        except json.JSONDecodeError as exc:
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
    # The journal is trusted only after structural validation: an unknown old
    # version, an illegal commit id or a malformed journal fails the migration
    # closed instead of being silently dropped or misapplied.
    migration_path = root / "migration.json"
    mapping: dict[str, str] = {}
    raw_migration = _read_regular_text(migration_path, missing_ok=True)
    if raw_migration is not None:
        try:
            saved = json.loads(raw_migration)
        except json.JSONDecodeError as exc:
            raise HistoryError(f"history migration journal unreadable: {exc}") from exc
        if not isinstance(saved, dict) or saved.get("source_format") != 1:
            raise HistoryError("history migration journal has an unsupported format")
        if not isinstance(saved.get("mapping"), dict):
            raise HistoryError("history migration journal has no mapping object")
        for old_id, commit_id in saved["mapping"].items():
            if old_id not in manifests:
                raise HistoryError(
                    f"history migration journal references an unknown legacy version: {old_id}")
            if (not isinstance(commit_id, str)
                    or not re.fullmatch(r"[0-9a-f]{40}", commit_id)):
                raise HistoryError(
                    f"history migration journal has an invalid commit id: {old_id}")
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
            # Resume: prove the recorded commit really is this version's import.
            validate_resumed_commit(version_id, mapping[version_id])
            continue

        validated = validated_entries(manifest, version_id)
        tree_entries: dict[str, str] = {}
        recorded: list[dict] = []
        for ref, entry in validated.items():
            blob = git_store.write_blob(
                git_dir, work_tree,
                _pointer_bytes(entry["kind"], entry["sha256"], entry["size_bytes"]))
            tree_entries[ref] = blob
            recorded.append(entry)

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
    # A present head pointer must name a version; only a *missing* head.json may
    # fall back to the graph, and only when that graph has exactly one tip.
    head_old: str | None = None
    head_path = root / "head.json"
    raw_head = _read_regular_text(head_path, missing_ok=True)
    if raw_head is not None:
        try:
            head_data = json.loads(raw_head)
        except json.JSONDecodeError as exc:
            raise HistoryError(f"legacy head unreadable: {exc}") from exc
        if not isinstance(head_data, dict) or not head_data.get("version_id"):
            raise HistoryError("legacy head exists but does not name a version")
        head_old = str(head_data["version_id"])
    if head_old is None and order:
        children = {manifests[vid].get("parent") for vid in manifests}
        tips = sorted(vid for vid in manifests if vid not in children)
        if len(tips) != 1:
            raise HistoryError(
                "legacy history has no head.json and the version graph has "
                f"{len(tips)} tips ({', '.join(tips)}); refusing to guess HEAD")
        head_old = tips[0]
    if head_old is not None:
        if head_old not in mapping:
            raise HistoryError(f"legacy head references an unknown version: {head_old}")
        git_store.update_ref(git_dir, work_tree, HEAD_REF, mapping[head_old])

    return switch_format(len(mapping), mapping)