"""B3 batch coordinator for legacy CompositionIR projects.

The read-only census in ``tools/audit_film_project_migrations.py`` remains the
single source of project discovery. This module only consumes its records,
reuses the existing single-project FilmDocument migration, and establishes the
Project History snapshot that makes the migrated project verifiable/restorable.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from video_director import config
from video_director import editor as vd_editor
from video_director import film_document as fd
from video_director.asset_catalog import _catalog_lock
from video_director.film_dependency_closure import compute_dependency_closure
from video_director.project_history import HistoryError, _closure_status
from video_director.project_lock import project_lock
from video_director.project_version_store import ProjectVersionStore

BATCH_ID = "video-director-film-migration-batch/1"
BATCH_LABEL = "B3 batch FilmDocument migration"
_FILM_REVISION_RE = re.compile(r"[0-9a-f]{16}")

TERMINAL_STATUSES = frozenset({
    "ALREADY_FILM", "MIGRATED", "MIGRATED_WITH_WARNINGS", "BLOCKED",
    "INVALID_SOURCE", "MISSING_ASSET", "UNKNOWN",
})
_CANDIDATE_INVENTORY = frozenset({
    "LEGACY_COMPOSITION_CANDIDATE",
    "INCOMPLETE_MIGRATION_TRANSACTION",
})


class BatchMigrationError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _composition_snapshot(project_id: str) -> dict[str, Any]:
    """Read plans/composition.json with the census tool's safe-read contract."""
    from tools.audit_film_project_migrations import _read_snapshot

    return _read_snapshot(config.project_dir(project_id), "plans/composition.json")


def _raw_composition(project_id: str) -> tuple[bytes, str]:
    snapshot = _composition_snapshot(project_id)
    state = snapshot.get("state")
    if state == "REGULAR":
        data = snapshot.get("data")
        digest = snapshot.get("sha256")
        if isinstance(data, bytes) and isinstance(digest, str):
            return data, digest
    if state == "ABSENT":
        raise BatchMigrationError("SOURCE_COMPOSITION_MISSING", "composition.json 不存在")
    if state == "UNSAFE_PATH":
        raise BatchMigrationError(
            "SOURCE_COMPOSITION_UNSAFE", "composition.json 是链接、reparse point 或非普通文件")
    raise BatchMigrationError(
        "SOURCE_COMPOSITION_UNSTABLE",
        f"composition.json 无法稳定读取：{snapshot.get('code') or state}")



def _migration_record(project_id: str) -> dict[str, Any] | None:
    from tools.audit_film_project_migrations import _is_reparse_point

    path = config.project_dir(project_id) / fd.MIGRATION_NAME
    try:
        info = path.lstat()
    except OSError:
        return None
    if _is_reparse_point(info) or not stat.S_ISREG(info.st_mode):
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _is_batch_migration(project_id: str) -> bool:
    return (_migration_record(project_id) or {}).get("batch") == BATCH_ID


def _is_candidate(record: Mapping[str, Any]) -> bool:
    return (
        record.get("film_state") == "ABSENT"
        and record.get("composition_state") == "VALID"
        and record.get("inventory_state") in _CANDIDATE_INVENTORY
    )


def _allowed_terminal(value: Any) -> str:
    return value if value in TERMINAL_STATUSES else "UNKNOWN"


