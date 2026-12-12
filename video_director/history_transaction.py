"""Crash-safe transaction journal for project version restore (B2, §5.4).

The journal is a directory of append-only records under
``.video-director/history/transactions``.  A restore first *commits* its
intended file set (before/after SHA-256 for every destination, plus the backup
object holding the previous bytes), then writes files, then marks completion.

Because everything is persisted before the first project byte changes, a
process that is killed, a closed laptop or a ``git`` crash cannot lose the
information needed to resume or roll back: the next start reads the journal
and either finishes the pending transaction or restores the recorded
``before`` bytes.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

_SAFE_ID = re.compile(r"^[0-9a-zA-Z._-]{1,128}$")


class TransactionError(RuntimeError):
    """The transaction journal could not be prepared or interpreted."""


def _transactions_root(project_id: str) -> Path:
    from video_director.project_history import _history_root

    path = _history_root(project_id) / "transactions"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _transaction_path(project_id: str, transaction_id: str) -> Path:
    if not _SAFE_ID.match(transaction_id):
        raise TransactionError(f"invalid transaction id: {transaction_id}")
    return _transactions_root(project_id) / f"{transaction_id}.json"


def _write_atomic(path: Path, data: bytes) -> None:
    from video_director.project_history import _write_atomic_bytes

    _write_atomic_bytes(path, data)


def begin(project_id: str, transaction_id: str, *, version_id: str,
          operations: list[dict[str, Any]]) -> Path:
    """Persist the full intent of a restore before any file is touched.

    ``operations`` entries carry ``ref``, ``destination``, ``before_sha`` (or
    ``None``), ``before_exists``, ``after_sha`` and ``backup_object``.
    """
    record = {
        "transaction_id": transaction_id,
        "version_id": version_id,
        "state": "PENDING",
        "created_ns": time.time_ns(),
        "operations": operations,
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
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise TransactionError(f"transaction not found: {transaction_id}") from None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise TransactionError(f"transaction journal unreadable: {exc}") from exc


def list_pending(project_id: str) -> list[dict[str, Any]]:
    root = _transactions_root(project_id)
    pending: list[dict[str, Any]] = []
    for path in sorted(root.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if record.get("state") in {"PENDING", "IN_PROGRESS"}:
            pending.append(record)
    return pending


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