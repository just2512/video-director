#!/usr/bin/env python3
"""Read-only, bidirectional inventory of historical Video Director projects.

This command is an inventory tool only. It never initializes SQLite, creates
storage directories, acquires project locks, migrates a project, or writes into
a project directory. The database is read from a stable DB+WAL snapshot copied
into VIDEO_DIRECTOR_RUN_TEMP; the source database is never opened. JSON is
printed to stdout unless --output is explicitly set to a file below
VIDEO_DIRECTOR_RUN_TEMP.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

MAX_SOURCE_BYTES = 64 * 1024 * 1024
PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
RESERVED_ROOT_NAMES = {
    "assets", "audio_library",
    # Shared app storage directories under composer root, not projects.
    "media_library", "registries", "stock_cache", "style-samples",
    "template-samples", "voice_previews",
    "composer.db", "composer.db-shm",
    "composer.db-wal", "composer.db.init.lock", "studio.db",
    "studio.db-shm", "studio.db-wal", ".git",
}
PROJECT_SIGNATURES = (
    "film.html",
    "film-migration.json",
    "plans/composition.json",
    "plans/graphic_plan.json",
    "plans/storyboard.json",
    "migration/source-composition.json",
    ".video-director/history/format.json",
)
ALLOWED_TERMINAL_STATES = {
    "ALREADY_FILM", "MIGRATED", "MIGRATED_WITH_WARNINGS",
    "BLOCKED", "INVALID_SOURCE", "MISSING_ASSET", "UNKNOWN",
}
SNAPSHOT_RETRY_LIMIT = 3
SNAPSHOT_DIR_PREFIX = "composer-db-snapshot-"


def _default_storage_root() -> Path:
    configured = os.environ.get("VIDEO_DIRECTOR_STORAGE_ROOT", "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[1] / "storage" / "composer"


def _is_reparse_point(info: os.stat_result) -> bool:
    mask = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    attributes = int(getattr(info, "st_file_attributes", 0) or 0)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & mask)


def _safe_project_root(storage_root: Path, project_id: str) -> str:
    path = storage_root / project_id
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "MISSING"
    except OSError:
        return "UNKNOWN"
    if _is_reparse_point(info) or not stat.S_ISDIR(info.st_mode):
        return "UNSAFE"
    try:
        resolved = path.resolve(strict=True)
        expected_parent = storage_root.resolve(strict=True)
    except OSError:
        return "UNKNOWN"
    if (os.path.normcase(str(resolved.parent)) != os.path.normcase(str(expected_parent))
            or os.path.normcase(resolved.name) != os.path.normcase(project_id)):
        return "UNSAFE"
    return "READY"


def _identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return (int(info.st_dev), int(info.st_ino), int(info.st_size), int(info.st_mtime_ns))


def _safe_relative_parts(relative: str) -> tuple[str, ...] | None:
    value = str(relative or "").replace("\\", "/")
    pure = PurePosixPath(value)
    if not value or pure.is_absolute() or any(part in {"", ".", ".."} for part in pure.parts):
        return None
    return tuple(pure.parts)


def _read_snapshot(root: Path, relative: str) -> dict[str, Any]:
    """Read one regular file without following a symlink and detect concurrent changes."""
    parts = _safe_relative_parts(relative)
    if parts is None:
        return {"state": "UNSAFE_PATH", "code": "INVALID_RELATIVE_PATH"}
    current = root
    try:
        root_info = root.lstat()
        if _is_reparse_point(root_info) or not stat.S_ISDIR(root_info.st_mode):
            return {"state": "UNSAFE_PATH", "code": "UNSAFE_PROJECT_ROOT"}
        for part in parts[:-1]:
            current = current / part
            info = current.lstat()
            if _is_reparse_point(info) or not stat.S_ISDIR(info.st_mode):
                return {"state": "UNSAFE_PATH", "code": "UNSAFE_PARENT"}
        path = current / parts[-1]
        before_path = path.lstat()
    except FileNotFoundError:
        return {"state": "ABSENT", "code": None}
    except OSError:
        return {"state": "UNKNOWN", "code": "STAT_FAILED"}

    if _is_reparse_point(before_path) or not stat.S_ISREG(before_path.st_mode):
        return {"state": "UNSAFE_PATH", "code": "NOT_REGULAR_FILE"}
    if int(before_path.st_size) > MAX_SOURCE_BYTES:
        return {"state": "UNKNOWN", "code": "SOURCE_SIZE_LIMIT"}

    flags = os.O_RDONLY
    flags |= getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor = None
    try:
        descriptor = os.open(str(path), flags)
        before_fd = os.fstat(descriptor)
        if not stat.S_ISREG(before_fd.st_mode) or _identity(before_fd) != _identity(before_path):
            return {"state": "UNKNOWN", "code": "FILE_IDENTITY_CHANGED"}
        digest = hashlib.sha256()
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_SOURCE_BYTES:
                return {"state": "UNKNOWN", "code": "SOURCE_SIZE_LIMIT"}
            digest.update(chunk)
            chunks.append(chunk)
        after_fd = os.fstat(descriptor)
        after_path = path.lstat()
        if (_is_reparse_point(after_path)
                or _identity(before_fd) != _identity(after_fd)
                or _identity(after_fd) != _identity(after_path)
                or size != int(after_fd.st_size)):
            return {"state": "UNKNOWN", "code": "FILE_CHANGED_DURING_READ"}
        return {
            "state": "REGULAR",
            "code": None,
            "data": b"".join(chunks),
            "sha256": digest.hexdigest(),
            "size_bytes": size,
            "mtime_ns": int(after_fd.st_mtime_ns),
        }
    except OSError:
        return {"state": "UNKNOWN", "code": "READ_FAILED"}
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass


def _storage_root_state(root: Path) -> tuple[Path | None, str]:
    try:
        info = root.lstat()
    except FileNotFoundError:
        return None, "MISSING"
    except OSError:
        return None, "UNKNOWN"
    if _is_reparse_point(info) or not stat.S_ISDIR(info.st_mode):
        return None, "UNSAFE"
    try:
        resolved = root.resolve(strict=True)
    except OSError:
        return None, "UNKNOWN"
    return resolved, "READY"


def _snapshot_root() -> tuple[Path | None, str | None]:
    """Return the validated run-temp root; never fall back to a global temp."""
    value = os.environ.get("VIDEO_DIRECTOR_RUN_TEMP", "").strip()
    if not value:
        return None, "RUN_TEMP_MISSING"
    try:
        info = Path(value).lstat()
    except OSError:
        return None, "RUN_TEMP_UNUSABLE"
    if _is_reparse_point(info) or not stat.S_ISDIR(info.st_mode):
        return None, "RUN_TEMP_UNUSABLE"
    try:
        return Path(value).resolve(strict=True), None
    except OSError:
        return None, "RUN_TEMP_UNUSABLE"


def _source_signature(path: Path) -> tuple[int, int, int, int] | None:
    """Identity/size/mtime of a regular source file; None when absent."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if _is_reparse_point(info) or not stat.S_ISREG(info.st_mode):
        raise ValueError("SOURCE_NOT_REGULAR")
    return (
        int(info.st_dev),
        int(info.st_ino),
        int(info.st_size),
        int(info.st_mtime_ns),
    )


def _copy_regular_file(source: Path, destination: Path) -> None:
    with source.open("rb") as source_stream, destination.open("xb") as destination_stream:
        while True:
            chunk = source_stream.read(1024 * 1024)
            if not chunk:
                break
            destination_stream.write(chunk)