def _preview(project_id: str, selected_variant_id: str | None) -> dict[str, Any]:
    try:
        raw, raw_sha = _raw_composition(project_id)
    except BatchMigrationError as exc:
        return {
            "status": "BLOCKED", "reason_code": exc.code, "error": str(exc),
            "warnings": [],
        }
    try:
        ir, version, _revisions = vd_editor.load_composition_snapshot(project_id)
    except Exception as exc:  # noqa: BLE001 - mapped to INVALID_SOURCE per project
        return {
            "status": "INVALID_SOURCE", "reason_code": getattr(exc, "code", "COMPOSITION_INVALID"),
            "error": str(exc), "warnings": [],
        }
    try:
        plan = fd.build_film_from_composition(
            project_id, ir, selected_variant_id=selected_variant_id)
    except fd.FilmError as exc:
        status = "INVALID_SOURCE" if exc.code in {"COMPOSITION_INVALID"} else "BLOCKED"
        if exc.code in {"ASSET_NOT_FOUND", "MISSING_ASSET"}:
            status = "MISSING_ASSET"
        if exc.code in {"ACTIVE_VARIANT_REQUIRED", "ACTIVE_VARIANT_NOT_FOUND"}:
            status = "BLOCKED"
        return {
            "status": status, "reason_code": exc.code, "error": str(exc),
            "warnings": [], "source_sha256": raw_sha, "source_version": version,
        }
    return {
        "status": "PLAN_READY", "reason_code": None, "warnings": list(plan["warnings"]),
        "source_sha256": raw_sha, "source_version": version, "raw": raw, "plan": plan,
        "selected_variant_id": plan.get("selected_variant_id"),
    }


def _current_film_identity(project_id: str) -> tuple[str, str]:
    state = fd.read_project_film(project_id)
    if not state.get("exists"):
        raise BatchMigrationError("FILM_MISSING", "迁移后没有 film.html，不能保存工程历史")
    text = str(state.get("text") or "")
    return str(state.get("rev") or ""), _sha256(text.encode("utf-8"))


def _snapshot_matches(manifest: Mapping[str, Any], revision: str, digest: str) -> bool:
    return (manifest.get("film_revision") == revision
            and manifest.get("film_sha256") == digest)


def _ensure_history_locked(project_id: str) -> tuple[str, dict[str, Any]]:
    """Make HEAD a snapshot of the current film; caller holds project_lock.

    ``versions()`` is a DAG view sorted by commit id; a non-empty list or its
    first row says nothing about the current HEAD. Compare the real HEAD's
    manifest with the current FilmDocument instead, and save a new version when
    they differ.
    """
    store = ProjectVersionStore(project_id)
    revision, digest = _current_film_identity(project_id)
    head = store.head()
    version_id = ""
    if head is not None:
        manifest = store.load(head)
        if _snapshot_matches(manifest, revision, digest):
            version_id = head
    if not version_id:
        # ProjectVersionStore.save() is the unlocked implementation;
        # project_history.save_project_version() would re-acquire the
        # non-reentrant lock this batch transaction already holds.
        saved = store.save(label=BATCH_LABEL)
        version_id = str(saved.get("version_id") or "")
        store = ProjectVersionStore(project_id)
        if not version_id:
            version_id = store.head() or ""
        if not version_id:
            raise BatchMigrationError("HISTORY_SNAPSHOT_MISSING", "工程历史没有可恢复快照")
        manifest = store.load(version_id)
        if not _snapshot_matches(manifest, revision, digest):
            raise BatchMigrationError(
                "HISTORY_SNAPSHOT_MISMATCH", "最新工程历史快照与当前 FilmDocument 不一致")
    report = store.verify()
    if report.get("problems") or report.get("git_problems"):
        raise BatchMigrationError("HISTORY_VERIFY_FAILED", "工程历史快照校验失败")
    return version_id, report


def _closure_outcome(project_id: str, warnings: list[str]) -> dict[str, Any]:
    closure = compute_dependency_closure(project_id)
    film_status = (closure.get("film") or {}).get("status")
    if film_status != "PRESENT":
        return {"status": "BLOCKED", "reason_code": "FILM_CLOSURE_NOT_PRESENT",
                "closure_status": _closure_status(closure),
                "missing_count": len(closure.get("missing") or []),
                "unresolved_count": len(closure.get("unresolved") or [])}
    closure_status = _closure_status(closure)
    missing = len(closure.get("missing") or [])
    unresolved = len(closure.get("unresolved") or [])
    if closure_status.startswith("MISSING"):
        status, reason = "MISSING_ASSET", "FILM_LOCAL_ASSET_MISSING"
    elif closure_status.startswith(("INVALID", "UNKNOWN", "UNRESOLVED")):
        status, reason = "BLOCKED", "ASSET_DEPENDENCY_UNRESOLVED"
    elif closure_status == "COMPLETE_WITH_EXTERNALS" or warnings:
        status, reason = "MIGRATED_WITH_WARNINGS", "MIGRATED_WITH_WARNINGS"
    else:
        status, reason = "MIGRATED", None
    return {
        "status": status, "reason_code": reason, "closure_status": closure_status,
        "missing_count": missing, "unresolved_count": unresolved,
    }


