"""Crash-safe transaction journal for project version restore (B2, §5.4).

The journal is a directory of append-only records under
``.video-director/history/transactions``.  A restore first *commits* its
intended file set (before/after SHA-256 for every reference, plus the backup
object holding the previous bytes), then writes files, then moves HEAD, then
marks completion.

The journal never stores an absolute destination path.  Every operation keeps
only the *project-relative reference* it was saved under; the restore target is
re-derived from the project id and that reference on every apply, and the
reference is syntax-validated here before it is accepted.  A journal that
cannot be read or interpreted fails closed: it is never silently skipped, so a
save or restore can not run on top of an unknown half-applied transaction.

Because everything is persisted before the first project byte changes, a
process that is killed, a closed laptop or a ``git`` crash cannot lose the
information needed to resume or roll back.
"""
from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any

_SAFE_ID = re.compile(r"^[0-9a-zA-Z._-]{1,128}$")
_DRIVE_OR_URI = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


class TransactionError(RuntimeError):
    """The transaction journal could not be prepared or interpreted."""


def validate_ref(ref: Any) -> str:
    """Validate a saved project-relative reference; reject anything unsafe.

    Rejects empty refs, backslashes, drive letters / URI schemes, UNC and
    POSIX-absolute paths, and any ``.``/``..``/empty path segment.  A symlink
    escape can only be detected against the real project root, so callers still
    resolve the final destination through the FilmDocument media contract.
    """
    raw = str(ref if ref is not None else "").strip()
    if not raw or raw != str(ref):
        raise TransactionError("journal reference is empty or has stray whitespace")
    if "\x00" in raw or "\\" in raw or ":" in raw:
        # ``:`` is rejected outright: on Windows ``name:stream`` addresses an
        # NTFS alternate data stream instead of a normal project file.
        raise TransactionError(f"journal reference contains a forbidden character: {raw!r}")
    if raw.startswith(("/", "//")) or _DRIVE_OR_URI.match(raw):
        raise TransactionError(f"journal reference is absolute: {raw!r}")
    parts = raw.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise TransactionError(f"journal reference contains a traversal segment: {raw!r}")
    if os.name == "nt" and any(part != part.rstrip(" .") for part in parts):
        # Windows silently strips trailing dots/spaces when it opens a name, so
        # ``.video-director/history./format.json`` would reach the real history
        # metadata and ``scenes./a.html`` would reach ``scenes``.  Reject the
        # alias instead of validating one name and writing another.
        raise TransactionError(
            f"journal reference has a Windows-aliased segment: {raw!r}")
    return raw


def validate_ref_set(refs: Any, *, case_insensitive: bool | None = None) -> list[str]:
    """Validate a complete journal reference set and return the validated refs.

    Beyond per-ref syntax (:func:`validate_ref`), a set must not repeat a
    reference and must not contain a parent/child pair (``media`` together with
    ``media/clip.mp4``): one restore write would otherwise turn the other ref
    into an impossible destination mid-transaction.

    Windows compares case-insensitively because its filesystem does, so
    ``Media`` and ``media/clip.mp4`` conflict there; POSIX stays case-sensitive.
    ``case_insensitive`` is a test seam; the default follows the platform.
    """
    if isinstance(refs, (str, bytes)) or not hasattr(refs, "__iter__"):
        raise TransactionError("journal reference set must be a list of references")
    items = [validate_ref(ref) for ref in refs]
    compare_ci = (os.name == "nt") if case_insensitive is None else case_insensitive
    seen: dict[str, str] = {}
    for raw in items:
        key = raw.casefold() if compare_ci else raw
        if key in seen:
            raise TransactionError(
                f"journal repeats a reference: {seen[key]!r} and {raw!r}")
        seen[key] = raw
    for raw in items:
        key = raw.casefold() if compare_ci else raw
        parts = key.split("/")
        for index in range(1, len(parts)):
            prefix = "/".join(parts[:index])
            if prefix in seen:
                raise TransactionError(
                    "journal references conflict as parent and child: "
                    f"{seen[prefix]!r} and {raw!r}")
    return items


