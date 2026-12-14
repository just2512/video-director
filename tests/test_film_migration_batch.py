from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from video_director import film_document as fd
from video_director import film_migration_batch as batch
from video_director import project_history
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
    before_sha = __import__("hashlib").sha256(source_path.read_bytes()).hexdigest()

    result = batch.run_film_migration_batch(
        storage, apply=True, accept_warnings=True, include_ids=True)

    migrated = _project(result, "legacy-raw")
    assert migrated["terminal_status"] in {"MIGRATED", "MIGRATED_WITH_WARNINGS"}, migrated
    assert migrated["source_sha256"] == before_sha
    archive = project / "migration" / "source-composition.json"
    assert archive.read_bytes() == raw
    assert __import__("hashlib").sha256(archive.read_bytes()).hexdigest() == before_sha
    assert source_path.read_bytes() == raw
    migration = json.loads((project / fd.MIGRATION_NAME).read_text(encoding="utf-8"))
    assert migration["batch"] == batch.BATCH_ID
    assert migration["source_snapshot_sha256"] == before_sha
    assert fd.read_project_film("legacy-raw")["exists"] is True
    versions = ProjectVersionStore("legacy-raw").versions()
    assert versions
    verify = ProjectVersionStore("legacy-raw").verify()
    assert verify["problems"] == [] and verify["git_problems"] == []
    film_before_restore = (project / fd.FILM_NAME).read_bytes()
    _original = project / "film.html"
    _original.write_text(
        '<!doctype html><html><body><section id="video-main" data-label="x">'
        '<img id="c" src="assets/still.png#t=0,1" at="0"></section></body></html>',
        encoding="utf-8")
    restored = project_history.restore_project_version(
        "legacy-raw", versions[0]["version_id"])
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
    original_ensure = batch._ensure_history

    def fail_history(project_id):
        raise batch.BatchMigrationError("HISTORY_SNAPSHOT_FAILED", "injected")

    monkeypatch.setattr(batch, "_ensure_history", fail_history)
    first = batch.run_film_migration_batch(
        storage, apply=True, accept_warnings=True, include_ids=True)
    assert _project(first, "legacy-resume")["terminal_status"] == "BLOCKED"
    assert (project / fd.FILM_NAME).exists()
    film_bytes = (project / fd.FILM_NAME).read_bytes()

    monkeypatch.setattr(batch, "_ensure_history", original_ensure)
    second = batch.run_film_migration_batch(
        storage, apply=True, accept_warnings=True, include_ids=True)
    item = _project(second, "legacy-resume")
    assert item["terminal_status"] in {"MIGRATED", "MIGRATED_WITH_WARNINGS"}, item
    assert (project / fd.FILM_NAME).read_bytes() == film_bytes
    assert ProjectVersionStore("legacy-resume").versions()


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