def _apply_candidate(project_id: str, record: Mapping[str, Any], preview: dict[str, Any],
                     *, accept_warnings: bool) -> dict[str, Any]:
    warnings = list(preview.get("warnings") or [])
    if warnings and not accept_warnings:
        return {
            "status": "BLOCKED", "reason_code": "MIGRATION_WARNINGS_REQUIRE_CONFIRMATION",
            "warnings": warnings,
        }
    plan = preview["plan"]
    try:
        # Initialization and the History snapshot form one project transaction:
        # no concurrent writer may modify film.html between them.
        with _catalog_lock(), project_lock(project_id):
            fd._initialize_project_film_locked(
                project_id, plan["document"], plan["pages"],
                int(preview["source_version"]), warnings,
                selected_variant_id=preview.get("selected_variant_id"),
                expected_source_sha256=preview["source_sha256"],
                raw_source_bytes=preview["raw"],
                batch_id=BATCH_ID,
            )
            version_id, verify = _ensure_history_locked(project_id)
            # Compute the closure while the lock still pins this migration's
            # revision, so the reported outcome cannot describe a later edit.
            outcome = _closure_outcome(project_id, warnings)
    except fd.FilmError as exc:
        return {"status": "BLOCKED", "reason_code": exc.code, "error": str(exc),
                "warnings": warnings}
    except (BatchMigrationError, HistoryError) as exc:
        return {
            "status": "BLOCKED",
            "reason_code": getattr(exc, "code", "HISTORY_SNAPSHOT_FAILED"),
            "error": str(exc), "warnings": warnings,
        }
    outcome.update({
        "warnings": warnings,
        "source_sha256": preview.get("source_sha256"),
        "source_version": preview.get("source_version"),
        "selected_variant_id": preview.get("selected_variant_id"),
        "history_version_id": version_id,
        "history_checked_objects": verify.get("checked_objects", 0),
    })
    return outcome


def _resume_revision_guard_locked(project_id: str) -> str:
    """Validate the migration marker against the current film under the lock.

    A History failure leaves the initialized film plus the batch marker. If the
    user edits film.html before the retry, that edit must never be saved as the
    migration snapshot: only the exact marker revision may be resumed.
    """
    record = _migration_record(project_id)
    if record is None or record.get("batch") != BATCH_ID:
        raise BatchMigrationError(
            "MIGRATION_RECORD_CHANGED", "迁移档案缺失、不可信或不属于本批次")
    marker_revision = record.get("document_revision")
    if (not isinstance(marker_revision, str)
            or not _FILM_REVISION_RE.fullmatch(marker_revision)):
        raise BatchMigrationError(
            "MIGRATION_RECORD_INVALID", "迁移档案的 document_revision 缺失或格式无效")
    state = fd.read_project_film(project_id)
    if not state.get("exists"):
        raise BatchMigrationError(
            "MIGRATION_FILM_MISSING", "迁移档案存在但 film.html 不存在")
    if str(state.get("rev") or "") != marker_revision:
        raise BatchMigrationError(
            "MIGRATION_FILM_REVISION_CHANGED",
            "film.html 已被迁移后编辑；拒绝把用户版本保存为迁移快照")
    return marker_revision


def _resume_batch_project(project_id: str, warnings: list[str]) -> dict[str, Any]:
    try:
        with _catalog_lock(), project_lock(project_id):
            marker_revision = _resume_revision_guard_locked(project_id)
            version_id, verify = _ensure_history_locked(project_id)
            outcome = _closure_outcome(project_id, warnings)
    except (BatchMigrationError, HistoryError) as exc:
        return {"status": "BLOCKED",
                "reason_code": getattr(exc, "code", "HISTORY_SNAPSHOT_FAILED"),
                "error": str(exc)}
    outcome.update({"history_version_id": version_id,
                    "history_checked_objects": verify.get("checked_objects", 0),
                    "film_revision": marker_revision,
                    "resumed": True})
    return outcome


