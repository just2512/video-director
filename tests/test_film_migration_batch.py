from __future__ import annotations

import hashlib
import importlib
import json
import os
import sqlite3
import subprocess
import threading
from pathlib import Path

import pytest

from video_director import film_document as fd
from video_director import film_migration_batch as batch
from video_director import project_history
from video_director.project_lock import project_lock
from video_director.project_version_store import ProjectVersionStore


def _storage(tmp_path, monkeypatch) -> Path:
    storage = tmp_path / "composer"
    storage.mkdir(parents=True)
    run_temp = tmp_path / "run-temp"
    run_temp.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    monkeypatch.setenv("VIDEO_DIRECTOR_RUN_TEMP", str(run_temp))
    return storage


def _create_db(storage: Path, project_ids=()) -> None:
    with sqlite3.connect(storage / "composer.db") as connection:
        connection.execute(
            "CREATE TABLE projects ("
            "project_id TEXT PRIMARY KEY, script TEXT NOT NULL DEFAULT '', "
            "params_json TEXT NOT NULL DEFAULT '{}', stage TEXT NOT NULL DEFAULT 'CREATED', "
            "created_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL DEFAULT 0)")
        connection.executemany(
            "INSERT INTO projects(project_id) VALUES (?)",
            [(project_id,) for project_id in project_ids])


def _composition_payload(**overrides) -> dict:
    payload = {
        "project": {"width": 320, "height": 180, "fps": 30, "duration": 2},
        "assets": [{"id": "asset-still", "file": "assets/still.png", "type": "image"}],
        "scenes": [{
            "id": "legacy-scene", "start": 0, "duration": 2, "text": "迁移测试",
            "layers": [{
                "type": "image", "asset_id": "asset-still", "start": 0, "duration": 2,
            }],
        }],
        "audio": [],
    }
    payload.update(overrides)
    return payload


def _write_composition_project(storage: Path, project_id: str, payload: dict | None = None,
                               raw: bytes | None = None) -> Path:
    project = storage / project_id
    (project / "plans").mkdir(parents=True)
    (project / "assets").mkdir(parents=True)
    (project / "assets" / "still.png").write_bytes(b"still-image")
    (project / "assets" / "manifest.json").write_text(
        json.dumps([{"id": "asset-still", "file": "assets/still.png", "type": "image"}]),
        encoding="utf-8")
    data = raw if raw is not None else json.dumps(
        payload if payload is not None else _composition_payload(),
        ensure_ascii=False, indent=2).encode("utf-8")
    (project / "plans" / "composition.json").write_bytes(data)
    return project


def _write_native_film(storage: Path, project_id: str) -> Path:
    project = storage / project_id
    (project / "assets").mkdir(parents=True)
    (project / "assets" / "still.png").write_bytes(b"still-image")
    (project / "film.html").write_text(
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=320,height=180"></head><body>'
        '<section id="video-main" data-label="主画面">'
        '<img id="clip-1" src="assets/still.png#t=0,2" at="0" '
        'style="left:0px;top:0px;width:320px;height:180px">'
        '</section></body></html>', encoding="utf-8")
    return project


def _project(result: dict, project_id: str) -> dict:
    for item in result["projects"]:
        if item.get("project_id") == project_id:
            return item
    raise AssertionError(f"project {project_id} missing from batch report")