def _transactions_root(project_id: str) -> Path:
    from video_director.project_history import (
        HISTORY_DIRNAME,
        HistoryError,
        _safe_directory,
    )

    try:
        root = _safe_directory(
            project_id, *HISTORY_DIRNAME.split("/"), "transactions", create=True)
    except HistoryError as exc:
        raise TransactionError(str(exc)) from exc
    if root is None:  # pragma: no cover - create=True never returns None
        raise TransactionError("transaction directory is missing")
    return root


def _check_journal_file(path: Path) -> None:
    """Reject a journal entry that is a link/reparse point or not a file."""
    from video_director.project_history import _is_linked_entry

    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise TransactionError(
            f"transaction journal unreadable: {path.name}: {exc}") from exc
    if _is_linked_entry(metadata) or not stat.S_ISREG(metadata.st_mode):
        raise TransactionError(
            f"transaction journal is not a regular file: {path.name}")


def _transaction_path(project_id: str, transaction_id: str) -> Path:
    if not _SAFE_ID.match(transaction_id):
        raise TransactionError(f"invalid transaction id: {transaction_id}")
    path = _transactions_root(project_id) / f"{transaction_id}.json"
    _check_journal_file(path)
    return path


def _write_atomic(path: Path, data: bytes) -> None:
    from video_director.project_history import _write_atomic_bytes

    _write_atomic_bytes(path, data)


def _validate_operations(operations: Any) -> list[dict[str, Any]]:
    if not isinstance(operations, list):
        raise TransactionError("transaction operations must be a list")
    validated: list[dict[str, Any]] = []
    for operation in operations:
        if not isinstance(operation, dict):
            raise TransactionError("transaction operation must be an object")
        ref = validate_ref(operation.get("ref"))
        kind = operation.get("kind")
        if kind not in ("object", "media"):
            raise TransactionError(f"transaction operation has an invalid kind: {ref}")
        cas = operation.get("cas")
        after_sha = operation.get("after_sha")
        if not _HEX64.match(str(cas or "")) or not _HEX64.match(str(after_sha or "")):
            raise TransactionError(f"transaction operation has an invalid digest: {ref}")
        before_exists = operation.get("before_exists")
        if not isinstance(before_exists, bool):
            raise TransactionError(f"transaction operation misses before_exists: {ref}")
        before_sha = operation.get("before_sha")
        before_backup = operation.get("before_backup")
        if before_exists:
            # An existing file must carry its exact previous digest and the
            # backup holding those bytes; either one alone could bypass the
            # rollback checksum.
            if not _HEX64.match(str(before_sha or "")):
                raise TransactionError(
                    f"transaction operation misses a valid before digest: {ref}")
            if not isinstance(before_backup, str) or not before_backup.strip():
                raise TransactionError(
                    f"transaction operation misses a backup for an existing file: {ref}")
        else:
            # A file that did not exist can neither have a digest nor a backup.
            if before_sha is not None:
                raise TransactionError(
                    f"transaction operation declares a before digest for a new file: {ref}")
            if before_backup not in (None, ""):
                raise TransactionError(
                    f"transaction operation references a backup for a new file: {ref}")
            before_sha = None
            before_backup = None
        validated.append({
            "ref": ref,
            "kind": kind,
            "cas": str(cas),
            "after_sha": str(after_sha),
            "before_sha": str(before_sha) if before_sha is not None else None,
            "before_exists": before_exists,
            "before_backup": before_backup if before_backup else None,
        })
    # A crafted journal must not bypass the set-level checks either: both
    # ``begin`` and every read route through this validator.
    validate_ref_set([operation["ref"] for operation in validated])
    return validated


def _validate_record(record: Any) -> dict[str, Any]:
    """Interpret a journal record, raising on anything unrecognized."""
    if not isinstance(record, dict):
        raise TransactionError("transaction journal is not an object")
    transaction_id = record.get("transaction_id")
    if not isinstance(transaction_id, str) or not _SAFE_ID.match(transaction_id):
        raise TransactionError("transaction journal has an invalid transaction_id")
    state = record.get("state")
    if state not in {"PENDING", "IN_PROGRESS", "COMMITTED", "ROLLED_BACK"}:
        raise TransactionError("transaction journal has an invalid state")
    version_id = record.get("version_id")
    if not isinstance(version_id, str) or not version_id:
        raise TransactionError("transaction journal has an invalid version_id")
    record = dict(record)
    record["state"] = state
    record["operations"] = _validate_operations(record.get("operations"))
    return record