def _snapshot_database(database: Path, run_temp: Path) -> tuple[Path | None, str | None]:
    """Copy DB+WAL into run temp without opening the source database.

    The copy is retried while the source identity, size or mtime changes.
    Exhausted retries fail closed; a partial snapshot is never returned.
    """
    wal = database.with_name(database.name + "-wal")
    last_error = "DATABASE_SNAPSHOT_UNSTABLE"
    for _attempt in range(SNAPSHOT_RETRY_LIMIT):
        try:
            snapshot_dir = Path(tempfile.mkdtemp(
                prefix=SNAPSHOT_DIR_PREFIX, dir=str(run_temp)))
        except OSError:
            return None, "DATABASE_SNAPSHOT_FAILED"
        try:
            before_database = _source_signature(database)
            before_wal = _source_signature(wal)
            if before_database is None:
                shutil.rmtree(snapshot_dir, ignore_errors=True)
                return None, "DATABASE_SNAPSHOT_FAILED"
            snapshot_database = snapshot_dir / database.name
            _copy_regular_file(database, snapshot_database)
            snapshot_wal = snapshot_dir / wal.name
            if before_wal is not None:
                _copy_regular_file(wal, snapshot_wal)
            after_database = _source_signature(database)
            after_wal = _source_signature(wal)
            database_stable = before_database == after_database
            wal_stable = before_wal == after_wal
            size_ok = snapshot_database.stat().st_size == before_database[2]
            wal_size_ok = (
                before_wal is None
                or snapshot_wal.stat().st_size == before_wal[2]
            )
            if database_stable and wal_stable and size_ok and wal_size_ok:
                return snapshot_dir, None
            last_error = "DATABASE_SNAPSHOT_UNSTABLE"
        except ValueError:
            shutil.rmtree(snapshot_dir, ignore_errors=True)
            return None, "DATABASE_SNAPSHOT_SOURCE_UNSAFE"
        except OSError:
            last_error = "DATABASE_SNAPSHOT_COPY_FAILED"
        shutil.rmtree(snapshot_dir, ignore_errors=True)
    return None, last_error


def _read_database(storage_root: Path) -> tuple[dict[str, dict[str, Any]], str, str | None]:
    """Read composer.db from a stable run-temp snapshot; never open the source."""
    database = storage_root / "composer.db"
    try:
        info = database.lstat()
    except FileNotFoundError:
        return {}, "MISSING", "DATABASE_MISSING"
    except OSError:
        return {}, "UNKNOWN", "DATABASE_STAT_FAILED"
    if _is_reparse_point(info) or not stat.S_ISREG(info.st_mode):
        return {}, "UNSAFE", "DATABASE_NOT_REGULAR"

    run_temp, temp_error = _snapshot_root()
    if run_temp is None:
        return {}, "UNKNOWN", temp_error or "RUN_TEMP_UNUSABLE"

    snapshot_dir, snapshot_error = _snapshot_database(database, run_temp)
    if snapshot_dir is None:
        return {}, "UNKNOWN", snapshot_error or "DATABASE_SNAPSHOT_FAILED"

    connection = None
    try:
        snapshot_database = snapshot_dir / database.name
        connection = sqlite3.connect(snapshot_database, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='projects'"
        ).fetchone()
        if table is None:
            return {}, "INVALID_SCHEMA", "PROJECTS_TABLE_MISSING"
        columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(projects)").fetchall()
        }
        if "project_id" not in columns:
            return {}, "INVALID_SCHEMA", "PROJECT_ID_COLUMN_MISSING"
        # The inventory only needs project identity. Avoid reading script,
        # prompt, params_json or other user-content columns into memory.
        query = 'SELECT "project_id" FROM projects'
        rows: dict[str, dict[str, Any]] = {}
        for row_number, record in enumerate(connection.execute(query), start=1):
            raw_project_id = record["project_id"]
            if isinstance(raw_project_id, str) and PROJECT_ID_RE.fullmatch(raw_project_id):
                rows[raw_project_id] = {"project_id": raw_project_id}
            else:
                # Keep every database row in the census without exposing an
                # invalid/null identifier or treating it as a storage path.
                # The NUL-prefixed internal key cannot collide with a disk name
                # and is rejected before any filesystem access in _inspect_project.
                opaque_key = f"\x00invalid-db-project-row-{row_number}"
                rows[opaque_key] = {"project_id": None, "invalid_project_id": True}
        return rows, "READY", None
    except sqlite3.Error:
        return {}, "UNKNOWN", "DATABASE_READ_FAILED"
    finally:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass
        shutil.rmtree(snapshot_dir, ignore_errors=True)


def _is_project_signature(path: Path) -> bool:
    for relative in PROJECT_SIGNATURES:
        candidate = path
        safe = True
        for part in relative.split("/"):
            candidate = candidate / part
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                safe = False
                break
            except OSError:
                return True
            if _is_reparse_point(info):
                return True
        if safe:
            return True
    try:
        plans = path / "plans"
        info = plans.lstat()
        if stat.S_ISDIR(info.st_mode) and not _is_reparse_point(info):
            return True
    except FileNotFoundError:
        pass
    except OSError:
        return True
    return False


def _scan_directories(storage_root: Path) -> tuple[dict[str, str], str | None]:
    directories: dict[str, str] = {}
    try:
        with os.scandir(storage_root) as entries:
            for entry in entries:
                name = entry.name
                if name.casefold() in RESERVED_ROOT_NAMES:
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    directories[name] = "UNKNOWN"
                    continue
                if _is_reparse_point(info):
                    # Never probe children of a reparse point: even lstat on
                    # "link/child" traverses the link's target. Retain it as an
                    # opaque candidate for manual classification instead.
                    directories[name] = "UNSAFE"
                    continue
                if not stat.S_ISDIR(info.st_mode):
                    continue
                # Valid project IDs are not restricted to historical prefixes.
                # Count every non-reserved valid directory so an empty or
                # unrecognized project cannot silently disappear from the census.
                if PROJECT_ID_RE.fullmatch(name) or _is_project_signature(Path(entry.path)):
                    directories[name] = "PRESENT"
        return directories, None
    except OSError:
        return directories, "DIRECTORY_ENUMERATION_FAILED"


def _asset_id_reference_count(value: Any) -> int:
    count = 0

    def visit(node: Any) -> None:
        nonlocal count
        if isinstance(node, dict):
            for key, child in node.items():
                if key == "asset_id" and isinstance(child, str) and child.strip():
                    count += 1
                visit(child)
        elif isinstance(node, list):
            for child in node:
                visit(child)

    visit(value)
    return count


def _film_asset_references(document: dict[str, Any]) -> list[str]:
    references: list[str] = []
    for track in document.get("tracks") or []:
        if not isinstance(track, dict):
            continue
        for clip in track.get("clips") or []:
            if not isinstance(clip, dict):
                continue
            attrs = clip.get("attrs") or {}
            if not isinstance(attrs, dict):
                continue
            src = attrs.get("src")
            asset_id = attrs.get("data-asset-id")
            # A clip with both src and data-asset-id is one asset reference.
            if isinstance(src, str) and src.strip():
                references.append(src.strip())
            elif isinstance(asset_id, str) and asset_id.strip():
                references.append("asset-id:" + asset_id.strip())
    return references


def _inspect_asset_dependency_closure(
    storage_root: Path, project_id: str, expected_film_sha256: str
) -> dict[str, Any]:
    """Reuse B1's read-only dependency graph and require the same FilmDocument snapshot."""
    try:
        # config.composer_storage_root() normally mkdirs its target. The
        # inventory must stay read-only even if the storage root disappears
        # between preflight and dependency closure, so bind the existing,
        # already-validated root for this call instead of using the creator.
        from unittest.mock import patch

        from video_director import config
        from video_director.film_dependency_closure import compute_dependency_closure
        with patch.object(config, "composer_storage_root", return_value=storage_root):
            closure = compute_dependency_closure(project_id)
    except Exception:  # noqa: BLE001 - closure failure must fail closed
        return {
            "state": "UNKNOWN", "node_count": 0, "missing_count": 0,
            "unresolved_count": 0, "external_count": 0,
            "invalid_count": 0, "unknown_count": 1,
        }
    film = closure.get("film") if isinstance(closure, dict) else None
    if (not isinstance(film, dict) or film.get("status") != "PRESENT"
            or film.get("sha256") != expected_film_sha256):
        return {
            "state": "UNKNOWN", "node_count": int(closure.get("node_count") or 0),
            "missing_count": 0, "unresolved_count": 0, "external_count": 0,
            "invalid_count": 0, "unknown_count": 1,
        }
    nodes = closure.get("nodes") if isinstance(closure.get("nodes"), list) else []
    statuses = [node.get("status") for node in nodes if isinstance(node, dict)]
    missing_count = len(closure.get("missing") or [])
    unresolved_count = len(closure.get("unresolved") or []) + statuses.count("UNRESOLVED")
    external_count = len(closure.get("external") or [])
    invalid_count = statuses.count("INVALID")
    unknown_count = statuses.count("UNKNOWN")
    if invalid_count:
        state = "INVALID"
    elif unresolved_count:
        state = "UNRESOLVED"
    elif unknown_count:
        state = "UNKNOWN"
    else:
        state = "VALID"
    return {
        "state": state,
        "node_count": int(closure.get("node_count") or len(nodes)),
        "missing_count": missing_count,
        "unresolved_count": unresolved_count,
        "external_count": external_count,
        "invalid_count": invalid_count,
        "unknown_count": unknown_count,
    }


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _inspect_film_transaction(project_root: Path, project_id: str) -> str:
    """Inspect, but never recover, the FilmDocument write-ahead journal."""
    journal = _read_snapshot(project_root, ".film-transaction.json")
    if journal["state"] == "ABSENT":
        return "ABSENT"
    if journal["state"] != "REGULAR":
        return "UNKNOWN"
    try:
        payload = json.loads(journal["data"].decode("utf-8"))
        from video_director.film_document import parse_film, revision_of
        valid = (
            isinstance(payload, dict)
            and payload.get("version") == 1
            and payload.get("project_id") == project_id
            and isinstance(payload.get("film_text"), str)
            and isinstance(payload.get("history"), dict)
            and isinstance(payload["history"].get("past"), list)
            and isinstance(payload["history"].get("future"), list)
            and isinstance(payload.get("before_rev"), str)
            and isinstance(payload.get("after_rev"), str)
            and revision_of(payload["film_text"]) == payload.get("after_rev")
        )
        if not valid:
            return "UNKNOWN"
        parse_film(payload["film_text"])
        return "PENDING"
    except Exception:  # noqa: BLE001 - unparseable transaction fails closed
        return "UNKNOWN"