def test_batch_covers_database_and_disk_union_with_one_terminal(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _write_native_film(storage, "native-film")
    _write_composition_project(storage, "legacy-composition")
    invalid = storage / "invalid-source"
    (invalid / "plans").mkdir(parents=True)
    (invalid / "plans" / "composition.json").write_bytes(b"{broken")
    _create_db(storage, ("native-film", "legacy-composition", "invalid-source", "db-only"))

    result = batch.run_film_migration_batch(storage, apply=False, include_ids=True)

    assert result["read_only"] is True
    assert result["project_count"] == 4
    assert sum(result["terminal_state_counts"].values()) == 4
    assert result["unknown_count"] == 0
    assert result["terminal_classification_complete"] is True
    assert _project(result, "native-film")["terminal_status"] == "ALREADY_FILM"
    assert _project(result, "legacy-composition")["plan_status"] in {
        "WOULD_MIGRATE", "WOULD_MIGRATE_WITH_WARNINGS"}
    assert _project(result, "invalid-source")["terminal_status"] == "INVALID_SOURCE"
    assert _project(result, "db-only")["terminal_status"] == "BLOCKED"
    assert not (storage / "legacy-composition" / fd.FILM_NAME).exists()
    assert not (storage / "legacy-composition" / "migration").exists()


def test_batch_migrates_raw_bytes_history_and_restores(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    raw = (
        b'{\r\n   "project" : {"width":320,"height":180,"fps":30,"duration":2},\r\n'
        b'  "assets":[{"id":"asset-still","file":"assets/still.png","type":"image"}],\r\n'
        b'   "scenes":[{"id":"legacy-scene","start":0,"duration":2,"text":"\xe8\xbf\x81\xe7\xa7\xbb",'
        b'"layers":[{"type":"image","asset_id":"asset-still","start":0,"duration":2}]}],\r\n'
        b' "audio" : []\r\n}\r\n'
    )
    project = _write_composition_project(storage, "legacy-raw", raw=raw)
    source_path = project / "plans" / "composition.json"
    _create_db(storage, ("legacy-raw",))
    before_sha = hashlib.sha256(source_path.read_bytes()).hexdigest()

    result = batch.run_film_migration_batch(
        storage, apply=True, accept_warnings=True, include_ids=True)

    migrated = _project(result, "legacy-raw")
    assert migrated["terminal_status"] in {"MIGRATED", "MIGRATED_WITH_WARNINGS"}, migrated
    assert migrated["source_sha256"] == before_sha
    archive = project / "migration" / "source-composition.json"
    assert archive.read_bytes() == raw
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == before_sha
    assert source_path.read_bytes() == raw
    migration = json.loads((project / fd.MIGRATION_NAME).read_text(encoding="utf-8"))
    assert migration["batch"] == batch.BATCH_ID
    assert migration["source_snapshot_sha256"] == before_sha
    assert fd.read_project_film("legacy-raw")["exists"] is True
    store = ProjectVersionStore("legacy-raw")
    assert store.versions()
    head = store.head()
    assert head and head == migrated["history_version_id"]
    manifest = store.load(head)
    current = fd.read_project_film("legacy-raw")
    assert manifest["film_revision"] == current["rev"]
    assert manifest["film_sha256"] == hashlib.sha256(
        (project / fd.FILM_NAME).read_bytes()).hexdigest()
    verify = store.verify()
    assert verify["problems"] == [] and verify["git_problems"] == []
    film_before_restore = (project / fd.FILM_NAME).read_bytes()
    _original = project / "film.html"
    _original.write_text(
        '<!doctype html><html><body><section id="video-main" data-label="x">'
        '<img id="c" src="assets/still.png#t=0,1" at="0"></section></body></html>',
        encoding="utf-8")
    restored = project_history.restore_project_version("legacy-raw", head)
    assert restored["restore_status"] == "COMPLETE"
    assert (project / fd.FILM_NAME).read_bytes() == film_before_restore
    assert archive.read_bytes() == raw


def test_batch_rejects_source_bytes_changed_after_preview(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _write_composition_project(storage, "legacy-race")
    source_path = project / "plans" / "composition.json"
    _create_db(storage, ("legacy-race",))
    original_build = fd.build_film_from_composition

    def build_then_mutate(project_id, ir, selected_variant_id=None):
        plan = original_build(project_id, ir, selected_variant_id=selected_variant_id)
        source_path.write_bytes(source_path.read_bytes() + b"\n")
        return plan

    monkeypatch.setattr(batch.fd, "build_film_from_composition", build_then_mutate)
    result = batch.run_film_migration_batch(
        storage, apply=True, accept_warnings=True, include_ids=True)

    item = _project(result, "legacy-race")
    assert item["terminal_status"] == "BLOCKED"
    assert item["reason_code"] == "SOURCE_COMPOSITION_CHANGED"
    assert not (project / fd.FILM_NAME).exists()


def test_batch_does_not_overwrite_existing_or_broken_film(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    native = _write_native_film(storage, "native-conflict")
    (native / "plans").mkdir()
    (native / "plans" / "composition.json").write_bytes(
        json.dumps(_composition_payload()).encode("utf-8"))
    broken = storage / "broken-film"
    broken.mkdir()
    (broken / "film.html").write_bytes(b"<!doctype html><html><body>broken")
    (broken / "plans").mkdir()
    (broken / "plans" / "composition.json").write_bytes(
        json.dumps(_composition_payload()).encode("utf-8"))
    _create_db(storage, ("native-conflict", "broken-film"))
    native_bytes = (native / "film.html").read_bytes()
    broken_bytes = (broken / "film.html").read_bytes()

    result = batch.run_film_migration_batch(
        storage, apply=True, accept_warnings=True, include_ids=True)

    assert (native / "film.html").read_bytes() == native_bytes
    assert (broken / "film.html").read_bytes() == broken_bytes
    assert _project(result, "native-conflict")["terminal_status"] == "BLOCKED"
    assert _project(result, "broken-film")["terminal_status"] != "MIGRATED"


def test_batch_requires_explicit_variant_and_warning_acceptance(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    variant_payload = _composition_payload(variants=[
        {"id": "cut-a", "version": 1, "metadata": {"name": "Cut A"}, "scenes": [{
            "id": "scene-a", "start": 0, "duration": 1, "text": "A",
            "layers": [{"type": "image", "asset_id": "asset-still", "start": 0, "duration": 1}],
        }]},
        {"id": "cut-b", "version": 1, "metadata": {"name": "Cut B"}, "scenes": [{
            "id": "scene-b", "start": 0, "duration": 2, "text": "B",
            "layers": [{"type": "image", "asset_id": "asset-still", "start": 0, "duration": 2}],
        }]},
    ])
    _write_composition_project(storage, "legacy-variant", variant_payload)
    warning_payload = _composition_payload(watermarks=[{"id": "wm", "kind": "text", "text": "wm"}])
    _write_composition_project(storage, "legacy-warning", warning_payload)
    _create_db(storage, ("legacy-variant", "legacy-warning"))

    blocked = batch.run_film_migration_batch(
        storage, apply=True, accept_warnings=False, include_ids=True)
    variant = _project(blocked, "legacy-variant")
    assert variant["terminal_status"] == "BLOCKED", variant
    assert variant["reason_code"] in {"ACTIVE_VARIANT_REQUIRED", "ACTIVE_VARIANT_NOT_FOUND"}
    warning = _project(blocked, "legacy-warning")
    assert warning["terminal_status"] == "BLOCKED"
    assert warning["reason_code"] == "MIGRATION_WARNINGS_REQUIRE_CONFIRMATION"
    assert not (storage / "legacy-variant" / fd.FILM_NAME).exists()
    assert not (storage / "legacy-warning" / fd.FILM_NAME).exists()

    accepted = batch.run_film_migration_batch(
        storage, apply=True, accept_warnings=True, include_ids=True,
        project_ids=["legacy-warning"])
    assert _project(accepted, "legacy-warning")["terminal_status"] in {
        "MIGRATED", "MIGRATED_WITH_WARNINGS"}


def test_batch_resumes_after_history_failure_without_reinitializing(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _write_composition_project(storage, "legacy-resume")
    _create_db(storage, ("legacy-resume",))
    original_ensure = batch._ensure_history_locked

    def fail_history(project_id):
        raise batch.BatchMigrationError("HISTORY_SNAPSHOT_FAILED", "injected")

    monkeypatch.setattr(batch, "_ensure_history_locked", fail_history)
    first = batch.run_film_migration_batch(
        storage, apply=True, accept_warnings=True, include_ids=True)
    assert _project(first, "legacy-resume")["terminal_status"] == "BLOCKED"
    assert (project / fd.FILM_NAME).exists()
    film_bytes = (project / fd.FILM_NAME).read_bytes()

    monkeypatch.setattr(batch, "_ensure_history_locked", original_ensure)
    second = batch.run_film_migration_batch(
        storage, apply=True, accept_warnings=True, include_ids=True)
    item = _project(second, "legacy-resume")
    assert item["terminal_status"] in {"MIGRATED", "MIGRATED_WITH_WARNINGS"}, item
    assert (project / fd.FILM_NAME).read_bytes() == film_bytes
    assert ProjectVersionStore("legacy-resume").versions()


def test_batch_resume_refuses_user_edited_film(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _write_composition_project(storage, "legacy-user-edit")
    _create_db(storage, ("legacy-user-edit",))
    original_ensure = batch._ensure_history_locked

    def fail_history(project_id):
        raise batch.BatchMigrationError("HISTORY_SNAPSHOT_FAILED", "injected")

    monkeypatch.setattr(batch, "_ensure_history_locked", fail_history)
    first = batch.run_film_migration_batch(
        storage, apply=True, accept_warnings=True, include_ids=True)
    assert _project(first, "legacy-user-edit")["terminal_status"] == "BLOCKED"
    film_path = project / fd.FILM_NAME
    marker = json.loads((project / fd.MIGRATION_NAME).read_text(encoding="utf-8"))
    marker_revision = marker["document_revision"]
    assert fd.read_project_film("legacy-user-edit")["rev"] == marker_revision
    assert ProjectVersionStore("legacy-user-edit").versions() == []

    # The user edits film.html after the failed History save, before the retry.
    _rewrite_film_at(project, "0.25")
    edited_bytes = film_path.read_bytes()
    edited_revision = fd.read_project_film("legacy-user-edit")["rev"]
    assert edited_revision != marker_revision

    monkeypatch.setattr(batch, "_ensure_history_locked", original_ensure)
    second = batch.run_film_migration_batch(
        storage, apply=True, accept_warnings=True, include_ids=True)
    item = _project(second, "legacy-user-edit")

    assert item["terminal_status"] == "BLOCKED"
    assert item["reason_code"] == "MIGRATION_FILM_REVISION_CHANGED"
    assert "history_version_id" not in item
    assert film_path.read_bytes() == edited_bytes
    assert fd.read_project_film("legacy-user-edit")["rev"] == edited_revision
    assert ProjectVersionStore("legacy-user-edit").versions() == []


def test_batch_isolates_failures_and_reports_missing_assets(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _write_composition_project(storage, "legacy-ok")
    missing = _write_composition_project(storage, "legacy-missing")
    (missing / "assets" / "still.png").unlink()
    bad = storage / "legacy-invalid"
    (bad / "plans").mkdir(parents=True)
    (bad / "plans" / "composition.json").write_bytes(b"not-json")
    _create_db(storage, ("legacy-ok", "legacy-missing", "legacy-invalid"))

    result = batch.run_film_migration_batch(
        storage, apply=True, accept_warnings=True, include_ids=True)

    assert _project(result, "legacy-ok")["terminal_status"] in {
        "MIGRATED", "MIGRATED_WITH_WARNINGS"}
    assert _project(result, "legacy-missing")["terminal_status"] == "MISSING_ASSET", _project(result, "legacy-missing")
    assert _project(result, "legacy-invalid")["terminal_status"] == "INVALID_SOURCE"
    assert sum(result["terminal_state_counts"].values()) == 3
    assert _project(result, "legacy-ok")["project_id"] == "legacy-ok"


def test_batch_report_hides_project_ids_by_default(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _write_composition_project(storage, "legacy-hidden")
    _create_db(storage, ("legacy-hidden",))

    result = batch.run_film_migration_batch(storage, apply=False)

    assert result["projects"]
    assert all("project_id" not in item for item in result["projects"])
    assert all(item.get("project_token") for item in result["projects"])


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*")) if path.is_file()
    }


def _rewrite_film_at(project: Path, value: str) -> None:
    document = fd.read_project_film(project.name)["doc"]
    for track in document["tracks"]:
        for clip in track["clips"]:
            if "at" in clip.get("attrs", {}):
                clip["attrs"]["at"] = value
                (project / fd.FILM_NAME).write_text(
                    fd.serialize_film(document), encoding="utf-8")
                return
    raise AssertionError("generated film has no clip with an at attribute")


def test_batch_history_head_tracks_current_film_and_reuses_exact_snapshot(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _write_composition_project(storage, "legacy-head")
    _create_db(storage, ("legacy-head",))

    first = batch.run_film_migration_batch(
        storage, apply=True, accept_warnings=True, include_ids=True)
    first_head = _project(first, "legacy-head")["history_version_id"]
    store = ProjectVersionStore("legacy-head")
    assert store.head() == first_head

    _rewrite_film_at(project, "0.25")
    manual = project_history.save_project_version("legacy-head", label="manual edit")
    assert manual["version_id"] != first_head
    versions_after_manual = len(ProjectVersionStore("legacy-head").versions())

    # The film changes again without a History save: HEAD no longer represents
    # the current FilmDocument, so _ensure_history must create a new version.
    _rewrite_film_at(project, "0.5")
    current = fd.read_project_film("legacy-head")
    current_sha = hashlib.sha256((project / fd.FILM_NAME).read_bytes()).hexdigest()
    with project_lock("legacy-head"):
        version_id, verify = batch._ensure_history_locked("legacy-head")

    assert version_id != manual["version_id"]
    assert version_id == ProjectVersionStore("legacy-head").head()
    manifest = ProjectVersionStore("legacy-head").load(version_id)
    assert manifest["film_revision"] == current["rev"]
    assert manifest["film_sha256"] == current_sha
    assert verify["problems"] == [] and verify["git_problems"] == []
    assert len(ProjectVersionStore("legacy-head").versions()) == versions_after_manual + 1

    with project_lock("legacy-head"):
        reused, _ = batch._ensure_history_locked("legacy-head")
    assert reused == version_id
    assert len(ProjectVersionStore("legacy-head").versions()) == versions_after_manual + 1


def test_batch_holds_project_lock_across_initialize_and_history(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _write_composition_project(storage, "legacy-atomic")
    _create_db(storage, ("legacy-atomic",))

    history_entered = threading.Event()
    release_history = threading.Event()
    writer_attempted = threading.Event()
    writer_acquired = threading.Event()
    original_ensure = batch._ensure_history_locked

    def blocking_ensure(project_id):
        history_entered.set()
        assert release_history.wait(15), "test did not release the migration"
        return original_ensure(project_id)

    original_save = project_history.save_project_version

    def tracking_save(project_id, *, label=None):
        writer_attempted.set()
        saved = original_save(project_id, label=label)
        writer_acquired.set()
        return saved

    monkeypatch.setattr(batch, "_ensure_history_locked", blocking_ensure)
    monkeypatch.setattr(project_history, "save_project_version", tracking_save)

    results: dict[str, dict] = {}
    migration_thread = threading.Thread(
        target=lambda: results.setdefault(
            "batch",
            batch.run_film_migration_batch(
                storage, apply=True, accept_warnings=True, include_ids=True)),
        daemon=True)
    migration_thread.start()
    assert history_entered.wait(30), "migration never reached the History step"

    writer_thread = threading.Thread(
        target=lambda: results.setdefault(
            "writer",
            project_history.save_project_version(
                "legacy-atomic", label="concurrent")),
        daemon=True)
    writer_thread.start()
    assert writer_attempted.wait(10), "concurrent writer never attempted the lock"
    assert not writer_acquired.is_set(), (
        "a History write entered while the migration lock was held")

    release_history.set()
    migration_thread.join(timeout=60)
    writer_thread.join(timeout=60)
    assert not migration_thread.is_alive()
    assert not writer_thread.is_alive()
    assert writer_acquired.is_set()

    assert "batch" in results and results["batch"]["projects"]
    item = _project(results["batch"], "legacy-atomic")
    assert item["terminal_status"] in {"MIGRATED", "MIGRATED_WITH_WARNINGS"}
    version_id = item["history_version_id"]
    store = ProjectVersionStore("legacy-atomic")
    manifest = store.load(version_id)
    current = fd.read_project_film("legacy-atomic")
    assert manifest["film_revision"] == current["rev"]
    assert manifest["film_sha256"] == hashlib.sha256(
        (project / fd.FILM_NAME).read_bytes()).hexdigest()
    assert store.verify()["problems"] == []
    restored = project_history.restore_project_version("legacy-atomic", version_id)
    assert restored["restore_status"] == "COMPLETE"


def test_batch_fails_closed_when_census_is_incomplete(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _write_composition_project(storage, "legacy-partial")
    _create_db(storage, ("legacy-partial",))
    audit = importlib.import_module("tools.audit_film_project_migrations")
    real_run_audit = audit.run_audit

    def fake_census(exit_code):
        def run(storage_root):
            payload, _ = real_run_audit(storage_root)
            payload = dict(payload)
            payload["inventory_complete"] = False
            payload["error_codes"] = ["DATABASE_READ_FAILED"]
            return payload, exit_code
        return run

    before = _tree_bytes(storage)
    for exit_code in (2, 0):
        monkeypatch.setattr(audit, "run_audit", fake_census(exit_code))
        result = batch.run_film_migration_batch(
            storage, apply=True, accept_warnings=True, include_ids=True)
        assert result["status"] == "CENSUS_INCOMPLETE"
        assert result["inventory_complete"] is False
        assert result["terminal_classification_complete"] is False
        assert result["project_count"] == 0
        assert result["projects"] == []
        assert result["census_exit_code"] == exit_code
        assert result["error_codes"] == ["DATABASE_READ_FAILED"]
        assert _tree_bytes(storage) == before


def test_batch_subset_and_unknown_cannot_claim_global_completion(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _write_native_film(storage, "native-scope")
    unreadable = storage / "unknown-source"
    (unreadable / "plans" / "composition.json").mkdir(parents=True)
    _create_db(storage, ("native-scope", "unknown-source"))

    subset = batch.run_film_migration_batch(
        storage, apply=False, include_ids=True, project_ids=["native-scope"])
    assert subset["scope"] == "PARTIAL"
    assert subset["project_count"] == 1
    assert subset["terminal_classification_complete"] is False

    full = batch.run_film_migration_batch(storage, apply=False, include_ids=True)
    assert full["scope"] == "FULL"
    unknown = _project(full, "unknown-source")
    assert unknown["terminal_status"] == "UNKNOWN"
    assert unknown["reason_code"] == "SOURCE_READ_UNVERIFIED"
    assert unknown["plan_status"] == "NOT_A_CANDIDATE"
    assert full["terminal_state_counts"]["UNKNOWN"] == 1
    assert full["planned_state_counts"]["NOT_A_CANDIDATE"] == 2
    assert full["terminal_classification_complete"] is False


def test_batch_storyboard_only_is_blocked_known_unsupported(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    storyboard = storage / "storyboard-only"
    (storyboard / "plans").mkdir(parents=True)
    (storyboard / "plans" / "storyboard.json").write_text("{}", encoding="utf-8")
    _create_db(storage, ("storyboard-only",))

    result = batch.run_film_migration_batch(storage, apply=False, include_ids=True)

    item = _project(result, "storyboard-only")
    assert item["terminal_status"] == "BLOCKED"
    assert item["reason_code"] == "STORYBOARD_ADAPTER_NOT_IN_THIS_BATCH"
    assert item["plan_status"] == "NOT_A_CANDIDATE"
    assert result["unknown_count"] == 0
    assert result["terminal_classification_complete"] is True


def test_batch_blocks_unstable_composition_source(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _write_composition_project(storage, "legacy-unstable-source")
    _create_db(storage, ("legacy-unstable-source",))
    monkeypatch.setattr(
        batch, "_composition_snapshot",
        lambda _project_id: {"state": "UNKNOWN", "code": "FILE_CHANGED_DURING_READ"})

    result = batch.run_film_migration_batch(
        storage, apply=True, accept_warnings=True, include_ids=True)

    item = _project(result, "legacy-unstable-source")
    assert item["terminal_status"] == "BLOCKED"
    assert item["reason_code"] == "SOURCE_COMPOSITION_UNSTABLE"
    assert not (project / fd.FILM_NAME).exists()
    assert not (project / "migration").exists()


def test_batch_rejects_reparse_point_composition(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _write_composition_project(storage, "legacy-reparse")
    composition = project / "plans" / "composition.json"
    audit = importlib.import_module("tools.audit_film_project_migrations")
    real_is_reparse = audit._is_reparse_point
    target_inode = composition.stat().st_ino

    def reparse_only_for_composition(info):
        return real_is_reparse(info) or info.st_ino == target_inode

    monkeypatch.setattr(audit, "_is_reparse_point", reparse_only_for_composition)
    with pytest.raises(batch.BatchMigrationError) as excinfo:
        batch._raw_composition("legacy-reparse")
    assert excinfo.value.code == "SOURCE_COMPOSITION_UNSAFE"
    assert not (project / fd.FILM_NAME).exists()


def test_initialize_source_reread_rejects_unsafe_and_unstable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _write_composition_project(storage, "legacy-reread")
    audit = importlib.import_module("tools.audit_film_project_migrations")

    cases = [
        ("UNSAFE_PATH", "NOT_REGULAR_FILE", "SOURCE_COMPOSITION_UNSAFE"),
        ("UNKNOWN", "FILE_CHANGED_DURING_READ", "SOURCE_COMPOSITION_UNVERIFIED"),
        ("ABSENT", None, "SOURCE_COMPOSITION_MISSING"),
    ]
    for state, code, expected in cases:
        monkeypatch.setattr(
            audit, "_read_snapshot",
            lambda _root, _relative, _state=state, _code=code: {
                "state": _state, "code": _code})
        with pytest.raises(fd.FilmError) as excinfo:
            fd._read_composition_source_snapshot("legacy-reread")
        assert excinfo.value.code == expected

def test_batch_rejects_a_census_root_different_from_the_configured_write_root(
    tmp_path, monkeypatch,
):
    configured_storage = _storage(tmp_path, monkeypatch)
    project_id = "same-project-id"
    configured_project = _write_composition_project(configured_storage, project_id)
    configured_source = configured_project / "plans" / "composition.json"
    configured_bytes = configured_source.read_bytes()

    census_storage = tmp_path / "other-composer-root"
    census_storage.mkdir()
    census_project = _write_composition_project(census_storage, project_id)
    census_source = census_project / "plans" / "composition.json"
    census_bytes = census_source.read_bytes()
    _create_db(census_storage, (project_id,))

    result = batch.run_film_migration_batch(
        census_storage, apply=True, accept_warnings=True, include_ids=True)

    assert result["status"] == "CENSUS_INCOMPLETE"
    assert result["inventory_complete"] is False
    assert result["terminal_classification_complete"] is False
    assert result["project_count"] == 0
    assert result["error_codes"] == ["STORAGE_ROOT_CONFIG_MISMATCH"]
    assert configured_source.read_bytes() == configured_bytes
    assert census_source.read_bytes() == census_bytes
    assert not (configured_project / fd.FILM_NAME).exists()
    assert not (census_project / fd.FILM_NAME).exists()
    assert not (configured_project / "migration").exists()
    assert not (census_project / "migration").exists()


def test_batch_rejects_a_symlink_census_root_before_resolving_it(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _create_db(storage, ())
    alias = tmp_path / "composer-alias"
    try:
        alias.symlink_to(storage, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlink unavailable in this environment: {exc}")

    result = batch.run_film_migration_batch(alias, apply=True)

    assert result["status"] == "CENSUS_INCOMPLETE"
    assert result["inventory_complete"] is False
    assert result["terminal_classification_complete"] is False
    assert result["error_codes"] == ["STORAGE_ROOT_ARGUMENT_UNSAFE"]
    assert not (storage / "migration").exists()

@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS junction acceptance")
def test_batch_rejects_a_junction_census_root_before_resolving_it(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _create_db(storage, ())
    junction = tmp_path / "composer-junction"
    created = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(storage)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert created.returncode == 0, (
        f"junction creation failed: {created.stdout} {created.stderr}"
    )

    try:
        result = batch.run_film_migration_batch(junction, apply=True)
        assert result["status"] == "CENSUS_INCOMPLETE"
        assert result["inventory_complete"] is False
        assert result["terminal_classification_complete"] is False
        assert result["error_codes"] == ["STORAGE_ROOT_ARGUMENT_UNSAFE"]
        assert not (storage / "migration").exists()
    finally:
        if junction.exists():
            junction.rmdir()