def begin(project_id: str, transaction_id: str, *, version_id: str,
          operations: list[dict[str, Any]]) -> Path:
    """Persist the full intent of a restore before any file is touched.

    ``operations`` entries carry ``ref`` (a validated project-relative
    reference), ``before_sha`` (or ``None``), ``before_exists``, ``after_sha``
    and ``cas``.  No absolute destination is stored.
    """
    checked = _validate_operations(operations)
    record = {
        "transaction_id": transaction_id,
        "version_id": version_id,
        "state": "PENDING",
        "created_ns": time.time_ns(),
        "operations": checked,
    }
    path = _transaction_path(project_id, transaction_id)
    if path.exists():
        # Idempotent: a prior interrupted attempt already recorded the plan.
        existing = read(project_id, transaction_id)
        if existing.get("version_id") != version_id:
            raise TransactionError("transaction id already used by another version")
        return path
    _write_atomic(path, json.dumps(record, ensure_ascii=False, indent=1).encode("utf-8"))
    return path


def read(project_id: str, transaction_id: str) -> dict[str, Any]:
    path = _transaction_path(project_id, transaction_id)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise TransactionError(f"transaction not found: {transaction_id}") from None
    except (OSError, UnicodeError) as exc:
        raise TransactionError(f"transaction journal unreadable: {exc}") from exc
    try:
        record = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TransactionError(f"transaction journal corrupt: {exc}") from exc
    return _validate_record(record)


def _load_records(project_id: str) -> list[dict[str, Any]]:
    """Read every journal record; an unreadable one fails the whole store closed.

    Any ``.json`` file in the transactions directory that cannot be recognized
    as a valid journal is fatal.  Silently skipping it would let save/restore run
    on top of a damaged transaction that is never noticed; the file is retained
    for the owner, never deleted or renamed.
    """
    root = _transactions_root(project_id)
    records: list[dict[str, Any]] = []
    for path in sorted(root.glob("*.json")):
        if not _SAFE_ID.match(path.stem):
            raise TransactionError(
                f"transaction journal has an unrecognized file name: {path.name}")
        _check_journal_file(path)
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise TransactionError(
                f"transaction journal unreadable: {path.name}: {exc}") from exc
        try:
            record = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TransactionError(
                f"transaction journal corrupt: {path.name}: {exc}") from exc
        record = _validate_record(record)
        if record["transaction_id"] != path.stem:
            raise TransactionError(
                f"transaction journal id does not match its file name: {path.name}")
        records.append(record)
    return records


def list_pending(project_id: str) -> list[dict[str, Any]]:
    return [record for record in _load_records(project_id)
            if record["state"] in {"PENDING", "IN_PROGRESS"}]


def list_records(project_id: str) -> list[dict[str, Any]]:
    """Every journal record, including terminal ones awaiting cleanup."""
    return _load_records(project_id)


def mark_state(project_id: str, transaction_id: str, state: str) -> None:
    if state not in {"PENDING", "IN_PROGRESS", "COMMITTED", "ROLLED_BACK"}:
        raise TransactionError(f"invalid transaction state: {state}")
    record = read(project_id, transaction_id)
    record["state"] = state
    record["updated_ns"] = time.time_ns()
    _write_atomic(_transaction_path(project_id, transaction_id),
                  json.dumps(record, ensure_ascii=False, indent=1).encode("utf-8"))


def clear(project_id: str, transaction_id: str) -> None:
    """Remove a terminal transaction record (committed or rolled back)."""
    _transaction_path(project_id, transaction_id).unlink(missing_ok=True)


def new_transaction_id(prefix: str = "restore") -> str:
    return f"{prefix}-{os.getpid()}-{time.time_ns():x}"
