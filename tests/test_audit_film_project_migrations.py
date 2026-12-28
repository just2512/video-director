from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "tools" / "audit_film_project_migrations.py"


def _create_db(root: Path, project_ids: tuple[str, ...] = ()) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    database = root / "composer.db"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE projects ("
            "project_id TEXT PRIMARY KEY, script TEXT NOT NULL DEFAULT '', "
            "params_json TEXT NOT NULL DEFAULT '{}', stage TEXT NOT NULL DEFAULT 'CREATED', "
            "created_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL DEFAULT 0)"
        )
        connection.executemany(
            "INSERT INTO projects(project_id) VALUES (?)",
            [(project_id,) for project_id in project_ids],
        )
    return database


def _create_wal_db(root: Path, project_ids: tuple[str, ...]) -> sqlite3.Connection:
    """Create a WAL-mode database with committed, uncheckpointed rows.

    The returned connection must stay open; closing it may checkpoint and
    remove the WAL that the test is about to exercise.
    """
    root.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(root / "composer.db")
    result = connection.execute("PRAGMA journal_mode=WAL").fetchone()
    assert result is not None and str(result[0]).lower() == "wal"
    connection.execute("PRAGMA wal_autocheckpoint=0")
    connection.execute(
        "CREATE TABLE projects ("
        "project_id TEXT PRIMARY KEY, script TEXT NOT NULL DEFAULT '', "
        "params_json TEXT NOT NULL DEFAULT '{}', stage TEXT NOT NULL DEFAULT 'CREATED', "
        "created_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL DEFAULT 0)"
    )
    connection.executemany(
        "INSERT INTO projects(project_id) VALUES (?)",
        [(project_id,) for project_id in project_ids],
    )
    connection.commit()
    wal = root / "composer.db-wal"
    assert wal.is_file() and wal.stat().st_size > 0
    return connection


def _source_states(root: Path, names: tuple[str, ...]) -> dict[str, tuple[int, int, int] | None]:
    states: dict[str, tuple[int, int, int] | None] = {}
    for name in names:
        path = root / name
        try:
            info = path.stat()
        except FileNotFoundError:
            states[name] = None
        else:
            states[name] = (int(info.st_size), int(info.st_mtime_ns), int(info.st_ino))
    return states


def _composition_bytes() -> bytes:
    payload = {
        "project": {"title": "private fixture title", "width": 1080, "height": 1920,
                    "fps": 30, "duration": 1.0},
        "scenes": [
            {"id": "scene-1", "start": 0.0, "duration": 1.0,
             "text": "private fixture narration",
             "layers": [{"type": "image", "asset_id": "fixture-asset",
                         "start": 0.0, "duration": 1.0}]}
        ],
        "audio": [],
        "watermarks": [],
    }
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _film_bytes(src: str = "assets/present.png#t=0,1") -> bytes:
    html = (
        '<!doctype html><html><head><meta charset="utf-8"></head><body>'
        '<section id="video-main" data-label="主画面">'
        f'<img id="fixture-clip" src="{src}" at="0">'
        '</section></body></html>'
    )
    return html.encode("utf-8")


def _make_composition_project(root: Path, project_id: str = "web-legacy-01") -> Path:
    project = root / project_id
    plans = project / "plans"
    plans.mkdir(parents=True)
    (plans / "composition.json").write_bytes(_composition_bytes())
    return project


def _make_native_film_project(root: Path, project_id: str = "web-native-01",
                              src: str = "assets/present.png#t=0,1") -> Path:
    project = root / project_id
    (project / "assets").mkdir(parents=True)
    (project / "assets" / "present.png").write_bytes(b"fixture-image")
    (project / "film.html").write_bytes(_film_bytes(src))
    return project


def _run(root: Path, *extra: str, env: dict[str, str] | None = None) -> tuple[subprocess.CompletedProcess[str], dict]:
    process_env = os.environ.copy()
    process_env.pop("VIDEO_DIRECTOR_RUN_TEMP", None)
    explicit_run_temp = bool(env and env.get("VIDEO_DIRECTOR_RUN_TEMP"))
    if env:
        process_env.update(env)
    owned_run_temp = None
    if not explicit_run_temp:
        # The audited database now requires an isolated snapshot directory.
        # Tests get their own run temp unless they pass one explicitly.
        owned_run_temp = Path(tempfile.mkdtemp(prefix="b3-run-temp-"))
        process_env["VIDEO_DIRECTOR_RUN_TEMP"] = str(owned_run_temp)
    try:
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--storage-root", str(root), *extra],
            cwd=REPO_ROOT,
            env=process_env,
            text=True,
            capture_output=True,
            check=False,
        )
    finally:
        if owned_run_temp is not None:
            shutil.rmtree(owned_run_temp, ignore_errors=True)
    if not result.stdout.strip():
        return result, {}
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"auditor did not emit JSON: exit={result.returncode} stdout={result.stdout!r} "
            f"stderr={result.stderr!r}"
        ) from exc
    return result, payload


def _project(payload: dict, project_id: str) -> dict:
    return next(item for item in payload["projects"] if item["project_id"] == project_id)