def _process_project(project_id: str, record: Mapping[str, Any], *, apply: bool,
                     accept_warnings: bool,
                     variant_choices: Mapping[str, str] | None) -> dict[str, Any]:
    census_terminal = _allowed_terminal(record.get("terminal_status"))
    base = {
        "project_token": record.get("project_path_token"),
        "census_terminal_status": census_terminal,
        "census_inventory_state": record.get("inventory_state"),
        "census_reason_code": record.get("reason_code"),
    }
    if apply and census_terminal == "ALREADY_FILM":
        return {**base, "status": "ALREADY_FILM", "reason_code": None}
    if apply and _is_batch_migration(project_id):
        # Any project carrying this batch's marker enters the resume guard:
        # only the exact migration revision may be snapshotted, and a later
        # user edit must be reported instead of mistaken for the migration.
        record_payload = _migration_record(project_id) or {}
        resume_warnings = [item for item in record_payload.get("warnings") or []
                           if isinstance(item, str)]
        outcome = _resume_batch_project(project_id, resume_warnings)
        return {**base, "terminal_status": outcome["status"],
                "reason_code": outcome.get("reason_code"), **outcome,
                "plan_status": outcome["status"]}
    if not _is_candidate(record):
        return {**base, "terminal_status": census_terminal,
                "status": census_terminal,
                "reason_code": record.get("reason_code"),
                "plan_status": "NOT_A_CANDIDATE"}
    selected_variant = (variant_choices or {}).get(project_id)
    preview = _preview(project_id, selected_variant)
    if preview["status"] != "PLAN_READY":
        terminal = preview["status"]
        return {**base, "terminal_status": terminal, "status": terminal,
                "reason_code": preview["reason_code"], "error": preview.get("error"),
                "warnings": preview.get("warnings") or [],
                "plan_status": terminal,
                "source_sha256": preview.get("source_sha256"),
                "source_version": preview.get("source_version")}
    warnings = list(preview.get("warnings") or [])
    if not apply:
        planned = ("WOULD_MIGRATE_WITH_WARNINGS"
                   if warnings else "WOULD_MIGRATE")
        if warnings and not accept_warnings:
            planned = "BLOCKED"
        return {**base, "terminal_status": census_terminal, "status": census_terminal,
                "reason_code": record.get("reason_code"),
                "plan_status": planned,
                "warnings": warnings,
                "source_sha256": preview.get("source_sha256"),
                "source_version": preview.get("source_version"),
                "selected_variant_id": preview.get("selected_variant_id")}
    outcome = _apply_candidate(project_id, record, preview,
                               accept_warnings=accept_warnings)
    return {**base, "terminal_status": outcome["status"], "status": outcome["status"],
            **outcome, "plan_status": outcome["status"]}