def _inspect_legacy_film_history(project_root: Path) -> tuple[str, int]:
    snapshot = _read_snapshot(project_root, ".film-history.json")
    if snapshot["state"] == "ABSENT":
        return "ABSENT", 0
    if snapshot["state"] != "REGULAR":
        return "UNKNOWN", 0
    try:
        payload = json.loads(snapshot["data"].decode("utf-8"))
        if not isinstance(payload, dict):
            return "UNKNOWN", 0
        past, future = payload.get("past"), payload.get("future")
        if not isinstance(past, list) or not isinstance(future, list):
            return "UNKNOWN", 0
        return "VALID", len(past) + len(future)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "UNKNOWN", 0


def _inspect_composition_revision_log(project_root: Path) -> tuple[str, int]:
    snapshot = _read_snapshot(project_root, "plans/revisions.jsonl")
    if snapshot["state"] == "ABSENT":
        return "ABSENT", 0
    if snapshot["state"] != "REGULAR":
        return "UNKNOWN", 0
    try:
        lines = [line for line in snapshot["data"].decode("utf-8").splitlines() if line.strip()]
        for line in lines:
            if not isinstance(json.loads(line), dict):
                return "UNKNOWN", 0
        return "VALID", len(lines)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "UNKNOWN", 0


def _inspect_project_history_transactions(project_root: Path) -> dict[str, int | str]:
    """Count B2 transaction records read-only; pending journals are never recovered here."""
    directory = project_root / ".video-director" / "history" / "transactions"
    current = project_root
    for part in (".video-director", "history", "transactions"):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return {"state": "ABSENT", "count": 0, "pending_count": 0, "unknown_count": 0}
        except OSError:
            return {"state": "UNKNOWN", "count": 0, "pending_count": 0, "unknown_count": 1}
        if _is_reparse_point(info) or not stat.S_ISDIR(info.st_mode):
            return {"state": "UNSAFE", "count": 0, "pending_count": 0, "unknown_count": 1}
    count = pending = unknown = 0
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                count += 1
                name = entry.name
                if not name.endswith(".json") or not re.fullmatch(r"[0-9a-zA-Z._-]{1,128}", name[:-5]):
                    unknown += 1
                    continue
                snapshot = _read_snapshot(project_root,
                    ".video-director/history/transactions/" + name)
                if snapshot["state"] != "REGULAR":
                    unknown += 1
                    continue
                try:
                    from video_director.history_transaction import _validate_record
                    record = _validate_record(json.loads(snapshot["data"].decode("utf-8")))
                    if record["transaction_id"] != name[:-5]:
                        unknown += 1
                    elif record["state"] in {"PENDING", "IN_PROGRESS"}:
                        pending += 1
                except Exception:  # noqa: BLE001 - malformed history stays UNKNOWN
                    # The existing B2 pure validator rejects malformed refs,
                    # digest mismatches and unsafe paths without touching disk.
                    unknown += 1
    except OSError:
        return {"state": "UNKNOWN", "count": count, "pending_count": pending,
                "unknown_count": unknown + 1}
    state = "UNKNOWN" if unknown else ("PENDING" if pending else ("VALID" if count else "EMPTY"))
    return {"state": state, "count": count, "pending_count": pending, "unknown_count": unknown}


def _count_legacy_version_and_backup_directories(project_root: Path) -> tuple[int, int, str]:
    version_names = {"versions", "version", "history", ".history"}
    backup_names = {"backup", "backups", "migration-backup", "migration_backups",
                    "migration-backups", ".migration-backup"}
    versions = backups = 0
    try:
        with os.scandir(project_root) as entries:
            for entry in entries:
                name = entry.name.casefold()
                if name not in version_names and name not in backup_names:
                    continue
                info = entry.stat(follow_symlinks=False)
                if _is_reparse_point(info) or not stat.S_ISDIR(info.st_mode):
                    return versions, backups, "UNKNOWN"
                if name in version_names:
                    versions += 1
                else:
                    backups += 1
    except OSError:
        return versions, backups, "UNKNOWN"
    return versions, backups, "VALID"


def _count_migration_directory_temps(project_root: Path) -> tuple[int, str]:
    directory = project_root / "migration"
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return 0, "ABSENT"
    except OSError:
        return 0, "UNKNOWN"
    if _is_reparse_point(info) or not stat.S_ISDIR(info.st_mode):
        return 0, "UNSAFE"
    temporary_count = 0
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name.lower().endswith((".tmp", ".partial", ".pending")):
                    temporary_count += 1
    except OSError:
        return temporary_count, "UNKNOWN"
    return temporary_count, "VALID"


def _inspect_composition_revision(
    project_root: Path, revision_log_state: str, revision_log_count: int
) -> tuple[str, int | None]:
    """Calculate the same effective legacy revision used by editor._read_legacy_composition_version."""
    if revision_log_state == "UNKNOWN":
        return "UNKNOWN", None
    revision_floor = revision_log_count + 1
    version = _read_snapshot(project_root, "plans/composition_version.json")
    if version["state"] == "ABSENT":
        return "VALID", revision_floor
    if version["state"] != "REGULAR":
        return "UNKNOWN", None
    try:
        payload = json.loads(version["data"].decode("utf-8"))
        value = payload.get("version") if isinstance(payload, dict) else None
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return "INVALID", None
        return "VALID", max(revision_floor, value)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "INVALID", None


def _strict_history_refs(
    git_dir: Path, project_root: Path, history_git_store: Any
) -> tuple[bool, dict[str, str]]:
    """Return ``(complete, refs)`` using Git's strict ref enumerator.

    ``for-each-ref`` can warn about a malformed loose ref and still exit 0
    while omitting it. ``show-ref --head`` fails on that damaged ref, so it is
    the authoritative readability check. A legal bare History repository whose
    native HEAD is an unborn default branch still succeeds; callers only use
    the custom ProjectVersionStore refs as roots.
    """
    result = history_git_store.run_git(
        git_dir, project_root, "show-ref", "--head", check=False)
    if result.returncode != 0:
        return False, {}
    refs: dict[str, str] = {}
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) != 2:
            return False, {}
        object_id, ref_name = parts
        if ref_name == "HEAD":
            if not re.fullmatch(r"[0-9a-f]{40}", object_id):
                return False, {}
            continue
        if (not re.fullmatch(r"[0-9a-f]{40}", object_id)
                or not ref_name.startswith("refs/")
                or ref_name in refs):
            return False, {}
        refs[ref_name] = object_id
    # Detect symbolic/dangling loose refs that even show-ref may silently omit.
    refs_root = git_dir / "refs"
    if refs_root.exists():
        try:
            for dirpath, dirnames, filenames in os.walk(
                    refs_root, followlinks=False):
                dirnames.sort()
                filenames.sort()
                base = Path(dirpath)
                for filename in filenames:
                    child = base / filename
                    ref_name = "refs/" + child.relative_to(refs_root).as_posix()
                    if ref_name not in refs:
                        return False, {}
        except OSError:
            return False, {}
    return True, refs