def test_composition_only_project_is_reported_as_pending_candidate_not_fake_terminal_state(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-legacy-01",))
    _make_composition_project(root)

    result, payload = _run(root)

    assert result.returncode == 0
    item = _project(payload, "web-legacy-01")
    assert item["composition_state"] == "VALID"
    assert item["inventory_state"] == "LEGACY_COMPOSITION_CANDIDATE"
    assert item["terminal_status"] == "BLOCKED"
    assert item["reason_code"] == "MIGRATION_NOT_YET_RUN"
    assert payload["pending_migration_count"] == 1
    assert payload["terminal_state_counts"]["BLOCKED"] == 1
    assert payload["unknown_count"] == 0
    assert payload["terminal_classification_complete"] is True


def test_native_film_document_is_classified_only_after_parse_and_asset_check(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-native-01",))
    _make_native_film_project(root)

    result, payload = _run(root)

    assert result.returncode == 0
    item = _project(payload, "web-native-01")
    assert item["film_state"] == "VALID"
    assert item["source_format"] == "FILM_DOCUMENT"
    assert item["terminal_status"] == "ALREADY_FILM"
    assert item["film_sha256"]
    assert item["film_revision"]
    assert item["asset_reference_count"] == 1
    assert item["missing_asset_count"] == 0


def test_native_film_keeps_already_film_and_b1_closure_finds_nested_css_assets(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-native-missing-asset",))
    project = _make_native_film_project(root, "web-native-missing-asset", "assets/missing.png#t=0,1")
    film_path = project / "film.html"
    html = film_path.read_text(encoding="utf-8")
    film_path.write_text(
        html.replace("</head>", '<link rel="stylesheet" href="assets/theme.css"></head>'),
        encoding="utf-8",
    )
    (project / "assets" / "theme.css").write_text(
        '.hero { background-image: url("missing-background.png"); }', encoding="utf-8"
    )

    result, payload = _run(root)

    assert result.returncode == 0
    item = _project(payload, "web-native-missing-asset")
    assert item["missing_asset_count"] == 2
    assert item["asset_closure_state"] == "VALID"
    assert item["asset_closure_node_count"] >= 3
    # The plan's exclusive-state precedence keeps a native FilmDocument
    # ALREADY_FILM; missing dependencies remain visible in the issue counters.
    assert item["terminal_status"] == "ALREADY_FILM"


@pytest.mark.parametrize(
    ("warnings", "expected"),
    [
        ([], "MIGRATED"),
        (["unsupported legacy field archived"], "MIGRATED_WITH_WARNINGS"),
    ],
)
def test_migration_status_requires_matching_document_revision_and_source_archive(
    tmp_path, warnings, expected
):
    root = tmp_path / "composer"
    _create_db(root, ("web-migrated-01",))
    project = root / "web-migrated-01"
    (project / "plans").mkdir(parents=True)
    project_source = _composition_bytes()
    (project / "plans" / "composition.json").write_bytes(project_source)
    (project / "plans" / "composition_version.json").write_text(
        json.dumps({"version": 4}), encoding="utf-8"
    )
    (project / "film.html").write_bytes(_film_bytes())
    (project / "assets").mkdir()
    (project / "assets" / "present.png").write_bytes(b"fixture-image")
    (project / "migration").mkdir()
    source = project_source
    (project / "migration" / "source-composition.json").write_bytes(source)
    from video_director.film_document import revision_of

    film_text = (project / "film.html").read_bytes().decode("utf-8")
    source_sha = hashlib.sha256(source).hexdigest()
    marker = {
        "format": "video-director-film-migration/1",
        "source_composition_version": 4,
        "selected_variant_id": None,
        "warnings": warnings,
        "document_revision": revision_of(film_text),
        "source_snapshot_path": "migration/source-composition.json",
        "source_snapshot_sha256": source_sha,
        "source_archive": {
            "path": "migration/source-composition.json",
            "sha256": source_sha,
            "status": "written",
        },
    }
    (project / "film-migration.json").write_text(
        json.dumps(marker), encoding="utf-8"
    )

    result, payload = _run(root)

    assert result.returncode == 0
    item = _project(payload, "web-migrated-01")
    assert item["terminal_status"] == expected
    assert item["source_archive_verified"] is True
    assert item["warning_count"] == len(warnings)


@pytest.mark.parametrize("manifest_digest", [None, "matching", "mismatched"])
@pytest.mark.parametrize("history_shape", ["pinned_ref", "head_ref_only", "broken_ref"])
def test_migration_document_revision_can_be_proven_by_readonly_history_snapshot(
        tmp_path, monkeypatch, manifest_digest, history_shape):
    from types import SimpleNamespace

    from tools import audit_film_project_migrations as auditor
    from video_director import history_git_store, history_manifest
    from video_director.film_document import revision_of
    from video_director.project_version_store import ProjectVersionStore

    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project = storage / "web-migrated-edited-film"
    project.mkdir(parents=True)
    source = _composition_bytes()
    source_sha = hashlib.sha256(source).hexdigest()
    (project / "plans").mkdir()
    (project / "plans" / "composition.json").write_bytes(source)
    (project / "migration").mkdir()
    (project / "migration" / "source-composition.json").write_bytes(source)
    (project / "assets").mkdir()
    (project / "assets" / "present.png").write_bytes(b"fixture-image")

    migration_film = _film_bytes()
    current_film = migration_film.replace(
        'data-label="主画面"'.encode(),
        'data-label="主画面 edited"'.encode(),
    )
    (project / "film.html").write_bytes(current_film)
    old_revision = revision_of(migration_film.decode("utf-8"))
    current_revision = revision_of(current_film.decode("utf-8"))
    assert old_revision != current_revision

    digest = hashlib.sha256(migration_film).hexdigest()
    object_dir = project / ".video-director" / "history" / "objects"
    object_dir.mkdir(parents=True)
    (object_dir / digest).write_bytes(migration_film)
    marker = {
        "format": "video-director-film-migration/1",
        "source_composition_version": 1,
        "selected_variant_id": None,
        "warnings": [],
        "document_revision": old_revision,
        "source_snapshot_path": "migration/source-composition.json",
        "source_snapshot_sha256": source_sha,
        "source_archive": {
            "path": "migration/source-composition.json",
            "sha256": source_sha,
            "status": "written",
        },
    }
    marker_text = json.dumps(marker)
    (project / "film-migration.json").write_text(marker_text, encoding="utf-8")

    commit_id = "a" * 40
    manifest = {
        "film_revision": old_revision,
        "entries": [{
            "ref": "film.html", "kind": "object", "sha256": digest,
            "cas": digest, "size_bytes": len(migration_film),
        }],
    }
    if manifest_digest == "matching":
        manifest["film_sha256"] = digest
    elif manifest_digest == "mismatched":
        manifest["film_sha256"] = "0" * 64
    fake_git_dir = tmp_path / "existing-history-git"
    monkeypatch.setattr(
        ProjectVersionStore, "existing_git_dir",
        lambda self: fake_git_dir,
    )
    monkeypatch.setattr(
        ProjectVersionStore, "load_existing",
        lambda self, version_id: manifest if version_id == commit_id else {},
    )
    monkeypatch.setattr(
        history_git_store, "list_refs",
        lambda git_dir, work_tree: (
            {} if history_shape == "head_ref_only"
            else {
                "refs/heads/version/initial": commit_id,
                **({"refs/heads/version/corrupt": "b" * 40}
                   if history_shape == "broken_ref" else {}),
            }
        ),
    )

    def fake_run_git(git_dir, work_tree, *args, check=True):
        if args[:2] == ("show-ref", "--head"):
            if history_shape == "broken_ref":
                return SimpleNamespace(returncode=128, stdout=b"", stderr=b"fatal")
            if history_shape == "head_ref_only":
                output = f"{commit_id} refs/heads/main\n"
            else:
                output = f"{commit_id} refs/heads/version/initial\n"
            return SimpleNamespace(
                returncode=0, stdout=output.encode("ascii"), stderr=b""
            )
        if args[:3] == ("log", "--format=%H", "b" * 40):
            return SimpleNamespace(returncode=1, stdout=b"")
        return SimpleNamespace(
            returncode=0, stdout=(commit_id + "\n").encode("ascii")
        )

    monkeypatch.setattr(history_git_store, "run_git", fake_run_git)
    monkeypatch.setattr(
        history_manifest, "read_head_ref",
        lambda project_id: (commit_id, "ok"),
    )

    result = auditor._inspect_migration_record(
        project, current_revision, json.loads(source.decode("utf-8")),
        1, source_sha, storage_root=storage, project_id="web-migrated-edited-film",
    )

    if manifest_digest == "mismatched" or history_shape == "broken_ref":
        assert result["state"] == "UNKNOWN"
        assert result["code"] == "MIGRATION_DOCUMENT_REVISION_HISTORY_UNVERIFIED"
        assert result["document_revision_history_verified"] is False
        reasons = result["document_revision_history_reason_codes"]
        if manifest_digest == "mismatched":
            assert "HISTORY_FILM_OBJECT_REFERENCE_INVALID" in reasons
        if history_shape == "broken_ref":
            assert "HISTORY_REFS_UNREADABLE" in reasons
    else:
        assert result["state"] == "VALID"
        assert result["document_revision_matches_current"] is False
        assert result["document_revision_history_verified"] is True
        assert result["document_revision_history_reason_codes"] == []
    # The audit may read historical bytes, but cannot rewrite project state.
    assert (project / "film.html").read_bytes() == current_film
    assert (project / "film-migration.json").read_text(encoding="utf-8") == marker_text
    assert (object_dir / digest).read_bytes() == migration_film


@pytest.mark.parametrize("history_case", ["valid", "corrupt_later_snapshot", "revision_not_retained"])
def test_migration_document_revision_requires_complete_real_pinned_history(
        tmp_path, monkeypatch, history_case):
    from tools import audit_film_project_migrations as auditor
    from video_director import film_document as fd
    from video_director.project_version_store import ProjectVersionStore

    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "web-migrated-real-history"
    project = _make_native_film_project(storage, project_id)

    store = ProjectVersionStore(project_id)
    migration_film = _film_bytes()
    (project / "film.html").write_bytes(migration_film)
    migration_revision = fd.revision_of(migration_film.decode("utf-8"))
    saved = store.save(label="migration-time")
    assert saved["film_revision"] == migration_revision
    assert saved["entries"]

    current_film = migration_film.replace(
        'data-label="主画面"'.encode(),
        b'data-label="edited after migration"',
    )
    (project / "film.html").write_bytes(current_film)
    current_revision = fd.revision_of(current_film.decode("utf-8"))
    assert current_revision != migration_revision

    marker_revision = migration_revision
    if history_case == "revision_not_retained":
        # The marker revision is syntactically valid but no version has ever
        # recorded these bytes. Absence of a retained snapshot is not proof of
        # a false marker, so the audit must report UNKNOWN.
        unrecorded_film = current_film.replace(
            b"edited after migration", b"not recorded in history"
        )
        marker_revision = fd.revision_of(unrecorded_film.decode("utf-8"))
    elif history_case == "corrupt_later_snapshot":
        later = store.save(label="edited-after-migration")
        film_entry = next(
            entry for entry in later["entries"] if entry.get("ref") == "film.html"
        )
        history_root = project / ".video-director" / "history"
        object_dir = history_root / "objects"
        if film_entry["kind"] == "media":
            object_dir = object_dir / "media"
        (object_dir / film_entry["cas"]).write_bytes(b"corrupt-cas")

    source = _composition_bytes()
    source_sha = hashlib.sha256(source).hexdigest()
    (project / "plans").mkdir()
    (project / "plans" / "composition.json").write_bytes(source)
    (project / "migration").mkdir()
    (project / "migration" / "source-composition.json").write_bytes(source)
    marker = {
        "format": "video-director-film-migration/1",
        "source_composition_version": 1,
        "selected_variant_id": None,
        "warnings": [],
        "document_revision": marker_revision,
        "source_snapshot_path": "migration/source-composition.json",
        "source_snapshot_sha256": source_sha,
        "source_archive": {
            "path": "migration/source-composition.json",
            "sha256": source_sha,
            "status": "written",
        },
    }
    marker_text = json.dumps(marker)
    (project / "film-migration.json").write_text(marker_text, encoding="utf-8")

    history_root = project / ".video-director" / "history"
    before_history = {
        path.relative_to(history_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in history_root.rglob("*") if path.is_file()
    }
    before_film = (project / "film.html").read_bytes()
    before_marker = (project / "film-migration.json").read_bytes()
    result = auditor._inspect_migration_record(
        project, current_revision, json.loads(source.decode("utf-8")),
        1, source_sha, storage_root=storage, project_id=project_id,
    )
    after_history = {
        path.relative_to(history_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in history_root.rglob("*") if path.is_file()
    }

    if history_case == "valid":
        assert result["state"] == "VALID"
        assert result["document_revision_matches_current"] is False
        assert result["document_revision_history_verified"] is True
        assert result["document_revision_history_reason_codes"] == []
    else:
        assert result["state"] == "UNKNOWN"
        assert result["code"] == "MIGRATION_DOCUMENT_REVISION_HISTORY_UNVERIFIED"
        assert result["document_revision_matches_current"] is False
        assert result["document_revision_history_verified"] is False
        reasons = result["document_revision_history_reason_codes"]
        if history_case == "corrupt_later_snapshot":
            assert "HISTORY_FILM_OBJECT_UNAVAILABLE" in reasons
        if history_case == "revision_not_retained":
            assert reasons == ["HISTORY_REVISION_NOT_RETAINED"]
    assert after_history == before_history
    assert (project / "film.html").read_bytes() == before_film
    assert (project / "film-migration.json").read_bytes() == before_marker

def test_migration_document_revision_rejects_real_malformed_loose_ref(
        tmp_path, monkeypatch):
    from tools import audit_film_project_migrations as auditor
    from video_director import film_document as fd
    from video_director import history_git_store
    from video_director.project_version_store import ProjectVersionStore

    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "web-migrated-real-corrupt-ref"
    project = _make_native_film_project(storage, project_id)

    store = ProjectVersionStore(project_id)
    migration_film = _film_bytes()
    (project / "film.html").write_bytes(migration_film)
    migration_revision = fd.revision_of(migration_film.decode("utf-8"))
    saved = store.save(label="migration-time")
    assert saved["film_revision"] == migration_revision

    current_film = migration_film.replace(
        'data-label="主画面"'.encode(),
        b'data-label="edited after migration"',
    )
    (project / "film.html").write_bytes(current_film)
    current_revision = fd.revision_of(current_film.decode("utf-8"))
    assert current_revision != migration_revision

    source = _composition_bytes()
    source_sha = hashlib.sha256(source).hexdigest()
    (project / "plans").mkdir()
    (project / "plans" / "composition.json").write_bytes(source)
    (project / "migration").mkdir()
    (project / "migration" / "source-composition.json").write_bytes(source)
    marker = {
        "format": "video-director-film-migration/1",
        "source_composition_version": 1,
        "selected_variant_id": None,
        "warnings": [],
        "document_revision": migration_revision,
        "source_snapshot_path": "migration/source-composition.json",
        "source_snapshot_sha256": source_sha,
        "source_archive": {
            "path": "migration/source-composition.json",
            "sha256": source_sha,
            "status": "written",
        },
    }
    (project / "film-migration.json").write_text(json.dumps(marker), encoding="utf-8")

    git_dir = project / ".video-director" / "history" / "git"
    native_head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    assert native_head.startswith("ref: refs/heads/")
    assert not (git_dir / native_head[len("ref: "):]).exists()
    assert (git_dir / "refs" / "heads" / "main").is_file()

    def inspect():
        return auditor._inspect_migration_record(
            project, current_revision, json.loads(source.decode("utf-8")),
            1, source_sha, storage_root=storage, project_id=project_id,
        )

    legal = inspect()
    assert legal["state"] == "VALID"
    assert legal["document_revision_matches_current"] is False
    assert legal["document_revision_history_verified"] is True

    corrupt_name = "refs/heads/version/" + ("f" * 40)
    corrupt_ref = git_dir / "refs" / "heads" / "version" / ("f" * 40)
    corrupt_ref.write_text("not-a-commit", encoding="utf-8")
    for_each = history_git_store.run_git(
        git_dir, project, "for-each-ref", "--format=%(refname)", check=False)
    assert for_each.returncode == 0
    assert corrupt_name not in for_each.stdout.decode("utf-8")
    show_ref = history_git_store.run_git(
        git_dir, project, "show-ref", "--head", check=False)
    assert show_ref.returncode != 0

    history_root = project / ".video-director" / "history"
    before_history = {
        path.relative_to(history_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in history_root.rglob("*") if path.is_file()
    }
    before_film = (project / "film.html").read_bytes()
    before_marker = (project / "film-migration.json").read_bytes()
    result = inspect()
    after_history = {
        path.relative_to(history_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in history_root.rglob("*") if path.is_file()
    }

    assert result["state"] == "UNKNOWN"
    assert result["code"] == "MIGRATION_DOCUMENT_REVISION_HISTORY_UNVERIFIED"
    assert result["document_revision_matches_current"] is False
    assert result["document_revision_history_verified"] is False
    assert after_history == before_history
    assert (project / "film.html").read_bytes() == before_film
    assert (project / "film-migration.json").read_bytes() == before_marker


def test_migration_document_revision_without_history_proof_is_unknown(tmp_path):
    from video_director.film_document import revision_of

    root = tmp_path / "composer"
    project_id = "web-migrated-no-history-proof"
    _create_db(root, (project_id,))
    project = root / project_id
    plans = project / "plans"
    plans.mkdir(parents=True)
    source = _composition_bytes()
    source_sha = hashlib.sha256(source).hexdigest()
    (plans / "composition.json").write_bytes(source)
    (plans / "composition_version.json").write_text(
        json.dumps({"version": 1}), encoding="utf-8"
    )
    (project / "assets").mkdir()
    (project / "assets" / "present.png").write_bytes(b"fixture-image")
    migration_film = _film_bytes()
    current_film = migration_film.replace(
        'data-label="主画面"'.encode(),
        'data-label="主画面 edited"'.encode(),
    )
    (project / "film.html").write_bytes(current_film)
    (project / "migration").mkdir()
    (project / "migration" / "source-composition.json").write_bytes(source)
    (project / "film-migration.json").write_text(json.dumps({
        "format": "video-director-film-migration/1",
        "source_composition_version": 1,
        "selected_variant_id": None,
        "warnings": [],
        "document_revision": revision_of(migration_film.decode("utf-8")),
        "source_snapshot_path": "migration/source-composition.json",
        "source_snapshot_sha256": source_sha,
        "source_archive": {
            "path": "migration/source-composition.json",
            "sha256": source_sha,
            "status": "written",
        },
    }), encoding="utf-8")

    _result, payload = _run(
        root, env={"VIDEO_DIRECTOR_STORAGE_ROOT": str(root)}
    )

    item = _project(payload, project_id)
    assert item["terminal_status"] == "UNKNOWN"
    assert item["reason_code"] == "MIGRATION_DOCUMENT_REVISION_HISTORY_UNVERIFIED"
    assert item["migration_document_revision_history_reason_codes"] == [
        "HISTORY_STORE_MISSING"
    ]
    assert payload["unknown_count"] == 1
    # A failed proof is read-only: it must not initialize a new History store.
    assert not (project / ".video-director").exists()


@pytest.mark.parametrize(
    ("layout", "expected"),
    [
        ("missing_root", "HISTORY_STORE_MISSING"),
        ("missing_history", "HISTORY_STORE_MISSING"),
        ("missing_git", "HISTORY_STORE_MISSING"),
        ("marker_file", "HISTORY_STORE_PATH_INVALID"),
        ("history_file", "HISTORY_STORE_PATH_INVALID"),
        ("git_file", "HISTORY_STORE_PATH_INVALID"),
        ("head_missing", "HISTORY_STORE_HEAD_MISSING"),
        ("head_directory", "HISTORY_STORE_HEAD_INVALID"),
    ],
)
def test_history_store_preflight_reports_specific_path_free_reasons(
        tmp_path, layout, expected):
    from tools import audit_film_project_migrations as auditor

    project = tmp_path / "project"
    project.mkdir()
    marker = project / ".video-director"
    history = marker / "history"
    git_dir = history / "git"

    if layout != "missing_root":
        if layout == "marker_file":
            marker.write_text("not a directory", encoding="utf-8")
        else:
            marker.mkdir()
    if layout not in {"missing_root", "marker_file", "missing_history"}:
        if layout == "history_file":
            history.write_text("not a directory", encoding="utf-8")
        else:
            history.mkdir()
    if layout not in {
        "missing_root", "marker_file", "missing_history", "history_file", "missing_git",
    }:
        if layout == "git_file":
            git_dir.write_text("not a directory", encoding="utf-8")
        else:
            git_dir.mkdir()
    if layout == "head_directory":
        (git_dir / "HEAD").mkdir()

    before = {
        path.relative_to(project).as_posix(): (
            path.lstat().st_mode, path.lstat().st_size, path.lstat().st_mtime_ns
        )
        for path in project.rglob("*")
    }
    assert auditor._history_store_unavailable_reason(project) == expected
    after = {
        path.relative_to(project).as_posix(): (
            path.lstat().st_mode, path.lstat().st_size, path.lstat().st_mtime_ns
        )
        for path in project.rglob("*")
    }
    assert after == before


def test_history_store_preflight_rejects_reparse_paths_without_following_them(
        tmp_path):
    from tools import audit_film_project_migrations as auditor

    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = project / ".video-director"
    try:
        marker.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks are unavailable on this runner")

    assert auditor._history_store_unavailable_reason(project) == (
        "HISTORY_STORE_PATH_UNSAFE"
    )
    assert list(outside.iterdir()) == []


def test_history_store_preflight_rejects_reparse_head_without_following_it(
        tmp_path):
    from tools import audit_film_project_migrations as auditor

    project = tmp_path / "project"
    git_dir = project / ".video-director" / "history" / "git"
    git_dir.mkdir(parents=True)
    outside_head = tmp_path / "outside-head"
    outside_head.write_text("ref: refs/heads/main", encoding="utf-8")
    try:
        (git_dir / "HEAD").symlink_to(outside_head)
    except (OSError, NotImplementedError):
        pytest.skip("file symlinks are unavailable on this runner")

    assert auditor._history_store_unavailable_reason(project) == (
        "HISTORY_STORE_HEAD_UNSAFE"
    )
    assert outside_head.read_text(encoding="utf-8") == "ref: refs/heads/main"



@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS junction acceptance")
def test_history_store_preflight_rejects_ntfs_junction_without_following_target(
        tmp_path):
    from tools import audit_film_project_migrations as auditor

    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside-history"
    outside.mkdir()
    junction = project / ".video-director"
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"junction creation failed: {result.stdout} {result.stderr}"
    )

    outside_before = {
        path.relative_to(outside).as_posix(): (
            path.lstat().st_mode, path.lstat().st_size, path.lstat().st_mtime_ns
        )
        for path in outside.rglob("*")
    }
    assert auditor._history_store_unavailable_reason(project) == (
        "HISTORY_STORE_PATH_UNSAFE"
    )
    outside_after = {
        path.relative_to(outside).as_posix(): (
            path.lstat().st_mode, path.lstat().st_size, path.lstat().st_mtime_ns
        )
        for path in outside.rglob("*")
    }
    assert outside_after == outside_before



def test_migration_marker_with_stale_composition_revision_is_blocked(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-migrated-stale-version",))
    project = root / "web-migrated-stale-version"
    plans = project / "plans"
    plans.mkdir(parents=True)
    source = _composition_bytes()
    (plans / "composition.json").write_bytes(source)
    (plans / "composition_version.json").write_text(
        json.dumps({"version": 5}), encoding="utf-8"
    )
    (project / "film.html").write_bytes(_film_bytes())
    (project / "assets").mkdir()
    (project / "assets" / "present.png").write_bytes(b"fixture-image")
    (project / "migration").mkdir()
    (project / "migration" / "source-composition.json").write_bytes(source)
    from video_director.film_document import revision_of

    film_text = (project / "film.html").read_bytes().decode("utf-8")
    source_sha = hashlib.sha256(source).hexdigest()
    marker = {
        "format": "video-director-film-migration/1",
        "source_composition_version": 4,
        "selected_variant_id": None,
        "warnings": [],
        "document_revision": revision_of(film_text),
        "source_snapshot_path": "migration/source-composition.json",
        "source_snapshot_sha256": source_sha,
        "source_archive": {"path": "migration/source-composition.json",
                           "sha256": source_sha, "status": "written"},
    }
    (project / "film-migration.json").write_text(json.dumps(marker), encoding="utf-8")

    result, payload = _run(root)

    item = _project(payload, "web-migrated-stale-version")
    assert result.returncode == 0
    assert item["terminal_status"] == "BLOCKED"
    assert item["reason_code"] == "MIGRATION_SOURCE_VERSION_MISMATCH"


def test_migration_archive_must_match_current_persisted_composition_content(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-migrated-stale-source",))
    project = root / "web-migrated-stale-source"
    plans = project / "plans"
    plans.mkdir(parents=True)
    source = _composition_bytes()
    changed = json.loads(source.decode("utf-8"))
    # Change a valid persisted field while keeping the single-scene timeline
    # duration consistent; otherwise this fixture tests INVALID_SOURCE rather
    # than source-archive mismatch.
    changed["project"]["width"] = 720
    (plans / "composition.json").write_text(json.dumps(changed), encoding="utf-8")
    (plans / "composition_version.json").write_text(json.dumps({"version": 4}), encoding="utf-8")
    (project / "film.html").write_bytes(_film_bytes())
    (project / "assets").mkdir()
    (project / "assets" / "present.png").write_bytes(b"fixture-image")
    (project / "migration").mkdir()
    (project / "migration" / "source-composition.json").write_bytes(source)
    from video_director.film_document import revision_of

    film_text = (project / "film.html").read_bytes().decode("utf-8")
    source_sha = hashlib.sha256(source).hexdigest()
    marker = {
        "format": "video-director-film-migration/1",
        "source_composition_version": 4,
        "selected_variant_id": None,
        "warnings": [],
        "document_revision": revision_of(film_text),
        "source_snapshot_path": "migration/source-composition.json",
        "source_snapshot_sha256": source_sha,
        "source_archive": {"path": "migration/source-composition.json",
                           "sha256": source_sha, "status": "written"},
    }
    (project / "film-migration.json").write_text(json.dumps(marker), encoding="utf-8")

    result, payload = _run(root)

    item = _project(payload, "web-migrated-stale-source")
    assert result.returncode == 0
    assert item["terminal_status"] == "BLOCKED"
    assert item["reason_code"] == "MIGRATION_SOURCE_ARCHIVE_CONTENT_MISMATCH"


def test_migration_archive_with_same_json_but_different_bytes_is_normal_drift(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-migrated-whitespace-source",))
    project = root / "web-migrated-whitespace-source"
    plans = project / "plans"
    plans.mkdir(parents=True)
    source = _composition_bytes()
    semantically_same = json.dumps(
        json.loads(source.decode("utf-8")), ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    assert json.loads(source) == json.loads(semantically_same)
    assert source != semantically_same
    (plans / "composition.json").write_bytes(semantically_same)
    (plans / "composition_version.json").write_text(json.dumps({"version": 4}), encoding="utf-8")
    (project / "film.html").write_bytes(_film_bytes())
    (project / "assets").mkdir()
    (project / "assets" / "present.png").write_bytes(b"fixture-image")
    (project / "migration").mkdir()
    (project / "migration" / "source-composition.json").write_bytes(source)
    from video_director.film_document import revision_of

    film_text = (project / "film.html").read_bytes().decode("utf-8")
    source_sha = hashlib.sha256(source).hexdigest()
    marker = {
        "format": "video-director-film-migration/1",
        "source_composition_version": 4,
        "selected_variant_id": None,
        "warnings": [],
        "document_revision": revision_of(film_text),
        "source_snapshot_path": "migration/source-composition.json",
        "source_snapshot_sha256": source_sha,
        "source_archive": {"path": "migration/source-composition.json",
                           "sha256": source_sha, "status": "written"},
    }
    (project / "film-migration.json").write_text(json.dumps(marker), encoding="utf-8")

    result, payload = _run(root)

    item = _project(payload, "web-migrated-whitespace-source")
    assert result.returncode == 0
    # The legacy/UI migration archives a canonical JSON serialization of the
    # exact source object, so byte identity with the original Composition file
    # was never attainable. Semantic equality is the correct provenance proof.
    assert item["terminal_status"] == "MIGRATED"
    assert item["source_archive_verified"] is True
    assert item["source_composition_bytes_match"] is False


def test_raw_byte_archive_with_same_json_but_different_bytes_is_blocked(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-migrated-raw-byte-source",))
    project = root / "web-migrated-raw-byte-source"
    plans = project / "plans"
    plans.mkdir(parents=True)
    source = _composition_bytes()
    semantically_same = json.dumps(
        json.loads(source.decode("utf-8")), ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    assert source != semantically_same
    (plans / "composition.json").write_bytes(semantically_same)
    (plans / "composition_version.json").write_text(json.dumps({"version": 4}), encoding="utf-8")
    (project / "film.html").write_bytes(_film_bytes())
    (project / "assets").mkdir()
    (project / "assets" / "present.png").write_bytes(b"fixture-image")
    (project / "migration").mkdir()
    (project / "migration" / "source-composition.json").write_bytes(source)
    from video_director.film_document import revision_of

    film_text = (project / "film.html").read_bytes().decode("utf-8")
    source_sha = hashlib.sha256(source).hexdigest()
    marker = {
        "format": "video-director-film-migration/1",
        "source_composition_version": 4,
        "selected_variant_id": None,
        "warnings": [],
        "document_revision": revision_of(film_text),
        "source_snapshot_path": "migration/source-composition.json",
        "source_snapshot_sha256": source_sha,
        # A raw-byte archive promises the exact persisted bytes; a later
        # reformat is real provenance loss and must stay BLOCKED.
        "source_archive": {"path": "migration/source-composition.json",
                           "sha256": source_sha, "status": "written",
                           "raw_bytes": True},
    }
    (project / "film-migration.json").write_text(json.dumps(marker), encoding="utf-8")

    result, payload = _run(root)

    item = _project(payload, "web-migrated-raw-byte-source")
    assert result.returncode == 0
    assert item["terminal_status"] == "BLOCKED"
    assert item["reason_code"] == "MIGRATION_SOURCE_ARCHIVE_BYTE_MISMATCH"


def test_schema_invalid_archive_cannot_be_certified_as_migrated(tmp_path):
    root = tmp_path / "composer"
    project_id = "web-migrated-invalid-schema-source"
    _create_db(root, (project_id,))
    project = root / project_id
    plans = project / "plans"
    plans.mkdir(parents=True)
    # Both the current file and the archive are syntactically valid JSON and
    # semantically equal, but neither is a CompositionIR.
    (plans / "composition.json").write_bytes(b"{}")
    (plans / "composition_version.json").write_text(json.dumps({"version": 1}), encoding="utf-8")
    (project / "film.html").write_bytes(_film_bytes())
    (project / "assets").mkdir()
    (project / "assets" / "present.png").write_bytes(b"fixture-image")
    (project / "migration").mkdir()
    archive = b"{}\n"
    (project / "migration" / "source-composition.json").write_bytes(archive)
    from video_director.film_document import revision_of

    film_text = (project / "film.html").read_bytes().decode("utf-8")
    archive_sha = hashlib.sha256(archive).hexdigest()
    marker = {
        "format": "video-director-film-migration/1",
        "source_composition_version": 1,
        "selected_variant_id": None,
        "warnings": [],
        "document_revision": revision_of(film_text),
        "source_snapshot_path": "migration/source-composition.json",
        "source_snapshot_sha256": archive_sha,
        "source_archive": {"path": "migration/source-composition.json",
                           "sha256": archive_sha, "status": "written"},
    }
    (project / "film-migration.json").write_text(json.dumps(marker), encoding="utf-8")

    result, payload = _run(root)

    item = _project(payload, project_id)
    assert result.returncode == 0
    assert item["composition_state"] == "INVALID"
    assert item["terminal_status"] == "BLOCKED"
    assert item["reason_code"] == "MIGRATION_SOURCE_ARCHIVE_INVALID_SCHEMA"


def test_schema_invalid_current_composition_with_valid_archive_is_blocked(tmp_path):
    root = tmp_path / "composer"
    project_id = "web-migrated-invalid-current-source"
    _create_db(root, (project_id,))
    project = root / project_id
    plans = project / "plans"
    plans.mkdir(parents=True)
    # Current source is syntactically valid JSON but not a CompositionIR.
    (plans / "composition.json").write_bytes(b"{}")
    (plans / "composition_version.json").write_text(
        json.dumps({"version": 4}), encoding="utf-8")
    (project / "film.html").write_bytes(_film_bytes())
    (project / "assets").mkdir()
    (project / "assets" / "present.png").write_bytes(b"fixture-image")
    (project / "migration").mkdir()
    archive = _composition_bytes()
    (project / "migration" / "source-composition.json").write_bytes(archive)
    from video_director.film_document import revision_of

    film_text = (project / "film.html").read_bytes().decode("utf-8")
    archive_sha = hashlib.sha256(archive).hexdigest()
    marker = {
        "format": "video-director-film-migration/1",
        "source_composition_version": 4,
        "selected_variant_id": None,
        "warnings": [],
        "document_revision": revision_of(film_text),
        "source_snapshot_path": "migration/source-composition.json",
        "source_snapshot_sha256": archive_sha,
        "source_archive": {"path": "migration/source-composition.json",
                           "sha256": archive_sha, "status": "written"},
    }
    (project / "film-migration.json").write_text(json.dumps(marker), encoding="utf-8")

    result, payload = _run(root)

    item = _project(payload, project_id)
    assert result.returncode == 0
    assert item["composition_state"] == "INVALID"
    assert item["terminal_status"] == "BLOCKED"
    assert item["source_archive_verified"] is False
    assert item["source_composition_bytes_match"] is False


def test_migration_marker_without_current_composition_source_is_blocked(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-migrated-no-source",))
    project = root / "web-migrated-no-source"
    project.mkdir()
    (project / "film.html").write_bytes(_film_bytes())
    (project / "assets").mkdir()
    (project / "assets" / "present.png").write_bytes(b"fixture-image")
    (project / "migration").mkdir()
    source = _composition_bytes()
    (project / "migration" / "source-composition.json").write_bytes(source)
    from video_director.film_document import revision_of

    film_text = (project / "film.html").read_bytes().decode("utf-8")
    source_sha = hashlib.sha256(source).hexdigest()
    marker = {
        "format": "video-director-film-migration/1",
        "source_composition_version": 4,
        "selected_variant_id": None,
        "warnings": [],
        "document_revision": revision_of(film_text),
        "source_snapshot_path": "migration/source-composition.json",
        "source_snapshot_sha256": source_sha,
        "source_archive": {"path": "migration/source-composition.json",
                           "sha256": source_sha, "status": "written"},
    }
    (project / "film-migration.json").write_text(json.dumps(marker), encoding="utf-8")

    result, payload = _run(root)

    item = _project(payload, "web-migrated-no-source")
    assert result.returncode == 0
    assert item["terminal_status"] == "BLOCKED"
    assert item["reason_code"] == "MIGRATION_SOURCE_COMPOSITION_MISSING"


def test_film_and_composition_without_migration_proof_is_blocked(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-conflict-01",))
    project = _make_composition_project(root, "web-conflict-01")
    (project / "film.html").write_bytes(_film_bytes())
    (project / "assets").mkdir()
    (project / "assets" / "present.png").write_bytes(b"fixture-image")

    result, payload = _run(root)

    assert result.returncode == 0
    item = _project(payload, "web-conflict-01")
    assert item["inventory_state"] == "FILM_COMPOSITION_CONFLICT"
    assert item["terminal_status"] == "BLOCKED"


def test_invalid_composition_source_is_not_silently_accepted(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-invalid-01",))
    project = root / "web-invalid-01"
    (project / "plans").mkdir(parents=True)
    (project / "plans" / "composition.json").write_text("{broken", encoding="utf-8")

    result, payload = _run(root)

    assert result.returncode == 0
    item = _project(payload, "web-invalid-01")
    assert item["composition_state"] == "INVALID"
    assert item["terminal_status"] == "INVALID_SOURCE"


def test_valid_native_film_outweighs_invalid_leftover_composition_source(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-native-invalid-leftover",))
    project = _make_native_film_project(root, "web-native-invalid-leftover")
    plans = project / "plans"
    plans.mkdir()
    (plans / "composition.json").write_text("{broken", encoding="utf-8")

    result, payload = _run(root)

    assert result.returncode == 0
    item = _project(payload, "web-native-invalid-leftover")
    assert item["film_state"] == "VALID"
    assert item["composition_state"] == "INVALID"
    assert item["terminal_status"] == "ALREADY_FILM"


def test_database_only_and_directory_only_projects_are_both_included(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-database-only",))
    _make_composition_project(root, "historical-without-prefix")

    result, payload = _run(root)

    assert result.returncode == 0
    assert _project(payload, "web-database-only")["reason_code"] == "PROJECT_DIRECTORY_MISSING"
    assert _project(payload, "historical-without-prefix")["db_record_present"] is False
    assert _project(payload, "historical-without-prefix")["inventory_state"] == "LEGACY_COMPOSITION_CANDIDATE"


def test_database_enumeration_has_no_project_manager_1000_row_limit(tmp_path):
    root = tmp_path / "composer"
    ids = tuple(f"web-project-{index:04d}" for index in range(1005))
    _create_db(root, ids)

    result, payload = _run(root)

    assert result.returncode == 0
    assert payload["database_record_count"] == 1005
    assert payload["project_count"] == 1005
    assert _project(payload, "web-project-1004")["terminal_status"] == "BLOCKED"


def test_invalid_migration_marker_is_blocked_instead_of_assumed_native_film(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-bad-marker",))
    _make_native_film_project(root, "web-bad-marker")
    (root / "web-bad-marker" / "film-migration.json").write_text(
        json.dumps({"format": "unknown"}), encoding="utf-8"
    )

    result, payload = _run(root)

    assert result.returncode == 0
    item = _project(payload, "web-bad-marker")
    assert item["migration_record_state"] == "INVALID"
    assert item["terminal_status"] == "BLOCKED"


def test_pending_film_document_transaction_is_reported_blocked_without_recovery(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-film-transaction",))
    project = _make_native_film_project(root, "web-film-transaction")
    from video_director.film_document import revision_of

    film_text = (project / "film.html").read_bytes().decode("utf-8")
    journal = {
        "version": 1,
        "project_id": "web-film-transaction",
        "film_text": film_text,
        "history": {"past": [], "future": []},
        "before_rev": "0" * 16,
        "after_rev": revision_of(film_text),
    }
    journal_path = project / ".film-transaction.json"
    journal_path.write_text(json.dumps(journal), encoding="utf-8")
    before = journal_path.read_bytes()

    result, payload = _run(root)

    item = _project(payload, "web-film-transaction")
    assert result.returncode == 0
    assert item["film_transaction_state"] == "PENDING"
    assert item["terminal_status"] == "BLOCKED"
    assert journal_path.read_bytes() == before


def test_pending_project_history_restore_transaction_is_reported_blocked(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-history-transaction",))
    project = _make_native_film_project(root, "web-history-transaction")
    transactions = project / ".video-director" / "history" / "transactions"
    transactions.mkdir(parents=True)
    transaction = {
        "transaction_id": "restore-fixture-001",
        "version_id": "a" * 40,
        "state": "PENDING",
        "operations": [],
    }
    (transactions / "restore-fixture-001.json").write_text(
        json.dumps(transaction), encoding="utf-8"
    )

    result, payload = _run(root)

    item = _project(payload, "web-history-transaction")
    assert result.returncode == 0
    assert item["project_history_transaction_state"] == "PENDING"
    assert item["project_history_pending_transaction_count"] == 1
    assert item["terminal_status"] == "BLOCKED"


def test_malformed_project_history_operation_is_unknown_not_valid(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-malformed-history-op",))
    project = _make_native_film_project(root, "web-malformed-history-op")
    transactions = project / ".video-director" / "history" / "transactions"
    transactions.mkdir(parents=True)
    transaction = {
        "transaction_id": "restore-fixture-bad-ref",
        "version_id": "a" * 40,
        "state": "COMMITTED",
        "operations": [{
            "ref": "../outside-project/secret.bin",
            "kind": "object",
            "cas": "a" * 64,
            "after_sha": "b" * 64,
            "before_sha": None,
            "before_exists": False,
            "before_backup": None,
        }],
    }
    (transactions / "restore-fixture-bad-ref.json").write_text(
        json.dumps(transaction), encoding="utf-8"
    )

    result, payload = _run(root)

    item = _project(payload, "web-malformed-history-op")
    assert result.returncode == 0
    assert item["project_history_transaction_state"] == "UNKNOWN"
    assert item["project_history_unknown_transaction_count"] == 1
    # Plan §6.2 defines mutually exclusive terminal precedence:
    # ALREADY_FILM outranks UNKNOWN. The transaction's uncertainty remains
    # visible in its own substate and does not change native FilmDocument status.
    assert item["terminal_status"] == "ALREADY_FILM"


def test_migration_temporary_artifacts_are_reported_without_cleanup(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-migration-temp",))
    project = _make_composition_project(root, "web-migration-temp")
    migration_dir = project / "migration"
    migration_dir.mkdir()
    temp_file = migration_dir / "source-composition.json.pending"
    temp_file.write_text("partial fixture", encoding="utf-8")
    before = temp_file.read_bytes()

    result, payload = _run(root)

    item = _project(payload, "web-migration-temp")
    assert result.returncode == 0
    assert item["migration_temp_file_count"] == 1
    assert item["terminal_status"] == "BLOCKED"
    assert temp_file.read_bytes() == before


def test_legacy_history_revision_log_and_backup_directories_are_counted(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-history-inventory",))
    project = _make_native_film_project(root, "web-history-inventory")
    (project / ".film-history.json").write_text(
        json.dumps({"past": [{"before": "x"}], "future": []}), encoding="utf-8"
    )
    plans = project / "plans"
    plans.mkdir()
    (plans / "revisions.jsonl").write_text('{"version":1}\n{"version":2}\n', encoding="utf-8")
    (project / "versions").mkdir()
    (project / "migration-backup").mkdir()

    result, payload = _run(root)

    item = _project(payload, "web-history-inventory")
    assert result.returncode == 0
    assert item["legacy_film_history_entry_count"] == 1
    assert item["composition_revision_entry_count"] == 2
    assert item["old_version_directory_count"] == 1
    assert item["backup_directory_count"] == 1


def test_empty_unprefixed_project_directory_is_not_silently_ignored(tmp_path):
    root = tmp_path / "composer"
    _create_db(root)
    (root / "historical-empty-01").mkdir()

    result, payload = _run(root)

    item = _project(payload, "historical-empty-01")
    assert result.returncode == 0
    assert item["db_record_present"] is False
    assert item["directory_state"] == "PRESENT"
    # Every source check completed: no timeline source is a determined,
    # unsupported state, not an undecidable read.
    assert item["terminal_status"] == "BLOCKED"
    assert item["reason_code"] == "NO_RECOGNIZED_TIMELINE_SOURCE"
    assert item["inventory_state"] == "NO_TIMELINE_SOURCE"
    assert payload["terminal_classification_complete"] is True


def test_storyboard_only_project_is_a_known_unsupported_blocked_state(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-storyboard-only",))
    project = root / "web-storyboard-only"
    (project / "plans").mkdir(parents=True)
    (project / "plans" / "storyboard.json").write_text("{}", encoding="utf-8")

    result, payload = _run(root)

    item = _project(payload, "web-storyboard-only")
    assert result.returncode == 0
    assert item["inventory_state"] == "STORYBOARD_ONLY"
    assert item["terminal_status"] == "BLOCKED"
    assert item["reason_code"] == "STORYBOARD_ADAPTER_NOT_IN_THIS_BATCH"
    assert payload["terminal_state_counts"]["UNKNOWN"] == 0
    assert payload["terminal_classification_complete"] is True


def test_unreadable_composition_path_remains_unknown(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-unreadable-composition",))
    project = root / "web-unreadable-composition"
    (project / "plans" / "composition.json").mkdir(parents=True)

    result, payload = _run(root)

    item = _project(payload, "web-unreadable-composition")
    assert result.returncode == 0
    assert item["composition_state"] == "UNSAFE_PATH"
    assert item["terminal_status"] == "UNKNOWN"
    assert item["reason_code"] == "SOURCE_READ_UNVERIFIED"
    assert payload["unknown_count"] == 1
    assert payload["terminal_classification_complete"] is False


def test_migrated_project_with_missing_asset_gets_missing_asset_terminal_state(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-migrated-missing-asset",))
    project = root / "web-migrated-missing-asset"
    plans = project / "plans"
    plans.mkdir(parents=True)
    source = _composition_bytes()
    (plans / "composition.json").write_bytes(source)
    (plans / "composition_version.json").write_text(
        json.dumps({"version": 4}), encoding="utf-8"
    )
    (project / "film.html").write_bytes(_film_bytes("assets/missing.png#t=0,1"))
    (project / "migration").mkdir()
    (project / "migration" / "source-composition.json").write_bytes(source)
    from video_director.film_document import revision_of

    film_text = (project / "film.html").read_bytes().decode("utf-8")
    source_sha = hashlib.sha256(source).hexdigest()
    marker = {
        "format": "video-director-film-migration/1",
        "source_composition_version": 4,
        "selected_variant_id": None,
        "warnings": [],
        "document_revision": revision_of(film_text),
        "source_snapshot_path": "migration/source-composition.json",
        "source_snapshot_sha256": source_sha,
        "source_archive": {"path": "migration/source-composition.json",
                           "sha256": source_sha, "status": "written"},
    }
    (project / "film-migration.json").write_text(json.dumps(marker), encoding="utf-8")

    result, payload = _run(root)

    item = _project(payload, "web-migrated-missing-asset")
    assert result.returncode == 0
    assert item["missing_asset_count"] == 1
    assert item["terminal_status"] == "MISSING_ASSET"


def test_migrated_cross_project_dependency_is_blocked_by_b1_closure(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-migrated-cross-project",))
    project = root / "web-migrated-cross-project"
    plans = project / "plans"
    plans.mkdir(parents=True)
    source = _composition_bytes()
    (plans / "composition.json").write_bytes(source)
    (plans / "composition_version.json").write_text(
        json.dumps({"version": 4}), encoding="utf-8"
    )
    (project / "assets").mkdir()
    (project / "migration").mkdir()
    (project / "migration" / "source-composition.json").write_bytes(source)

    other = root / "web-secret-other"
    (other / "assets").mkdir(parents=True)
    (other / "assets" / "private.mp4").write_bytes(b"private-other-project-media")
    film_src = "../web-secret-other/assets/private.mp4#t=0,1"
    film_text = _film_bytes(film_src).decode("utf-8")
    (project / "film.html").write_text(film_text, encoding="utf-8")
    from video_director.film_document import revision_of

    source_sha = hashlib.sha256(source).hexdigest()
    marker_data = {
        "format": "video-director-film-migration/1",
        "source_composition_version": 4,
        "selected_variant_id": None,
        "warnings": [],
        "document_revision": revision_of(film_text),
        "source_snapshot_path": "migration/source-composition.json",
        "source_snapshot_sha256": source_sha,
        "source_archive": {"path": "migration/source-composition.json",
                           "sha256": source_sha, "status": "written"},
    }
    (project / "film-migration.json").write_text(
        json.dumps(marker_data), encoding="utf-8"
    )

    result, payload = _run(root)

    item = _project(payload, "web-migrated-cross-project")
    assert result.returncode == 0
    assert item["unresolved_asset_count"] >= 1
    assert item["asset_closure_state"] == "UNRESOLVED"
    assert item["terminal_status"] == "BLOCKED"
    assert item["reason_code"] == "ASSET_DEPENDENCY_UNRESOLVED"
    # Plan §6.1 requires every on-disk directory to be inventoried with its
    # project ID, so the sibling directory is reported as its own BLOCKED
    # no-source record. The migrated project's record must not carry the sibling
    # identity or media path, and no raw dependency path or filename may leak
    # anywhere in the report.
    assert "web-secret-other" not in json.dumps(item, ensure_ascii=False)
    assert "private.mp4" not in result.stdout
    assert "../web-secret-other" not in result.stdout
    sibling = _project(payload, "web-secret-other")
    assert sibling["db_record_present"] is False
    assert sibling["terminal_status"] == "BLOCKED"
    assert sibling["reason_code"] == "NO_RECOGNIZED_TIMELINE_SOURCE"


def test_invalid_database_project_id_is_redacted_from_report(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("C:\\\\Users\\\\Private\\\\ProjectMedia",))

    result, payload = _run(root)

    assert result.returncode == 0
    item = payload["projects"][0]
    assert item["project_id"] is None
    assert item["terminal_status"] == "BLOCKED"
    assert item["reason_code"] == "INVALID_PROJECT_ID"
    assert "C:\\\\Users\\\\Private\\\\ProjectMedia" not in result.stdout


def test_null_database_project_id_is_counted_as_redacted_invalid_record(tmp_path):
    root = tmp_path / "composer"
    _create_db(root)
    # SQLite rowid tables permit NULL in a non-INTEGER PRIMARY KEY unless
    # explicitly declared NOT NULL. A census must not silently drop that row.
    with sqlite3.connect(root / "composer.db") as connection:
        connection.execute("INSERT INTO projects(project_id) VALUES (NULL)")

    result, payload = _run(root)

    assert result.returncode == 0
    assert payload["database_record_count"] == 1
    assert payload["project_count"] == 1
    item = payload["projects"][0]
    assert item["project_id"] is None
    assert item["db_record_present"] is True
    assert item["terminal_status"] == "BLOCKED"
    assert item["reason_code"] == "INVALID_PROJECT_ID"
    assert "invalid-db-project-row" not in result.stdout


def test_reserved_directory_names_are_case_insensitive(tmp_path):
    root = tmp_path / "composer"
    _create_db(root)
    # On Windows this aliases the real shared asset-library directory.
    (root / "Assets").mkdir()

    result, payload = _run(root)

    assert result.returncode == 0
    assert payload["project_count"] == 0


def test_shared_storage_directories_are_not_counted_as_projects(tmp_path):
    root = tmp_path / "composer"
    _create_db(root)
    for name in (
        "media_library", "registries", "stock_cache",
        "style-samples", "template-samples", "voice_previews",
    ):
        (root / name / "plans").mkdir(parents=True)

    result, payload = _run(root)

    assert result.returncode == 0
    assert payload["project_count"] == 0
    assert payload["terminal_state_counts"]["BLOCKED"] == 0


def test_hidden_signature_directory_is_not_silently_omitted(tmp_path):
    root = tmp_path / "composer"
    _create_db(root)
    hidden = root / ".legacy-project"
    plans = hidden / "plans"
    plans.mkdir(parents=True)
    (plans / "composition.json").write_bytes(_composition_bytes())

    result, payload = _run(root)

    assert result.returncode == 0
    assert payload["project_count"] == 1
    item = payload["projects"][0]
    assert item["project_id"] is None
    assert item["directory_state"] == "INVALID_ID"
    assert item["terminal_status"] == "BLOCKED"
    assert item["reason_code"] == "INVALID_PROJECT_ID"


def test_database_inventory_does_not_read_or_emit_user_content_columns(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-content-private",))
    with sqlite3.connect(root / "composer.db") as connection:
        connection.execute(
            "UPDATE projects SET params_json=? WHERE project_id=?",
            ('{"script":"private-user-script-marker"}', "web-content-private"),
        )
    _make_composition_project(root, "web-content-private")

    result, payload = _run(root)

    assert result.returncode == 0
    assert _project(payload, "web-content-private")["db_record_present"] is True
    assert "private-user-script-marker" not in result.stdout


def test_project_directory_symlink_is_counted_unknown_without_following_target(tmp_path):
    root = tmp_path / "composer"
    _create_db(root)
    outside = tmp_path / "outside-project"
    _make_native_film_project(outside, "outside-project")
    link = root / "linked-project-01"
    try:
        link.symlink_to(outside / "outside-project", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks are unavailable on this runner")

    result, payload = _run(root)

    item = _project(payload, "linked-project-01")
    assert result.returncode == 0
    assert item["directory_state"] == "UNSAFE"
    assert item["terminal_status"] == "UNKNOWN"
    assert item["film_state"] == "UNKNOWN"


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS junction acceptance")
def test_windows_ntfs_junction_project_directory_is_counted_unknown_without_following_target(tmp_path):
    root = tmp_path / "composer"
    _create_db(root)
    outside = tmp_path / "outside-project"
    _make_native_film_project(outside, "outside-project")
    junction = root / "linked-project-01"
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside / "outside-project")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"junction creation failed: {result.stdout} {result.stderr}"

    audit, payload = _run(root)

    item = _project(payload, "linked-project-01")
    assert audit.returncode == 0
    assert item["directory_state"] == "UNSAFE"
    assert item["terminal_status"] == "UNKNOWN"
    assert item["film_state"] == "UNKNOWN"


def test_missing_storage_root_is_not_created_or_reported_as_empty(tmp_path):
    root = tmp_path / "not-created"

    result, payload = _run(root)

    assert result.returncode == 2
    assert not root.exists()
    assert payload["storage_root_state"] == "MISSING"
    assert payload["inventory_complete"] is False


def test_audit_does_not_create_or_modify_storage_files(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-read-only",))
    _make_composition_project(root, "web-read-only")
    before = {
        str(path.relative_to(root)): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in root.rglob("*") if path.is_file()
    }

    result, payload = _run(root)

    after = {
        str(path.relative_to(root)): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in root.rglob("*") if path.is_file()
    }
    assert result.returncode == 0
    assert before == after
    assert payload["read_only"] is True


def test_report_file_must_be_inside_run_temp_and_parent_must_exist(tmp_path):
    root = tmp_path / "composer"
    _create_db(root)
    run_temp = tmp_path / "run-temp"
    run_temp.mkdir()
    outside = tmp_path / "outside.json"
    env = {"VIDEO_DIRECTOR_RUN_TEMP": str(run_temp)}

    result, _payload = _run(root, "--output", str(outside), env=env)
    assert result.returncode == 2
    assert not outside.exists()

    output = run_temp / "audit.json"
    result, _payload = _run(root, "--output", str(output), env=env)
    assert result.returncode == 0
    assert output.is_file()
    assert json.loads(output.read_text(encoding="utf-8"))["read_only"] is True


def test_wal_committed_rows_are_visible_through_snapshot(tmp_path):
    root = tmp_path / "composer"
    writer = _create_wal_db(root, ("web-wal-visible-1", "web-wal-visible-2"))
    try:
        names = ("composer.db", "composer.db-wal", "composer.db-shm")
        before = _source_states(root, names)
        assert before["composer.db-wal"] is not None
        assert before["composer.db-shm"] is not None
        run_temp = tmp_path / "run"
        run_temp.mkdir()

        result, payload = _run(root, env={"VIDEO_DIRECTOR_RUN_TEMP": str(run_temp)})

        after = _source_states(root, names)
        assert result.returncode == 0
        assert payload["database_state"] == "READY"
        assert payload["database_record_count"] == 2
        project_ids = {item["project_id"] for item in payload["projects"]}
        assert {"web-wal-visible-1", "web-wal-visible-2"} <= project_ids
        # The source DB/WAL/SHM must be byte-for-byte untouched, and the
        # snapshot directory must be removed after the read.
        assert before == after
        assert list(run_temp.iterdir()) == []
    finally:
        writer.close()


def test_scan_does_not_create_source_sidecars_when_absent(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-no-sidecars",))
    names = ("composer.db", "composer.db-wal", "composer.db-shm")
    before = _source_states(root, names)
    assert before["composer.db-wal"] is None
    assert before["composer.db-shm"] is None
    run_temp = tmp_path / "run"
    run_temp.mkdir()

    result, payload = _run(root, env={"VIDEO_DIRECTOR_RUN_TEMP": str(run_temp)})

    after = _source_states(root, names)
    assert result.returncode == 0
    assert payload["database_state"] == "READY"
    assert after == before
    assert not (root / "composer.db-wal").exists()
    assert not (root / "composer.db-shm").exists()
    assert list(run_temp.iterdir()) == []


def test_snapshot_race_fails_closed(tmp_path, monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "audit_film_project_migrations_tool", SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    root = tmp_path / "composer"
    _create_db(root, ("web-snapshot-race",))
    run_temp = tmp_path / "run"
    run_temp.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_RUN_TEMP", str(run_temp))
    monkeypatch.setattr(module, "SNAPSHOT_RETRY_LIMIT", 2)
    original_copy = module._copy_regular_file

    def racing_copy(source: Path, destination: Path) -> None:
        original_copy(source, destination)
        if source.name == "composer.db":
            info = source.stat()
            os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))

    monkeypatch.setattr(module, "_copy_regular_file", racing_copy)

    rows, state, error = module._read_database(root)

    assert rows == {}
    assert state == "UNKNOWN"
    assert error == "DATABASE_SNAPSHOT_UNSTABLE"
    assert list(run_temp.iterdir()) == []


def test_missing_run_temp_fails_closed_without_source_or_global_temp_writes(tmp_path):
    root = tmp_path / "composer"
    _create_db(root, ("web-no-run-temp",))
    names = ("composer.db", "composer.db-wal", "composer.db-shm")
    before = _source_states(root, names)
    global_temp = Path(tempfile.gettempdir())
    before_snapshots = set(global_temp.glob("composer-db-snapshot-*"))

    env = os.environ.copy()
    env.pop("VIDEO_DIRECTOR_RUN_TEMP", None)
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--storage-root", str(root)],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    payload = json.loads(result.stdout)
    after = _source_states(root, names)
    assert result.returncode == 2
    assert payload["database_state"] == "UNKNOWN"
    assert payload["inventory_complete"] is False
    assert "RUN_TEMP_MISSING" in payload["error_codes"]
    assert before == after
    assert set(global_temp.glob("composer-db-snapshot-*")) == before_snapshots