def run_film_migration_batch(
    storage_root: Path,
    *,
    apply: bool = False,
    accept_warnings: bool = False,
    variant_choices: Mapping[str, str] | None = None,
    project_ids: Iterable[str] | None = None,
    include_ids: bool = False,
    label: str = BATCH_LABEL,
) -> dict[str, Any]:
    from tools.audit_film_project_migrations import _storage_root_state, run_audit

    selected = None if project_ids is None else set(project_ids)
    scope = "FULL" if selected is None else "PARTIAL"

    # Every per-project read/write below resolves through config.project_dir().
    # Validate the caller's census root and the configured project root before
    # resolving either path; otherwise a different root could be inventoried
    # while the same project IDs are migrated under the configured root.
    # _storage_root_state also rejects a symlink/reparse-point root before
    # resolve() can erase that property.
    requested_root, requested_state = _storage_root_state(Path(storage_root).expanduser())
    configured_root, configured_state = _storage_root_state(
        config.composer_storage_root(create=False)
    )
    root_errors: list[str] = []
    if requested_state != "READY":
        root_errors.append("STORAGE_ROOT_ARGUMENT_" + requested_state)
    if configured_state != "READY":
        root_errors.append("STORAGE_ROOT_CONFIG_" + configured_state)
    if not root_errors:
        assert requested_root is not None and configured_root is not None
        if os.path.normcase(str(requested_root)) != os.path.normcase(str(configured_root)):
            root_errors.append("STORAGE_ROOT_CONFIG_MISMATCH")

    if root_errors:
        census, census_exit = {}, 2
        storage_root = None
    else:
        storage_root = requested_root
        try:
            census, census_exit = run_audit(storage_root)
        except Exception:  # noqa: BLE001 - an audit failure must never start writes
            census, census_exit = {}, 2

    if census_exit != 0 or not census.get("inventory_complete"):
        # A partial or mismatched census cannot prove which projects exist;
        # applying to a discovered subset or a different configured root would
        # risk writing to projects that were not actually inventoried.
        errors = root_errors or list(census.get("error_codes") or [])
        if census_exit != 0 and not errors:
            errors = ["CENSUS_INCOMPLETE"]
        return {
            "schema_version": 1,
            "batch_id": BATCH_ID,
            "status": "CENSUS_INCOMPLETE",
            "read_only": not apply,
            "storage_root_token": census.get("storage_root_token"),
            "inventory_complete": False,
            "terminal_classification_complete": False,
            "scope": scope,
            "project_count": 0,
            "census_project_count": census.get("project_count"),
            "terminal_state_counts": {state: 0 for state in sorted(TERMINAL_STATUSES)},
            "planned_state_counts": {},
            "unknown_count": census.get("unknown_count"),
            "census_exit_code": census_exit,
            "error_codes": errors,
            "projects": [],
        }
    results: list[dict[str, Any]] = []
    for record in census.get("projects", []):
        # The real project id never leaves the local report unless explicitly requested.
        try:
            project_id = fd.validate_project_id(str(record.get("project_id") or ""))
        except ValueError:
            continue
        if selected is not None and project_id not in selected:
            continue
        try:
            result = _process_project(
                project_id, record, apply=apply, accept_warnings=accept_warnings,
                variant_choices=variant_choices,
            )
        except Exception as exc:  # noqa: BLE001 - per-project isolation
            result = {
                "project_token": record.get("project_path_token"),
                "status": "BLOCKED", "terminal_status": "BLOCKED",
                "reason_code": "PROJECT_MIGRATION_FAILED",
                "error": type(exc).__name__,
                "plan_status": "BLOCKED",
            }
        if include_ids:
            result["project_id"] = project_id
        results.append(result)
    terminal_counts = {state: 0 for state in sorted(TERMINAL_STATUSES)}
    planned_counts: dict[str, int] = {}
    for item in results:
        terminal_counts[_allowed_terminal(item.get("terminal_status"))] += 1
        plan_status = str(item.get("plan_status") or "")
        planned_counts[plan_status] = planned_counts.get(plan_status, 0) + 1
    processed = len(results)
    census_complete = census_exit == 0 and bool(census.get("inventory_complete"))
    terminal_complete = (
        census_complete
        and selected is None
        and processed == int(census.get("project_count") or 0)
        and sum(terminal_counts.values()) == processed
        and terminal_counts["UNKNOWN"] == 0
    )
    return {
        "schema_version": 1,
        "batch_id": BATCH_ID,
        "read_only": not apply,
        "storage_root_token": census.get("storage_root_token"),
        "inventory_complete": census_complete,
        "terminal_classification_complete": terminal_complete,
        "scope": scope,
        "census_exit_code": census_exit,
        "project_count": processed,
        "census_project_count": census.get("project_count"),
        "terminal_state_counts": terminal_counts,
        "planned_state_counts": planned_counts,
        "unknown_count": terminal_counts["UNKNOWN"],
        "projects": results,
    }