def _history_store_unavailable_reason(project_root: Path) -> str | None:
    """Return a path-free reason when the existing private History store is unavailable.

    This check is strictly read-only: it uses lstat on each path component,
    never creates the History directory, and rejects reparse points before
    inspecting children. None means the Git directory and its HEAD file exist
    as ordinary filesystem entries; Git refs/objects are verified separately.
    """
    current = project_root
    for part in (".video-director", "history", "git"):
        current = current / part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            return "HISTORY_STORE_MISSING"
        except OSError:
            return "HISTORY_STORE_PATH_UNREADABLE"
        if _is_reparse_point(metadata):
            return "HISTORY_STORE_PATH_UNSAFE"
        if not stat.S_ISDIR(metadata.st_mode):
            return "HISTORY_STORE_PATH_INVALID"

    head = current / "HEAD"
    try:
        metadata = head.lstat()
    except FileNotFoundError:
        return "HISTORY_STORE_HEAD_MISSING"
    except OSError:
        return "HISTORY_STORE_HEAD_UNREADABLE"
    if _is_reparse_point(metadata):
        return "HISTORY_STORE_HEAD_UNSAFE"
    if not stat.S_ISREG(metadata.st_mode):
        return "HISTORY_STORE_HEAD_INVALID"
    return None


def _verify_migration_document_revision_history(
    storage_root: Path, project_root: Path, project_id: str, expected_revision: str
) -> tuple[str, list[str]]:
    """Prove a migration-time film revision from a complete, readable History graph.

    This remains read-only and fail-closed. The second return value contains only
    stable, path-free diagnostic codes; it never includes project IDs, filenames,
    absolute paths, manifest contents or media data.
    """
    failures: set[str] = set()
    try:
        from video_director import config, history_git_store, history_manifest
        from video_director.project_version_store import ProjectVersionStore

        configured_root = Path(config.composer_storage_root(create=False)).resolve()
        if configured_root != Path(storage_root).resolve():
            return "UNKNOWN", ["STORAGE_ROOT_MISMATCH"]

        unavailable_reason = _history_store_unavailable_reason(project_root)
        if unavailable_reason:
            return "UNKNOWN", [unavailable_reason]

        store = ProjectVersionStore(project_id)
        try:
            git_dir = store.existing_git_dir()
        except Exception:  # noqa: BLE001 - race or unexpected failure; keep it private
            return "UNKNOWN", ["HISTORY_STORE_UNAVAILABLE"]

        try:
            refs = history_git_store.list_refs(git_dir, project_root)
        except Exception:  # noqa: BLE001 - incomplete ref inventory is not proof
            refs = {}
            failures.add("HISTORY_REF_ENUMERATION_FAILED")
        if not isinstance(refs, dict):
            refs = {}
            failures.add("HISTORY_REF_ENUMERATION_INVALID")

        strict_ok, strict_refs = _strict_history_refs(
            git_dir, project_root, history_git_store)
        if not strict_ok:
            failures.add("HISTORY_REFS_UNREADABLE")
        else:
            for ref_name, ref_commit in refs.items():
                if strict_refs.get(ref_name) != ref_commit:
                    failures.add("HISTORY_REFS_INCONSISTENT")

        # ProjectVersionStore uses the custom HEAD_REF (refs/heads/main), plus
        # refs/heads/version/<commit> pins; native bare-repository HEAD is not
        # authoritative here. Every ref and the custom head must be readable.
        root_commits: set[str] = set()
        for ref_commit in list(refs.values()) + list(strict_refs.values()):
            if isinstance(ref_commit, str) and re.fullmatch(r"[0-9a-f]{40}", ref_commit):
                root_commits.add(ref_commit)
            else:
                failures.add("HISTORY_REF_INVALID")

        head_commit, head_health = history_manifest.read_head_ref(project_id)
        if head_health == "corrupt":
            failures.add("HISTORY_HEAD_CORRUPT")
        elif head_health == "ok":
            if isinstance(head_commit, str) and re.fullmatch(r"[0-9a-f]{40}", head_commit):
                root_commits.add(head_commit)
            else:
                failures.add("HISTORY_HEAD_INVALID")
        elif head_health == "missing":
            if root_commits:
                failures.add("HISTORY_HEAD_MISSING")
        else:
            failures.add("HISTORY_HEAD_UNAVAILABLE")

        if not root_commits:
            failures.add("HISTORY_ROOTS_MISSING")

        commit_ids: set[str] = set()
        for ref_commit in sorted(root_commits):
            try:
                history = history_git_store.run_git(
                    git_dir, project_root, "log", "--format=%H", ref_commit,
                    check=False,
                )
            except Exception:  # noqa: BLE001 - preserve a concrete read-only failure
                failures.add("HISTORY_COMMIT_GRAPH_UNREADABLE")
                continue
            if history.returncode != 0:
                failures.add("HISTORY_COMMIT_GRAPH_UNREADABLE")
                continue
            for commit_id in history.stdout.decode("ascii", "replace").split():
                if re.fullmatch(r"[0-9a-f]{40}", commit_id):
                    commit_ids.add(commit_id)
                else:
                    failures.add("HISTORY_COMMIT_ID_INVALID")
        if root_commits and not commit_ids:
            failures.add("HISTORY_COMMIT_GRAPH_EMPTY")

        verified_revision_found = False
        for commit_id in sorted(commit_ids):
            try:
                manifest = store.load_existing(commit_id)
            except Exception:  # noqa: BLE001 - incomplete history cannot prove a result
                failures.add("HISTORY_VERSION_MANIFEST_UNREADABLE")
                continue
            if not isinstance(manifest, dict):
                failures.add("HISTORY_VERSION_MANIFEST_INVALID")
                continue

            manifest_revision = manifest.get("film_revision")
            if (not isinstance(manifest_revision, str)
                    or not re.fullmatch(r"[0-9a-f]{16}", manifest_revision)):
                failures.add("HISTORY_VERSION_REVISION_INVALID")
                continue

            entries = manifest.get("entries")
            if not isinstance(entries, list):
                failures.add("HISTORY_FILM_ENTRY_INVALID")
                continue
            film_entries = [
                item for item in entries
                if isinstance(item, dict) and item.get("ref") == "film.html"
            ]
            if len(film_entries) != 1:
                failures.add("HISTORY_FILM_ENTRY_INVALID")
                continue

            entry = film_entries[0]
            kind = entry.get("kind")
            digest = entry.get("sha256")
            cas = entry.get("cas")
            size = entry.get("size_bytes")
            manifest_digest = manifest.get("film_sha256")
            if (kind not in {"object", "media"}
                    or not isinstance(digest, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", digest)
                    or cas != digest
                    or (manifest_digest is not None and manifest_digest != digest)
                    or not isinstance(size, int)
                    or isinstance(size, bool)
                    or size < 0):
                failures.add("HISTORY_FILM_OBJECT_REFERENCE_INVALID")
                continue

            object_rel = ".video-director/history/objects"
            if kind == "media":
                object_rel += "/media"
            snapshot = _read_snapshot(project_root, f"{object_rel}/{digest}")
            if (snapshot.get("state") != "REGULAR"
                    or snapshot.get("sha256") != digest
                    or snapshot.get("size_bytes") != size):
                failures.add("HISTORY_FILM_OBJECT_UNAVAILABLE")
                continue
            try:
                from video_director.film_document import parse_film, revision_of

                historical_text = snapshot["data"].decode("utf-8")
                parse_film(historical_text)
                actual_revision = revision_of(historical_text)
            except Exception:  # noqa: BLE001 - unreadable history is not proof
                failures.add("HISTORY_FILM_DOCUMENT_INVALID")
                continue

            # A manifest whose claimed revision disagrees with its actual
            # film.html bytes makes the full history scan incomplete.
            if actual_revision != manifest_revision:
                failures.add("HISTORY_FILM_REVISION_MISMATCH")
                continue
            if actual_revision == expected_revision:
                verified_revision_found = True

        if failures:
            # The report is bounded and contains only stable reason codes.
            return "UNKNOWN", sorted(failures)[:8]
        if verified_revision_found:
            return "VERIFIED", []
        # No matching retained snapshot is absence of proof, not proof that
        # the migration marker is false. The caller keeps this UNKNOWN.
        return "NOT_FOUND", ["HISTORY_REVISION_NOT_RETAINED"]

    except Exception:  # noqa: BLE001 - absent or unreadable History remains unverified
        return "UNKNOWN", ["HISTORY_SCAN_FAILED"]

def _inspect_migration_record(
    project_root: Path,
    film_revision: str,
    composition_data: dict[str, Any] | None,
    composition_revision: int | None,
    composition_sha256: str | None,
    *,
    storage_root: Path,
    project_id: str,
) -> dict[str, Any]:
    record = _read_snapshot(project_root, "film-migration.json")
    if record["state"] == "ABSENT":
        return {"state": "ABSENT", "warnings_count": 0, "source_snapshot_verified": False}
    if record["state"] != "REGULAR":
        return {"state": record["state"], "code": record.get("code"),
                "warnings_count": 0, "source_snapshot_verified": False}
    try:
        payload = json.loads(record["data"].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"state": "INVALID", "code": "MIGRATION_RECORD_INVALID",
                "warnings_count": 0, "source_snapshot_verified": False}
    if not isinstance(payload, dict) or payload.get("format") != "video-director-film-migration/1":
        return {"state": "INVALID", "code": "MIGRATION_FORMAT_UNSUPPORTED",
                "warnings_count": 0, "source_snapshot_verified": False}
    warnings = payload.get("warnings")
    if not isinstance(warnings, list) or not all(isinstance(item, str) for item in warnings):
        return {"state": "INVALID", "code": "MIGRATION_WARNINGS_INVALID",
                "warnings_count": 0, "source_snapshot_verified": False}
    migration_document_revision = payload.get("document_revision")
    if (not isinstance(migration_document_revision, str)
            or not re.fullmatch(r"[0-9a-f]{16}", migration_document_revision)):
        return {"state": "INVALID", "code": "MIGRATION_DOCUMENT_REVISION_INVALID",
                "warnings_count": len(warnings), "source_snapshot_verified": False}
    document_revision_matches_current = migration_document_revision == film_revision
    document_revision_history_verified = False
    if not document_revision_matches_current:
        history_proof, history_reason_codes = _verify_migration_document_revision_history(
            storage_root, project_root, project_id, migration_document_revision
        )
        if history_proof != "VERIFIED":
            return {
                "state": "UNKNOWN",
                "code": "MIGRATION_DOCUMENT_REVISION_HISTORY_UNVERIFIED",
                "warnings_count": len(warnings),
                "source_snapshot_verified": False,
                "document_revision_matches_current": False,
                "document_revision_history_verified": False,
                "document_revision_history_reason_codes": history_reason_codes,
            }
        document_revision_history_verified = True
    snapshot_path = payload.get("source_snapshot_path")
    snapshot_sha = payload.get("source_snapshot_sha256")
    if snapshot_path != "migration/source-composition.json" or not isinstance(snapshot_sha, str):
        return {"state": "INVALID", "code": "MIGRATION_SOURCE_ARCHIVE_REFERENCE_INVALID",
                "warnings_count": len(warnings), "source_snapshot_verified": False}
    source_version = payload.get("source_composition_version")
    if (not isinstance(source_version, int) or isinstance(source_version, bool)
            or source_version < 0):
        return {"state": "INVALID", "code": "MIGRATION_SOURCE_VERSION_INVALID",
                "warnings_count": len(warnings), "source_snapshot_verified": False}
    if (composition_data is None or composition_revision is None
            or not isinstance(composition_sha256, str)):
        return {"state": "INVALID", "code": "MIGRATION_SOURCE_COMPOSITION_MISSING",
                "warnings_count": len(warnings), "source_snapshot_verified": False}
    if source_version != composition_revision:
        return {"state": "INVALID", "code": "MIGRATION_SOURCE_VERSION_MISMATCH",
                "warnings_count": len(warnings), "source_snapshot_verified": False}
    snapshot = _read_snapshot(project_root, snapshot_path)
    if snapshot["state"] != "REGULAR":
        return {"state": "INVALID", "code": "MIGRATION_SOURCE_ARCHIVE_MISSING_OR_UNREADABLE",
                "warnings_count": len(warnings), "source_snapshot_verified": False}
    if snapshot["sha256"] != snapshot_sha:
        return {"state": "INVALID", "code": "MIGRATION_SOURCE_ARCHIVE_HASH_MISMATCH",
                "warnings_count": len(warnings), "source_snapshot_verified": False}
    # A raw-byte archive (B3 batch migrations set source_archive.raw_bytes)
    # promises to hold the exact persisted Composition bytes. Legacy/UI
    # migrations instead archive a canonical JSON serialization of the exact
    # source object, whose bytes never match the original file; for those the
    # semantic content check below is the correct evidence.
    archive = payload.get("source_archive")
    raw_byte_capture = isinstance(archive, dict) and archive.get("raw_bytes") is True
    if raw_byte_capture and snapshot["sha256"] != composition_sha256:
        return {"state": "INVALID", "code": "MIGRATION_SOURCE_ARCHIVE_BYTE_MISMATCH",
                "warnings_count": len(warnings), "source_snapshot_verified": False}
    try:
        archived_composition = json.loads(snapshot["data"].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"state": "INVALID", "code": "MIGRATION_SOURCE_ARCHIVE_INVALID_JSON",
                "warnings_count": len(warnings), "source_snapshot_verified": False}
    if isinstance(archived_composition, dict):
        # The archive is migration provenance, not an arbitrary JSON blob: a
        # syntactically valid but schema-invalid source must not be certified
        # as MIGRATED just because it equals an equally invalid current file.
        try:
            from video_director.models import CompositionIR
            CompositionIR.model_validate(archived_composition)
        except Exception:  # noqa: BLE001 - schema validation failure is INVALID
            return {"state": "INVALID", "code": "MIGRATION_SOURCE_ARCHIVE_INVALID_SCHEMA",
                    "warnings_count": len(warnings), "source_snapshot_verified": False}
    if (not isinstance(archived_composition, dict)
            or json.dumps(archived_composition, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            != json.dumps(composition_data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))):
        return {"state": "INVALID", "code": "MIGRATION_SOURCE_ARCHIVE_CONTENT_MISMATCH",
                "warnings_count": len(warnings), "source_snapshot_verified": False}
    if not isinstance(archive, dict) or archive.get("status") != "written":
        return {"state": "INVALID", "code": "MIGRATION_ARCHIVE_STATE_INVALID",
                "warnings_count": len(warnings), "source_snapshot_verified": False}
    if archive.get("sha256") != snapshot_sha or archive.get("path") != snapshot_path:
        return {"state": "INVALID", "code": "MIGRATION_ARCHIVE_METADATA_MISMATCH",
                "warnings_count": len(warnings), "source_snapshot_verified": False}
    return {
        "state": "VALID",
        "warnings_count": len(warnings),
        "source_snapshot_verified": True,
        "source_composition_version": source_version,
        "source_composition_revision_matches": True,
        "source_composition_content_matches": True,
        "source_composition_bytes_match": snapshot["sha256"] == composition_sha256,
        "selected_variant_present": payload.get("selected_variant_id") is not None,
        "document_revision_matches_current": document_revision_matches_current,
        "document_revision_history_verified": document_revision_history_verified,
        "document_revision_history_reason_codes": [],
    }


def _inspect_project(storage_root: Path, project_id: str, db_row: dict[str, Any] | None,
                     directory_state: str, database_known: bool) -> dict[str, Any]:
    record: dict[str, Any] = {
        "project_id": project_id if PROJECT_ID_RE.fullmatch(project_id) else None,
        "project_path_token": hashlib.sha256(
            ("video-director-project-path-v1:" + project_id.casefold()).encode("utf-8")
        ).hexdigest()[:16],
        "db_record_present": (db_row is not None) if database_known else None,
        "directory_state": directory_state,
        "source_format": "UNKNOWN",
        "film_state": "UNKNOWN",
        "composition_state": "UNKNOWN",
        "composition_revision": None,
        "composition_sha256": None,
        "film_revision": None,
        "film_sha256": None,
        "migration_record_state": "NOT_CHECKED",
        "source_archive_verified": False,
        "source_composition_bytes_match": False,
        "migration_document_revision_matches_current": None,
        "migration_document_revision_history_verified": False,
        "migration_document_revision_history_reason_codes": [],
        "asset_reference_count": 0,
        "missing_asset_count": 0,
        "unresolved_asset_count": 0,
        "external_asset_reference_count": 0,
        "asset_closure_node_count": 0,
        "asset_closure_state": "NOT_CHECKED",
        "asset_closure_invalid_count": 0,
        "asset_closure_unknown_count": 0,
        "inventory_state": "UNKNOWN",
        "terminal_status": "UNKNOWN",
        "reason_code": None,
        "warning_count": 0,
    }
    if not PROJECT_ID_RE.fullmatch(project_id):
        record.update({"directory_state": "INVALID_ID", "inventory_state": "INVALID_PROJECT_ID",
                       "terminal_status": "BLOCKED", "reason_code": "INVALID_PROJECT_ID"})
        return record
    if directory_state == "MISSING":
        record.update({"source_format": "NONE", "film_state": "ABSENT",
                       "composition_state": "ABSENT", "inventory_state": "DATABASE_ONLY",
                       "terminal_status": "BLOCKED", "reason_code": "PROJECT_DIRECTORY_MISSING"})
        return record
    if directory_state != "PRESENT":
        record.update({"inventory_state": "UNSAFE_OR_UNREADABLE_DIRECTORY",
                       "terminal_status": "UNKNOWN", "reason_code": "PROJECT_DIRECTORY_UNSAFE"})
        return record

    project_root = storage_root / project_id
    project_root_state = _safe_project_root(storage_root, project_id)
    if project_root_state != "READY":
        record.update({"directory_state": project_root_state,
                       "inventory_state": "PROJECT_ROOT_UNSAFE_OR_UNAVAILABLE",
                       "terminal_status": "UNKNOWN",
                       "reason_code": "PROJECT_ROOT_UNVERIFIED"})
        return record
    film = _read_snapshot(project_root, "film.html")
    composition = _read_snapshot(project_root, "plans/composition.json")
    graphic_plan = _read_snapshot(project_root, "plans/graphic_plan.json")
    storyboard = _read_snapshot(project_root, "plans/storyboard.json")
    migration = _read_snapshot(project_root, "film-migration.json")
    source_snapshot = _read_snapshot(project_root, "migration/source-composition.json")
    film_transaction_state = _inspect_film_transaction(project_root, project_id)
    legacy_history_state, legacy_history_entries = _inspect_legacy_film_history(project_root)
    composition_revision_log_state, composition_revision_entries = _inspect_composition_revision_log(project_root)
    project_history_transactions = _inspect_project_history_transactions(project_root)
    old_version_dirs, backup_dirs, version_backup_state = _count_legacy_version_and_backup_directories(project_root)
    migration_temp_files, migration_directory_state = _count_migration_directory_temps(project_root)
    record.update({
        "film_transaction_state": film_transaction_state,
        "legacy_film_history_state": legacy_history_state,
        "legacy_film_history_entry_count": legacy_history_entries,
        "composition_revision_log_state": composition_revision_log_state,
        "composition_revision_entry_count": composition_revision_entries,
        "project_history_transaction_state": project_history_transactions["state"],
        "project_history_transaction_count": project_history_transactions["count"],
        "project_history_pending_transaction_count": project_history_transactions["pending_count"],
        "project_history_unknown_transaction_count": project_history_transactions["unknown_count"],
        "old_version_directory_count": old_version_dirs,
        "backup_directory_count": backup_dirs,
        "version_backup_state": version_backup_state,
        "migration_directory_state": migration_directory_state,
        "migration_temp_file_count": migration_temp_files,
    })

    film_doc = None
    if film["state"] == "ABSENT":
        record["film_state"] = "ABSENT"
    elif film["state"] == "REGULAR":
        try:
            from video_director.film_document import parse_film, revision_of
            film_text = film["data"].decode("utf-8")
            film_doc = parse_film(film_text)
            record["film_state"] = "VALID"
            record["film_revision"] = revision_of(film_text)
            record["film_sha256"] = film["sha256"]
        except Exception:  # noqa: BLE001 - parse or validation failure is INVALID
            record["film_state"] = "INVALID"
    else:
        record["film_state"] = film["state"]

    composition_data = None
    if composition["state"] == "ABSENT":
        record["composition_state"] = "ABSENT"
    elif composition["state"] == "REGULAR":
        try:
            composition_data = json.loads(composition["data"].decode("utf-8"))
            from video_director.models import CompositionIR
            CompositionIR.model_validate(composition_data)
            record["composition_state"] = "VALID"
            record["composition_sha256"] = composition["sha256"]
        except Exception:  # noqa: BLE001 - CompositionIR validation failure is INVALID
            record["composition_state"] = "INVALID"
            record["composition_sha256"] = composition["sha256"]
    else:
        record["composition_state"] = composition["state"]

    composition_revision_state, composition_revision = _inspect_composition_revision(
        project_root, composition_revision_log_state, composition_revision_entries
    )
    record["composition_revision_state"] = composition_revision_state
    record["composition_revision"] = composition_revision

    if record["film_state"] == "VALID":
        film_refs = _film_asset_references(film_doc or {})
        closure = _inspect_asset_dependency_closure(
            storage_root, project_id, str(record["film_sha256"])
        )
        record["asset_reference_count"] = len(film_refs)
        record["asset_closure_node_count"] = closure["node_count"]
        record["missing_asset_count"] = closure["missing_count"]
        record["unresolved_asset_count"] = closure["unresolved_count"]
        record["external_asset_reference_count"] = closure["external_count"]
        record["asset_closure_state"] = closure["state"]
        record["asset_closure_invalid_count"] = closure["invalid_count"]
        record["asset_closure_unknown_count"] = closure["unknown_count"]
    elif composition_data is not None:
        record["asset_reference_count"] = _asset_id_reference_count(composition_data)

    # A valid FilmDocument is already the current authority. A damaged
    # leftover Composition file must remain visible in composition_state but
    # cannot demote ALREADY_FILM to INVALID_SOURCE (plan §6.2 precedence).
    if (record["film_state"] == "INVALID"
            or (record["composition_state"] == "INVALID" and record["film_state"] != "VALID")):
        record.update({"source_format": "INVALID", "inventory_state": "INVALID_SOURCE",
                       "terminal_status": "INVALID_SOURCE", "reason_code": "SOURCE_PARSE_FAILED"})
        return record

    # Known BLOCKED conditions take precedence over uncertain secondary records.
    if film_transaction_state == "PENDING" or project_history_transactions["pending_count"] > 0:
        record.update({"inventory_state": "PENDING_PROJECT_TRANSACTION",
                       "terminal_status": "BLOCKED", "reason_code": "PROJECT_TRANSACTION_PENDING"})
        return record
    if migration_temp_files > 0:
        record.update({"inventory_state": "MIGRATION_TEMP_ARTIFACTS_PRESENT",
                       "terminal_status": "BLOCKED", "reason_code": "MIGRATION_TEMP_ARTIFACTS_PRESENT"})
        return record

    migration_result: dict[str, Any] | None = None
    if migration["state"] == "REGULAR":
        if record["film_state"] != "VALID":
            migration_result = {"state": "INVALID", "code": "MIGRATION_RECORD_WITHOUT_VALID_FILM"}
        else:
            migration_result = _inspect_migration_record(
                project_root, str(record["film_revision"]), composition_data,
                composition_revision, record.get("composition_sha256"),
                storage_root=storage_root, project_id=project_id,
            )
        record["migration_record_state"] = migration_result["state"]
        record["source_archive_verified"] = bool(migration_result.get("source_snapshot_verified"))
        record["source_composition_bytes_match"] = bool(
            migration_result.get("source_composition_bytes_match")
        )
        record["migration_document_revision_matches_current"] = (
            migration_result.get("document_revision_matches_current")
        )
        record["migration_document_revision_history_verified"] = bool(
            migration_result.get("document_revision_history_verified")
        )
        record["migration_document_revision_history_reason_codes"] = list(
            migration_result.get("document_revision_history_reason_codes") or []
        )[:8]
        record["warning_count"] = int(migration_result.get("warnings_count") or 0)
    elif migration["state"] == "ABSENT":
        record["migration_record_state"] = "ABSENT"
    else:
        record["migration_record_state"] = migration["state"]

    # Structural conflicts and invalid migration evidence are BLOCKED, not UNKNOWN.
    if (record["film_state"] == "VALID" and migration["state"] == "REGULAR"
            and migration_result and migration_result["state"] == "UNKNOWN"):
        record.update({"source_format": "FILM_DOCUMENT", "inventory_state": "MIGRATION_RECORD_UNKNOWN",
                       "terminal_status": "UNKNOWN",
                       "reason_code": migration_result.get("code", "MIGRATION_RECORD_UNVERIFIED")})
        return record
    if (record["film_state"] == "VALID" and migration["state"] == "REGULAR"
            and migration_result and migration_result["state"] == "INVALID"):
        record.update({"source_format": "FILM_DOCUMENT", "inventory_state": "MIGRATION_RECORD_INVALID",
                       "terminal_status": "BLOCKED",
                       "reason_code": migration_result.get("code", "MIGRATION_RECORD_INVALID")})
        return record
    if (record["film_state"] == "VALID" and migration["state"] == "ABSENT"
            and record["composition_state"] == "VALID"):
        record.update({"source_format": "BOTH", "inventory_state": "FILM_COMPOSITION_CONFLICT",
                       "terminal_status": "BLOCKED", "reason_code": "DUAL_SOURCE_WITHOUT_MIGRATION_PROOF"})
        return record
    if (record["film_state"] == "VALID" and migration["state"] == "ABSENT"
            and source_snapshot["state"] not in {"ABSENT", "UNKNOWN", "UNSAFE_PATH"}):
        record.update({"source_format": "FILM_DOCUMENT", "inventory_state": "INCOMPLETE_MIGRATION_ARTIFACTS",
                       "terminal_status": "BLOCKED", "reason_code": "SOURCE_ARCHIVE_WITHOUT_MIGRATION_RECORD"})
        return record
    if (film["state"] == "ABSENT"
            and (migration["state"] == "REGULAR" or source_snapshot["state"] == "REGULAR")):
        record.update({"source_format": "MIGRATION_ARTIFACTS_ONLY",
                       "inventory_state": "INCOMPLETE_MIGRATION_TRANSACTION",
                       "terminal_status": "BLOCKED", "reason_code": "MIGRATION_ARTIFACTS_WITHOUT_FILM"})
        return record
    if graphic_plan["state"] == "REGULAR":
        record.update({"source_format": "GRAPHIC_PLAN",
                       "inventory_state": "LEGACY_GRAPHIC_PLAN",
                       "terminal_status": "BLOCKED", "reason_code": "GRAPHIC_PLAN_ADAPTER_NOT_IN_THIS_BATCH"})
        return record

    # Native FilmDocument does not need migration. The explicit migration
    # target proof, when present, must still pass full source and asset checks.
    if (record["film_state"] == "VALID" and migration["state"] == "ABSENT"
            and record["composition_state"] == "ABSENT"
            and source_snapshot["state"] == "ABSENT"):
        record.update({"source_format": "FILM_DOCUMENT", "inventory_state": "NATIVE_FILM",
                       "terminal_status": "ALREADY_FILM"})
        return record
    if (record["film_state"] == "VALID" and migration_result
            and migration_result["state"] == "VALID"):
        if record["asset_closure_state"] in {"INVALID", "UNRESOLVED"}:
            record.update({"source_format": "MIGRATED_COMPOSITION",
                           "inventory_state": "MIGRATED_ASSET_CLOSURE_BLOCKED",
                           "terminal_status": "BLOCKED",
                           "reason_code": "ASSET_DEPENDENCY_UNRESOLVED"})
            return record
        if record["missing_asset_count"] > 0:
            record.update({"source_format": "MIGRATED_COMPOSITION",
                           "inventory_state": "MIGRATED_FILM_HAS_MISSING_ASSETS",
                           "terminal_status": "MISSING_ASSET",
                           "reason_code": "FILM_LOCAL_ASSET_MISSING"})
            return record

    # Only after known blockers have been ruled out may incomplete observations be UNKNOWN.
    if (legacy_history_state == "UNKNOWN" or composition_revision_log_state == "UNKNOWN"
            or composition_revision_state in {"UNKNOWN", "INVALID"}
            or project_history_transactions["state"] in {"UNKNOWN", "UNSAFE"}
            or version_backup_state == "UNKNOWN" or migration_directory_state in {"UNKNOWN", "UNSAFE"}):
        record.update({"inventory_state": "HISTORICAL_ARTIFACT_READ_UNKNOWN",
                       "terminal_status": "UNKNOWN", "reason_code": "HISTORICAL_ARTIFACT_READ_UNVERIFIED"})
        return record
    if film_transaction_state == "UNKNOWN":
        record.update({"inventory_state": "FILM_TRANSACTION_UNKNOWN",
                       "terminal_status": "UNKNOWN", "reason_code": "FILM_TRANSACTION_UNVERIFIED"})
        return record
    if (film["state"] in {"UNKNOWN", "UNSAFE_PATH"} or
            composition["state"] in {"UNKNOWN", "UNSAFE_PATH"}):
        record.update({"inventory_state": "SOURCE_READ_UNKNOWN",
                       "terminal_status": "UNKNOWN", "reason_code": "SOURCE_READ_UNVERIFIED"})
        return record
    if record["film_state"] == "VALID" and migration["state"] not in {"ABSENT", "REGULAR"}:
        record.update({"inventory_state": "MIGRATION_RECORD_UNKNOWN",
                       "terminal_status": "UNKNOWN", "reason_code": "MIGRATION_RECORD_UNREADABLE"})
        return record
    if (record["film_state"] == "VALID" and migration["state"] == "ABSENT"
            and source_snapshot["state"] in {"UNKNOWN", "UNSAFE_PATH"}):
        record.update({"source_format": "FILM_DOCUMENT", "inventory_state": "MIGRATION_ARCHIVE_UNKNOWN",
                       "terminal_status": "UNKNOWN", "reason_code": "MIGRATION_ARCHIVE_READ_UNVERIFIED"})
        return record

    if record["film_state"] == "VALID":
        if migration["state"] not in {"ABSENT", "REGULAR"}:
            record.update({"source_format": "FILM_DOCUMENT", "inventory_state": "MIGRATION_RECORD_UNKNOWN",
                           "terminal_status": "UNKNOWN", "reason_code": "MIGRATION_RECORD_UNREADABLE"})
            return record
        if migration["state"] == "REGULAR":
            if migration_result and migration_result["state"] == "VALID":
                if record["asset_closure_state"] in {"INVALID", "UNRESOLVED"}:
                    record.update({"source_format": "MIGRATED_COMPOSITION",
                                   "inventory_state": "MIGRATED_ASSET_CLOSURE_BLOCKED",
                                   "terminal_status": "BLOCKED",
                                   "reason_code": "ASSET_DEPENDENCY_UNRESOLVED"})
                    return record
                if record["missing_asset_count"] > 0:
                    record.update({"source_format": "MIGRATED_COMPOSITION",
                                   "inventory_state": "MIGRATED_FILM_HAS_MISSING_ASSETS",
                                   "terminal_status": "MISSING_ASSET",
                                   "reason_code": "FILM_LOCAL_ASSET_MISSING"})
                    return record
                if record["asset_closure_state"] == "UNKNOWN":
                    record.update({"source_format": "MIGRATED_COMPOSITION",
                                   "inventory_state": "MIGRATED_ASSET_CLOSURE_UNKNOWN",
                                   "terminal_status": "UNKNOWN",
                                   "reason_code": "ASSET_DEPENDENCY_UNVERIFIED"})
                    return record
                if record["warning_count"] > 0:
                    record.update({"source_format": "MIGRATED_COMPOSITION",
                                   "inventory_state": "MIGRATED_WITH_WARNINGS",
                                   "terminal_status": "MIGRATED_WITH_WARNINGS"})
                else:
                    record.update({"source_format": "MIGRATED_COMPOSITION",
                                   "inventory_state": "MIGRATED",
                                   "terminal_status": "MIGRATED"})
                return record
            if migration_result and migration_result.get("state") == "UNKNOWN":
                record.update({"source_format": "FILM_DOCUMENT", "inventory_state": "MIGRATION_RECORD_UNKNOWN",
                               "terminal_status": "UNKNOWN",
                               "reason_code": migration_result.get("code", "MIGRATION_RECORD_UNVERIFIED")})
            else:
                record.update({"source_format": "FILM_DOCUMENT", "inventory_state": "MIGRATION_RECORD_INVALID",
                               "terminal_status": "BLOCKED",
                               "reason_code": (migration_result or {}).get("code", "MIGRATION_RECORD_INVALID")})
            return record
        if record["composition_state"] == "VALID":
            record.update({"source_format": "BOTH", "inventory_state": "FILM_COMPOSITION_CONFLICT",
                           "terminal_status": "BLOCKED", "reason_code": "DUAL_SOURCE_WITHOUT_MIGRATION_PROOF"})
            return record
        if source_snapshot["state"] in {"UNKNOWN", "UNSAFE_PATH"}:
            record.update({"source_format": "FILM_DOCUMENT", "inventory_state": "MIGRATION_ARCHIVE_UNKNOWN",
                           "terminal_status": "UNKNOWN", "reason_code": "MIGRATION_ARCHIVE_READ_UNVERIFIED"})
            return record
        if source_snapshot["state"] != "ABSENT":
            record.update({"source_format": "FILM_DOCUMENT", "inventory_state": "INCOMPLETE_MIGRATION_ARTIFACTS",
                           "terminal_status": "BLOCKED", "reason_code": "SOURCE_ARCHIVE_WITHOUT_MIGRATION_RECORD"})
            return record
        record.update({"source_format": "FILM_DOCUMENT", "inventory_state": "NATIVE_FILM",
                       "terminal_status": "ALREADY_FILM"})
        return record

    if film["state"] == "ABSENT":
        if migration["state"] in {"UNKNOWN", "UNSAFE_PATH"} or source_snapshot["state"] in {"UNKNOWN", "UNSAFE_PATH"}:
            record.update({"inventory_state": "MIGRATION_ARTIFACTS_UNKNOWN",
                           "terminal_status": "UNKNOWN", "reason_code": "MIGRATION_ARTIFACT_READ_UNVERIFIED"})
            return record
        if migration["state"] != "ABSENT" or source_snapshot["state"] != "ABSENT":
            record.update({"source_format": "MIGRATION_ARTIFACTS_ONLY",
                           "inventory_state": "INCOMPLETE_MIGRATION_TRANSACTION",
                           "terminal_status": "BLOCKED", "reason_code": "MIGRATION_ARTIFACTS_WITHOUT_FILM"})
            return record

    if record["composition_state"] == "VALID":
        # The census is read-only: an unmigrated Composition remains a pending
        # candidate, never a successful migration.  §6.2 still requires exactly
        # one terminal state per discovered project, so use BLOCKED with an
        # explicit reason until a later, separately authorized migration batch.
        record.update({"source_format": "COMPOSITION_IR",
                       "inventory_state": "LEGACY_COMPOSITION_CANDIDATE",
                       "terminal_status": "BLOCKED",
                       "reason_code": "MIGRATION_NOT_YET_RUN"})
        return record
    if record["composition_state"] in {"UNKNOWN", "UNSAFE_PATH"}:
        record.update({"source_format": "UNKNOWN", "inventory_state": "COMPOSITION_READ_UNKNOWN",
                       "terminal_status": "UNKNOWN", "reason_code": "COMPOSITION_READ_UNVERIFIED"})
        return record
    if graphic_plan["state"] in {"UNKNOWN", "UNSAFE_PATH"} or storyboard["state"] in {"UNKNOWN", "UNSAFE_PATH"}:
        record.update({"inventory_state": "LEGACY_SOURCE_READ_UNKNOWN",
                       "terminal_status": "UNKNOWN", "reason_code": "LEGACY_SOURCE_READ_UNVERIFIED"})
        return record
    if graphic_plan["state"] == "REGULAR":
        record.update({"source_format": "GRAPHIC_PLAN",
                       "inventory_state": "LEGACY_GRAPHIC_PLAN",
                       "terminal_status": "BLOCKED", "reason_code": "GRAPHIC_PLAN_ADAPTER_NOT_IN_THIS_BATCH"})
        return record
    if storyboard["state"] == "REGULAR":
        # A storyboard is a known legacy source this batch cannot migrate. Every
        # source was checked successfully, so this is a determined BLOCKED
        # terminal state, not an uncertain read.
        record.update({"source_format": "STORYBOARD_ONLY",
                       "inventory_state": "STORYBOARD_ONLY",
                       "terminal_status": "BLOCKED",
                       "reason_code": "STORYBOARD_ADAPTER_NOT_IN_THIS_BATCH"})
        return record
    if source_snapshot["state"] != "ABSENT":
        record.update({"source_format": "MIGRATION_ARTIFACTS_ONLY",
                       "inventory_state": "INCOMPLETE_MIGRATION_ARTIFACTS",
                       "terminal_status": "BLOCKED", "reason_code": "MIGRATION_SOURCE_WITHOUT_TARGET"})
        return record
    # Every source check completed without a read error: there is provably no
    # recognizable timeline source. §6.2 treats that as a known unsupported
    # project (BLOCKED), not as an undecidable UNKNOWN.
    record.update({"source_format": "NONE", "inventory_state": "NO_TIMELINE_SOURCE",
                   "terminal_status": "BLOCKED", "reason_code": "NO_RECOGNIZED_TIMELINE_SOURCE"})
    return record


def _write_report(path: Path, payload: dict[str, Any]) -> None:
    temp_root_value = os.environ.get("VIDEO_DIRECTOR_RUN_TEMP", "").strip()
    if not temp_root_value:
        raise ValueError("OUTPUT_REQUIRES_VIDEO_DIRECTOR_RUN_TEMP")
    temp_root = Path(temp_root_value).resolve(strict=True)
    target = path.expanduser().resolve(strict=False)
    if not _is_relative_to(target, temp_root) or target == temp_root:
        raise ValueError("OUTPUT_MUST_BE_INSIDE_VIDEO_DIRECTOR_RUN_TEMP")
    if not target.parent.is_dir() or target.parent.is_symlink():
        raise ValueError("OUTPUT_PARENT_MUST_ALREADY_EXIST_AND_BE_REGULAR")
    temporary = target.with_name(target.name + f".{os.getpid()}.tmp")
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        descriptor = os.open(str(temporary), flags, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def run_audit(storage_root: Path) -> tuple[dict[str, Any], int]:
    resolved_root, root_state = _storage_root_state(storage_root)
    if root_state != "READY" or resolved_root is None:
        payload = {
            "schema_version": 1,
            "created_at_utc": datetime.now(UTC).isoformat(),
            "read_only": True,
            "storage_root_state": root_state,
            "database_state": "NOT_SCANNED",
            "directory_enumeration_complete": False,
            "inventory_complete": False,
            "terminal_classification_complete": False,
            "project_count": 0,
            "projects": [],
            "error_codes": ["STORAGE_ROOT_" + root_state],
        }
        return payload, 2

    database_rows, database_state, database_error = _read_database(resolved_root)
    directory_rows, directory_error = _scan_directories(resolved_root)
    if directory_error:
        directory_rows = directory_rows or {}
    project_ids = sorted(set(database_rows) | set(directory_rows))
    projects = [
        _inspect_project(resolved_root, project_id, database_rows.get(project_id),
                         directory_rows.get(project_id, "MISSING"),
                         database_known=(database_state == "READY"))
        for project_id in project_ids
    ]
    terminal_counts = {state: 0 for state in sorted(ALLOWED_TERMINAL_STATES)}
    for item in projects:
        state = item.get("terminal_status")
        if state in terminal_counts:
            terminal_counts[state] += 1
    # Pending migration candidates are still fully inventoried and have the
    # explicit BLOCKED terminal state required by §6.2. Keep their count
    # separate from unknown/unclassified records.
    pending_count = sum(
        1 for item in projects
        if item.get("inventory_state") == "LEGACY_COMPOSITION_CANDIDATE"
    )
    unknown_count = terminal_counts["UNKNOWN"]
    inventory_complete = database_state == "READY" and directory_error is None
    all_terminal = all(item.get("terminal_status") in ALLOWED_TERMINAL_STATES for item in projects)
    terminal_complete = inventory_complete and all_terminal and unknown_count == 0
    errors = [code for code in (database_error, directory_error) if code]
    payload = {
        "schema_version": 1,
        "created_at_utc": datetime.now(UTC).isoformat(),
        "read_only": True,
        "storage_root_state": "READY",
        "storage_root_token": hashlib.sha256(
            ("video-director-storage-root-v1:" + str(resolved_root).casefold()).encode("utf-8")
        ).hexdigest()[:16],
        "database_state": database_state,
        "directory_enumeration_complete": directory_error is None,
        "inventory_complete": inventory_complete,
        "terminal_classification_complete": terminal_complete,
        "project_count": len(projects),
        "database_record_count": len(database_rows),
        "directory_candidate_count": len(directory_rows),
        "terminal_state_counts": terminal_counts,
        "pending_migration_count": pending_count,
        "unknown_count": unknown_count,
        "projects": projects,
        "error_codes": errors,
    }
    return payload, 0 if inventory_complete else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="只读双向盘点 composer.db 项目记录与磁盘项目目录；不创建目录、不迁移、不修改文件。"
    )
    parser.add_argument("--storage-root", type=Path, default=_default_storage_root(),
                        help="composer storage root (default: VIDEO_DIRECTOR_STORAGE_ROOT or repository storage/composer)")
    parser.add_argument("--output", type=Path,
                        help="write JSON only to a path below VIDEO_DIRECTOR_RUN_TEMP; default is stdout")
    args = parser.parse_args(argv)
    payload, exit_code = run_audit(args.storage_root)
    try:
        if args.output:
            _write_report(args.output, payload)
        else:
            sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    except (OSError, ValueError):
        sys.stderr.write("AUDIT_REPORT_WRITE_FAILED\n")
        return 2
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
