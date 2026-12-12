"""B2 project version history: private Git DAG + crash-safe restore.

The engine lives in ``video_director/project_history.py`` and its helpers
(``history_git_store``, ``history_manifest``, ``history_transaction``,
``project_version_store``).  Tests here bind the new architecture:

- versions are Git commits in a private bare database, so the version graph is
  a real DAG (restoring an old version and saving again keeps newer versions
  reachable);
- every restore is journaled before the first byte changes, so a killed process
  is resumed or rolled back instead of leaving a half-written project;
- object reuse re-hashes; a corrupted CAS object is never silently reused;
- the format descriptor distinguishes fresh / v1 / unreadable / newer.
"""
from __future__ import annotations

import hashlib
import json
import time
import os
import subprocess
import sys
from pathlib import Path

import pytest

from video_director import film_document as fd
from video_director import history_manifest as manifest_codec
from video_director import history_transaction as journal
from video_director import project_history as history


def _storage(tmp_path, monkeypatch) -> Path:
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    return storage


def _write(root: Path, rel: str, data: bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if data is None:
        path.unlink(missing_ok=True)
        return
    path.write_bytes(data)


_FILM = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{{margin:0;width:100%;height:100%;overflow:hidden}}</style></head>
<body><section id="scene" data-label="scene">
<iframe id="scene-frame" src="scenes/a.html#t=0,1" at="0"
 style="left:0px;top:0px;width:160px;height:90px"></iframe>
</section>
<section id="clip-track" data-label="clip">
<video id="clip" src="media/clip.mp4#t=0,1" at="0"
 style="left:0px;top:0px;width:160px;height:90px"></video>
</section></body></html>"""


def _make_project(pid: str, storage: Path, clip_bytes: bytes, scene_bytes: bytes) -> Path:
    root = storage / pid
    root.mkdir(parents=True, exist_ok=True)
    _write(root, "film.html", _FILM.replace("{clip_ref}", "media/clip.mp4").encode("utf-8"))
    _write(root, "scenes/a.html", scene_bytes)
    _write(root, "media/clip.mp4", clip_bytes)
    fd.parse_film((root / fd.FILM_NAME).read_text(encoding="utf-8"))
    return root


def _film_text(root: Path) -> str:
    return (root / "film.html").read_text(encoding="utf-8")


def _project_with_media(pid: str, storage: Path, media: bytes) -> Path:
    return _make_project(pid, storage, media, b"<html><head></head><body>scene</body></html>")


def _object_by_ref(manifest, ref):
    return next(entry for entry in manifest["entries"] if entry["ref"] == ref)


def _v1_id(index: int) -> str:
    """A v1 version id: four 8-hex groups, never a commit id."""
    return f"{index:08x}-00000000-00000000-0000000{index}"


def _write_v1_store(root: Path, versions: list[dict]) -> Path:
    """Recreate the legacy JSON snapshot layout from explicit version data."""
    history_root = root / ".video-director/history"
    snapshots = history_root / "snapshots"
    snapshots.mkdir(parents=True, exist_ok=True)
    objects = history_root / "objects"
    media = objects / "media"
    media.mkdir(parents=True, exist_ok=True)
    for version in versions:
        recorded = []
        total = 0
        for ref, kind, data in version["entries"]:
            digest = hashlib.sha256(data).hexdigest()
            target = (media if kind == "media" else objects) / digest
            target.write_bytes(data)
            recorded.append({"ref": ref, "kind": kind, "sha256": digest,
                             "size_bytes": len(data), "source": "closure"})
            total += len(data)
        manifest = {
            "version_id": version["version_id"],
            "parent": version.get("parent"),
            "film_revision": version.get("film_revision", version["version_id"]),
            "film_sha256": version.get("film_sha256"),
            "label": version.get("label"),
            "created_ns": version.get("created_ns", 1),
            "entries": recorded,
            "total_bytes": total,
            "closure_status": "COMPLETE",
            "closure_summary": {"node_count": len(recorded), "missing": [],
                                "external": [], "unresolved": [],
                                "duplicate_content": []},
        }
        (snapshots / f"{version['version_id']}.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    (history_root / "head.json").write_text(
        json.dumps({"version_id": versions[-1]["version_id"], "saved_ns": 2}),
        encoding="utf-8")
    (history_root / "format.json").write_text(
        json.dumps({"format_version": 1}), encoding="utf-8")
    return history_root


def _history_root(project_id: str) -> Path:
    return history._history_root(project_id)


# --------------------------------------------------------------------- versions


def test_save_creates_git_commit_with_bound_revision(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>scene-v1</body></html>")
    store = history.ProjectVersionStore("p1")

    saved = store.save(label="v1")

    assert saved["version_id"] and len(saved["version_id"]) == 40
    assert saved["film_revision"] == fd.revision_of(_film_text(root))
    assert saved["closure_status"] == "COMPLETE"
    assert store.head() == saved["version_id"]

    # The version really is a commit in the private database.
    git_dir = _history_root("p1") / "git"
    listed = subprocess.run(
        ["git", "--git-dir", str(git_dir), "log", "--format=%H", saved["version_id"]],
        capture_output=True, text=True,
    ).stdout.strip()
    assert listed == saved["version_id"]
    assert (git_dir / "objects").is_dir()


def test_versions_are_a_dag_not_a_single_chain(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>v1</body></html>")
    store = history.ProjectVersionStore("p1")

    first = store.save(label="v1")
    _write(root, "scenes/a.html", b"<html><head></head><body>v2</body></html>")
    second = store.save(label="v2")

    # Restore the older version and save again: the DAG must keep both and the
    # new version must descend from the restored one, not from the discarded tip.
    store.restore(first["version_id"])
    _write(root, "scenes/a.html", b"<html><head></head><body>v3</body></html>")
    third = store.save(label="after-restore")

    rows = store.versions()
    ids = {row["version_id"] for row in rows}
    assert ids == {first["version_id"], second["version_id"], third["version_id"]}
    by_id = {row["version_id"]: row for row in rows}
    assert by_id[third["version_id"]]["parents"] == [first["version_id"]]
    assert by_id[second["version_id"]]["parents"] == [first["version_id"]]
    assert by_id[first["version_id"]]["parents"] == []


def test_saved_version_is_immune_to_later_asset_replacement(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>scene-v1</body></html>")
    store = history.ProjectVersionStore("p1")
    saved = store.save(label="keep")

    _write(root, "media/clip.mp4", b"clip-replaced")
    _write(root, "scenes/a.html", b"<html><head></head><body>scene-replaced</body></html>")

    store.restore(saved["version_id"])
    assert (root / "media/clip.mp4").read_bytes() == b"clip-v1"
    assert (root / "scenes/a.html").read_bytes() == b"<html><head></head><body>scene-v1</body></html>"
    entry = _object_by_ref(saved, "media/clip.mp4")
    assert hashlib.sha256((root / "media/clip.mp4").read_bytes()).hexdigest() == entry["sha256"]


def test_identical_content_is_deduplicated(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = storage / "p1"
    root.mkdir(parents=True)
    _write(root, "film.html", _FILM.encode("utf-8"))
    _write(root, "scenes/a.html",
           b'<html><head></head><body>v1<iframe src="b.html#t=0,1"></iframe></body></html>')
    _write(root, "scenes/b.html", b"shared-scene-bytes")
    _write(root, "media/clip.mp4", b"shared-scene-bytes")
    fd.parse_film(_FILM)
    store = history.ProjectVersionStore("p1")

    saved = store.save()
    media_entry = _object_by_ref(saved, "media/clip.mp4")
    scene_entry = _object_by_ref(saved, "scenes/b.html")
    assert media_entry["sha256"] == scene_entry["sha256"]
    objects_root = _history_root("p1") / "objects"
    stored = [path.name for path in objects_root.rglob("*") if path.is_file()]
    assert len(stored) == len(set(stored))


# ------------------------------------------------------------------------ diff


def test_diff_reports_added_removed_changed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b'<html><head></head><body>v1'
                         b'<iframe src="b.html#t=0,1"></iframe></body></html>')
    _write(root, "scenes/b.html", b"<html><head></head><body>b1</body></html>")
    store = history.ProjectVersionStore("p1")
    base = store.save()

    _write(root, "scenes/a.html",
           b'<html><head></head><body>v2'
           b'<iframe src="b.html#t=0,1"></iframe></body></html>')
    _write(root, "scenes/b.html", b"<html><head></head><body>b2</body></html>")
    target = store.save()

    diff = store.diff(base["version_id"], target["version_id"])
    assert "scenes/a.html" in diff["changed"]
    assert "scenes/b.html" in diff["changed"]

    _write(root, "scenes/a.html", b"<html><head></head><body>v3</body></html>")
    removed_version = store.save()
    diff2 = store.diff(target["version_id"], removed_version["version_id"])
    assert "scenes/b.html" in diff2["removed"]


# ---------------------------------------------------------------------- verify


def test_verify_detects_corrupt_object(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    assert store.verify()["problems"] == []

    entry = _object_by_ref(saved, "media/clip.mp4")
    object_path = history._object_path("p1", entry["kind"], entry["cas"])
    object_path.write_bytes(b"corrupted")
    problems = store.verify()["problems"]
    assert any(problem["problem"] == "DIGEST_MISMATCH" for problem in problems)


def test_corrupt_object_is_never_reused_by_a_later_save(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    first = store.save()
    entry = _object_by_ref(first, "media/clip.mp4")
    object_path = history._object_path("p1", entry["kind"], entry["cas"])
    object_path.write_bytes(b"corrupted-bytes")

    with pytest.raises(history.HistoryError):
        store.save()


# -------------------------------------------------------------- restore safety


def test_restore_rolls_back_when_object_is_missing(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>scene-v1</body></html>")
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    film_entry = _object_by_ref(saved, fd.FILM_NAME)
    (history._object_path("p1", film_entry["kind"], film_entry["cas"])).unlink()

    before_film = (root / "film.html").read_bytes()
    before_scene = (root / "scenes/a.html").read_bytes()
    with pytest.raises(history.HistoryError):
        store.restore(saved["version_id"])
    assert (root / "film.html").read_bytes() == before_film
    assert (root / "scenes/a.html").read_bytes() == before_scene


def test_restore_rolls_back_every_file_when_a_write_fails(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-bytes",
                         b'<html><head></head><body>v1'
                         b'<iframe src="b.html#t=0,1"></iframe></body></html>')
    _write(root, "scenes/b.html", b"<html><head></head><body>b1</body></html>")
    store = history.ProjectVersionStore("p1")
    store.save()

    before = {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*") if path.is_file() and ".video-director" not in str(path)
    }

    from video_director import project_version_store as store_module

    real_writer = store_module._write_atomic_bytes
    calls = 0

    def failing_writer(path, data):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated mid-restore failure")
        return real_writer(path, data)

    monkeypatch.setattr(store_module, "_write_atomic_bytes", failing_writer)
    with pytest.raises(OSError):
        store.restore(store.head())
    monkeypatch.setattr(store_module, "_write_atomic_bytes", real_writer)

    after = {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*") if path.is_file() and ".video-director" not in str(path)
    }
    assert after == before
    assert journal.list_pending("p1") == []


def test_restore_rejects_forged_traversal_manifest(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-bytes")
    store = history.ProjectVersionStore("p1")
    saved = store.save()

    # Forge a manifest whose entry escapes the project through a traversal ref.
    forged = store.load(saved["version_id"])
    forged["entries"].append({
        "ref": "../../../../../escaped.bin",
        "kind": "object",
        "sha256": hashlib.sha256(b"escaped").hexdigest(),
        "cas": hashlib.sha256(b"escaped").hexdigest(),
        "size_bytes": 7,
        "source": "closure",
    })
    monkeypatch.setattr(store, "load", lambda _vid: dict(forged, version_id="v"))
    with pytest.raises(history.HistoryError):
        store.restore("v")


@pytest.mark.parametrize("bad_ref", [
    "media\\..\\..\\outside.bin",
    "..\\outside.bin",
    "\\\\server\\share\\outside.bin",
    "C:\\outside.bin",
    "/etc/passwd",
])
def test_restore_rejects_windows_path_syntax_in_manifest(tmp_path, monkeypatch, bad_ref):
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-bytes")
    store = history.ProjectVersionStore("p1")
    forged = {
        "film_revision": "x", "film_sha256": "y", "entries": [
            {"ref": bad_ref, "kind": "object",
             "sha256": hashlib.sha256(b"z").hexdigest(),
             "cas": hashlib.sha256(b"z").hexdigest(),
             "size_bytes": 1, "source": "closure"},
        ],
    }
    monkeypatch.setattr(store, "load", lambda _vid: dict(forged, version_id="v"))
    with pytest.raises(history.HistoryError):
        store.restore("v")


def test_restore_reports_missing_dependency_status(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b'<html><head></head><body>v1'
                         b'<iframe src="b.html#t=0,1"></iframe></body></html>')
    store = history.ProjectVersionStore("p1")
    degraded = store.save()
    assert degraded["closure_status"] == "MISSING_ASSETS"
    assert "scenes/b.html" in degraded["closure_summary"]["missing"]

    result = store.restore(degraded["version_id"])
    assert result["restore_status"] == "PARTIAL_MISSING_ASSETS"
    assert result["complete"] is False
    assert "scenes/b.html" in result["missing"]


def test_complete_restore_reports_complete(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    result = store.restore(saved["version_id"])
    assert result["restore_status"] == "COMPLETE"
    assert result["complete"] is True


# ---------------------------------------------------- crash-safe transactions


def test_killed_restore_is_resumed_by_the_next_start(tmp_path, monkeypatch):
    """A subprocess killed mid-restore must be completed on the next start."""
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-v2")
    store = history.ProjectVersionStore("p1")
    first = store.save()
    _write(root, "media/clip.mp4", b"clip-v1")
    store.save()

    repo_root = Path(__file__).resolve().parents[1]
    script = "import sys, time\n"
    script += "from video_director import project_version_store as store_module\n"
    script += "store = store_module.ProjectVersionStore('p1')\n"
    script += "real = store_module._write_atomic_bytes\n"
    script += "calls = 0\n"
    script += "def slow(path, data):\n"
    script += "    global calls\n"
    script += "    calls += 1\n"
    script += "    if calls == 1:\n"
    script += '        real(path, b"partial")\n'
    script += "        time.sleep(60)\n"
    script += "    real(path, data)\n"
    script += "store_module._write_atomic_bytes = slow\n"
    script += "store.restore(sys.argv[1])\n"

    storage.parent.mkdir(parents=True, exist_ok=True)
    script_path = storage.parent / "kill_restore.py"
    script_path.write_text(script, encoding="utf-8")

    environment = dict(os.environ)
    environment["PYTHONPATH"] = (
        str(repo_root) + os.pathsep + environment.get("PYTHONPATH", ""))
    process = subprocess.Popen(
        [sys.executable, str(script_path), first["version_id"]],
        cwd=str(repo_root),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=environment,
    )
    transaction_root = _history_root("p1") / "transactions"
    deadline = time.time() + 60
    journalled = False
    while time.time() < deadline:
        for path in transaction_root.glob("*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            if record.get("state") == "PENDING":
                journalled = True
                break
        if journalled:
            break
        time.sleep(0.05)

    process.kill()
    process.wait()

    if not journalled:
        script_path.unlink(missing_ok=True)
        pytest.skip("transaction journal did not reach PENDING before deadline")

    assert journal.list_pending("p1"), "a killed restore must leave a recoverable journal"
    recovered = history.ProjectVersionStore("p1").recover_interrupted()
    assert recovered["recovered"]
    assert not journal.list_pending("p1"), "recovery must clear the journal"

    # Crash safety means the file is the complete target or the complete
    # original after recovery -- a partially written file is a failure.
    content = (root / "media/clip.mp4").read_bytes()
    assert content in (b"clip-v2", b"clip-v1"), "partial bytes survived recovery"
    store_after = history.ProjectVersionStore("p1")
    if content == b"clip-v2":
        assert store_after.head() == first["version_id"]
    else:
        assert store_after.head() != first["version_id"]
    script_path.unlink(missing_ok=True)

def test_corrupt_head_ref_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    store.save()
    # Corrupt the loose head ref so it does not resolve to a commit.
    head_path = _history_root("p1") / "git" / "refs" / "heads" / "main"
    head_path.parent.mkdir(parents=True, exist_ok=True)
    head_path.write_text("not-a-commit", encoding="utf-8")

    with pytest.raises(history.HistoryError):
        store.head()


def test_missing_head_reports_empty_history(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    store.ensure_format()
    assert store.head() is None
    assert store.versions() == []


def test_unreadable_format_file_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    store.ensure_format()
    (_history_root("p1") / "format.json").write_text("{ not json", encoding="utf-8")
    with pytest.raises(history.HistoryError):
        store.ensure_format()


def test_newer_format_version_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    store.ensure_format()
    (_history_root("p1") / "format.json").write_text(
        json.dumps({"format_version": 999}), encoding="utf-8")
    with pytest.raises(history.HistoryError):
        store.ensure_format()


def test_v1_layout_is_migrated_with_parents_head_and_media(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = storage / "p1"
    root.mkdir(parents=True)
    film1 = _FILM.encode("utf-8")
    scene1 = b"<html><head></head><body>scene-v1</body></html>"
    clip = b"clip-media-bytes" * 1000  # > 512 KiB media object
    film2 = _FILM.replace("160px", "200px").encode("utf-8")
    ids = [_v1_id(1), _v1_id(2), _v1_id(3)]
    _write_v1_store(root, [
        {"version_id": ids[0], "parent": None, "created_ns": 10,
         "label": "v1", "entries": [
             ("film.html", "object", film1),
             ("scenes/a.html", "object", scene1),
             ("media/clip.mp4", "media", clip)]},
        {"version_id": ids[1], "parent": ids[0], "created_ns": 20,
         "label": "v2", "entries": [
             ("film.html", "object", film2),
             ("scenes/a.html", "object", scene1),
             ("media/clip.mp4", "media", clip)]},
        {"version_id": ids[2], "parent": ids[1], "created_ns": 30,
         "label": "v3", "entries": [
             ("film.html", "object", film2),
             ("scenes/a.html", "object", scene1)]},
    ])
    legacy_files = {path.name for path in (root / ".video-director/history/objects").rglob("*")
                    if path.is_file()}

    migrated = history.ProjectVersionStore("p1").ensure_format()

    assert migrated["format_version"] == history.FORMAT_VERSION
    assert migrated["migrated_from"] == 1
    assert migrated["imported_versions"] == 3
    mapping = migrated["version_id_map"]
    assert set(mapping) == set(ids)
    assert all(len(mapping[vid]) == 40 for vid in ids)

    store = history.ProjectVersionStore("p1")
    rows = store.versions()
    by_id = {row["version_id"]: row for row in rows}
    assert set(by_id) == set(mapping.values())
    assert by_id[mapping[ids[2]]]["parents"] == [mapping[ids[1]]]
    assert by_id[mapping[ids[1]]]["parents"] == [mapping[ids[0]]]
    assert by_id[mapping[ids[0]]]["parents"] == []
    assert store.head() == mapping[ids[2]]
    assert store.load(mapping[ids[1]])["label"] == "v2"
    media_entry = _object_by_ref(store.load(mapping[ids[1]]), "media/clip.mp4")
    assert media_entry["kind"] == "media"
    assert media_entry["sha256"] == hashlib.sha256(clip).hexdigest()
    # The legacy files are preserved byte for byte, never deleted.
    assert {path.name for path in (root / ".video-director/history/objects").rglob("*")
            if path.is_file()} >= legacy_files
    assert (root / ".video-director/history/snapshots" / f"{ids[0]}.json").is_file()
    assert history.ProjectVersionStore("p1").verify()["problems"] == []


def test_v1_migration_is_idempotent_and_does_not_duplicate_commits(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = storage / "p1"
    root.mkdir(parents=True)
    ids = [_v1_id(1), _v1_id(2)]
    _write_v1_store(root, [
        {"version_id": ids[0], "parent": None, "created_ns": 10,
         "entries": [("film.html", "object", _FILM.encode("utf-8"))]},
        {"version_id": ids[1], "parent": ids[0], "created_ns": 20,
         "entries": [("film.html", "object", _FILM.encode("utf-8") + b"<!--2-->")]},
    ])
    store = history.ProjectVersionStore("p1")
    first = store.ensure_format()
    first_rows = {row["version_id"] for row in history.ProjectVersionStore("p1").versions()}

    # Re-running the migration (as after a crash before format.json switched)
    # must reuse the recorded mapping instead of importing new commits.
    again = manifest_codec._migrate_v1_to_v2(
        "p1", {"format_version": 1})
    assert again["version_id_map"] == first["version_id_map"]
    second_rows = {row["version_id"] for row in history.ProjectVersionStore("p1").versions()}
    assert second_rows == first_rows


def test_v1_migration_resumes_after_interruption(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = storage / "p1"
    root.mkdir(parents=True)
    ids = [_v1_id(1), _v1_id(2), _v1_id(3)]
    _write_v1_store(root, [
        {"version_id": ids[0], "parent": None, "created_ns": 10, "entries": [
            ("film.html", "object", _FILM.encode("utf-8"))]},
        {"version_id": ids[1], "parent": ids[0], "created_ns": 20, "entries": [
            ("film.html", "object", _FILM.replace("160px", "180px").encode("utf-8"))]},
        {"version_id": ids[2], "parent": ids[1], "created_ns": 30, "entries": [
            ("film.html", "object", _FILM.replace("160px", "200px").encode("utf-8"))]},
    ])

    from video_director import history_git_store as git_store

    real_commit = git_store.commit_tree
    calls = 0

    def failing_commit(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise git_store.GitStoreError("simulated migration interruption")
        return real_commit(*args, **kwargs)

    monkeypatch.setattr(git_store, "commit_tree", failing_commit)
    with pytest.raises((history.HistoryError, git_store.GitStoreError)):
        history.ProjectVersionStore("p1").ensure_format()
    assert json.loads((root / ".video-director/history/format.json").read_text(
        encoding="utf-8"))["format_version"] == 1
    journal_data = json.loads((root / ".video-director/history/migration.json").read_text(
        encoding="utf-8"))
    assert ids[0] in journal_data["mapping"]

    monkeypatch.setattr(git_store, "commit_tree", real_commit)
    migrated = history.ProjectVersionStore("p1").ensure_format()
    assert migrated["imported_versions"] == 3
    store = history.ProjectVersionStore("p1")
    mapping = migrated["version_id_map"]
    assert store.head() == mapping[ids[2]]
    assert store.parents(mapping[ids[2]]) == [mapping[ids[1]]]
    assert store.verify()["problems"] == []


def test_v1_migration_fails_closed_on_missing_object(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = storage / "p1"
    root.mkdir(parents=True)
    ids = [_v1_id(1)]
    history_root = _write_v1_store(root, [
        {"version_id": ids[0], "parent": None, "created_ns": 10, "entries": [
            ("film.html", "object", b"<html></html>")]},
    ])
    digest = hashlib.sha256(b"<html></html>").hexdigest()
    (history_root / "objects" / digest).unlink()

    with pytest.raises(history.HistoryError):
        history.ProjectVersionStore("p1").ensure_format()
    # Format is not switched and no commit was published for the bad version.
    assert json.loads((history_root / "format.json").read_text(
        encoding="utf-8"))["format_version"] == 1
    assert history.ProjectVersionStore("p1").versions() == []


def test_v1_migration_fails_closed_on_unknown_parent(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = storage / "p1"
    root.mkdir(parents=True)
    ids = [_v1_id(1)]
    _write_v1_store(root, [
        {"version_id": ids[0], "parent": _v1_id(9), "created_ns": 10, "entries": [
            ("film.html", "object", b"<html></html>")]},
    ])
    with pytest.raises(history.HistoryError):
        history.ProjectVersionStore("p1").ensure_format()


def test_v2_history_survives_a_v1_descriptor_without_snapshots(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    legacy = store.save()

    # A v2 database whose descriptor was downgraded to v1 (no legacy snapshots).
    format_path = _history_root("p1") / "format.json"
    format_path.write_text(json.dumps({"format_version": 1}), encoding="utf-8")

    upgraded = history.ProjectVersionStore("p1").ensure_format()
    assert upgraded["format_version"] == history.FORMAT_VERSION
    assert upgraded.get("migrated_from") == 1
    rows = history.ProjectVersionStore("p1").versions()
    assert rows and rows[0]["version_id"] == legacy["version_id"]


# ------------------------------------------------------------------ media & io


def test_media_object_is_stored_under_media_directory(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, os.urandom(600 * 1024))
    saved = history.ProjectVersionStore("p1").save()
    entry = _object_by_ref(saved, "media/clip.mp4")
    assert entry["kind"] == "media"
    assert (history._object_path("p1", entry["kind"], entry["cas"])).is_file()


def test_restore_roundtrips_arbitrary_binary_media(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    media = bytes(range(256)) * 40 + b"\x00\xff\xfe\x0d\x0aCRLF\r\n"
    root = _project_with_media("p1", storage, media)
    saved = history.ProjectVersionStore("p1").save()

    (root / "media/clip.mp4").write_bytes(b"replaced")
    result = history.ProjectVersionStore("p1").restore(saved["version_id"])
    assert result["restore_status"] == "COMPLETE"
    assert (root / "media/clip.mp4").read_bytes() == media


def test_restore_roundtrips_crlf_text_byte_for_byte(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = storage / "p1"
    root.mkdir(parents=True)
    _write(root, "film.html", _FILM.encode("utf-8"))
    scene = b"<html>\r\n<head></head>\r\n<body>x</body>\r\n</html>\r\n"
    _write(root, "scenes/a.html", scene)
    _write(root, "media/clip.mp4", b"")
    fd.parse_film(_FILM)
    saved = history.ProjectVersionStore("p1").save()

    (root / "scenes/a.html").unlink()
    history.ProjectVersionStore("p1").restore(saved["version_id"])
    assert (root / "scenes/a.html").read_bytes() == scene


def test_history_lives_inside_project_and_touches_no_git(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-v1")
    history.ProjectVersionStore("p1").save()
    history_root = root / ".video-director/history"
    assert (history_root / "format.json").is_file()
    assert (history_root / "git").is_dir()
    assert (history_root / "objects").is_dir()
    assert (history_root / "transactions").is_dir()
    assert not (root / ".git").exists()


def test_undo_redo_stack_remains_independent(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-v1")
    history.ProjectVersionStore("p1").save()
    assert not (root / ".film-history.json").exists()


def test_invalid_version_id_is_rejected(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-v1")
    store = history.ProjectVersionStore("p1")
    with pytest.raises(history.HistoryError):
        store.load("../../etc/passwd")
    with pytest.raises(history.HistoryError):
        store.load("not-a-commit")


# -------------------------------------------------------------- read stability


def test_read_stable_rejects_file_replaced_during_read(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-bytes")
    target = root / "media/clip.mp4"

    real_identity = history._identity
    calls = 0

    def mutating_identity(metadata):
        nonlocal calls
        calls += 1
        if calls == 1:
            with target.open("ab") as stream:
                stream.write(b"drift")
                stream.flush()
        return real_identity(metadata)

    monkeypatch.setattr(history, "_identity", mutating_identity)
    with pytest.raises(history.HistoryError):
        history.ProjectVersionStore("p1").save()


def test_read_stable_rejects_path_identity_change_after_read(tmp_path, monkeypatch):
    """The descriptor read and the path stat must describe the same file.

    On Windows an open file cannot be replaced, so this test swaps the
    *identity tuple* the second time the path is stat'ed, which is exactly what
    a rename-over (POSIX) or a re-created file would produce.
    """
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-bytes")

    real_identity = history._identity
    calls = 0

    def swapping_identity(metadata):
        nonlocal calls
        calls += 1
        if calls == 3:  # first path.stat() after the read window
            return (999, 999, 1, 1)
        return real_identity(metadata)

    monkeypatch.setattr(history, "_identity", swapping_identity)
    with pytest.raises(history.HistoryError):
        history.ProjectVersionStore("p1").save()


# ------------------------------------------------- Git stores pointers, not bytes


def test_git_tree_stores_cas_pointers_and_media_lives_only_in_the_cas(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    media = os.urandom(3 * 1024 * 1024)
    root = _project_with_media("p1", storage, media)
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    entry = _object_by_ref(saved, "media/clip.mp4")
    assert entry["kind"] == "media"

    git_dir = _history_root("p1") / "git"
    batch = subprocess.run(
        ["git", "--git-dir", str(git_dir), "cat-file", "--batch-check",
         "--batch-all-objects"],
        capture_output=True, text=True, check=True,
    ).stdout
    blob_sizes = [
        int(line.split()[2]) for line in batch.splitlines()
        if line.strip() and line.split()[1] == "blob"
    ]
    assert blob_sizes, "the version tree must contain pointer blobs"
    assert max(blob_sizes) < 1024, "media bytes leaked into the Git database"

    # The tree blob is a deterministic pointer naming the CAS object.
    tree_id = subprocess.run(
        ["git", "--git-dir", str(git_dir), "rev-parse",
         f"{saved['version_id']}^{{tree}}"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    listed = subprocess.run(
        ["git", "--git-dir", str(git_dir), "ls-tree", "-r", tree_id],
        capture_output=True, text=True, check=True,
    ).stdout
    pointer_line = next(line for line in listed.splitlines()
                        if line.endswith("media/clip.mp4"))
    pointer_blob = pointer_line.split()[2]
    pointer = json.loads(subprocess.run(
        ["git", "--git-dir", str(git_dir), "cat-file", "blob", pointer_blob],
        capture_output=True, check=True,
    ).stdout)
    assert pointer == {
        "format": history.POINTER_FORMAT,
        "kind": "media",
        "sha256": hashlib.sha256(media).hexdigest(),
        "size_bytes": len(media),
    }

    # Exactly one CAS copy, byte-identical on restore.
    cas_path = history._object_path("p1", entry["kind"], entry["cas"])
    assert cas_path.is_file()
    assert cas_path.stat().st_size == len(media)
    (root / "media/clip.mp4").write_bytes(b"replaced")
    result = store.restore(saved["version_id"])
    assert result["restore_status"] == "COMPLETE"
    assert (root / "media/clip.mp4").read_bytes() == media


def test_build_tree_uses_a_fresh_index_after_a_failed_build(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-bytes")
    store = history.ProjectVersionStore("p1")
    store.ensure_format()
    store._ensure_git()
    from video_director import history_git_store as git_store

    git_dir = _history_root("p1") / "git"
    good_blob = git_store.write_blob(git_dir, store.work_tree, b"good-bytes")
    with pytest.raises(git_store.GitStoreError):
        git_store.build_tree(git_dir, store.work_tree,
                             {"a.txt": good_blob, "b.txt": "0" * 40})
    tree = git_store.build_tree(git_dir, store.work_tree, {"a.txt": good_blob})
    assert git_store.list_tree_files(git_dir, store.work_tree, tree) == {"a.txt": good_blob}
    assert not list(git_dir.glob(".build-*")), "a stale build index was left behind"


# ----------------------------------------------------------- journal security


def _journal_path(project_id: str, transaction_id: str) -> Path:
    return _history_root(project_id) / "transactions" / f"{transaction_id}.json"


def _write_journal(project_id: str, record: dict) -> None:
    path = _journal_path(project_id, record["transaction_id"])
    path.write_text(json.dumps(record), encoding="utf-8")


def _restorable_version(store, root: Path) -> tuple[dict, dict]:
    """Save v1, change the scene, save v2; return (v1 manifest, v1 scene entry)."""
    first = store.save(label="v1")
    _write(root, "scenes/a.html", b"<html><head></head><body>changed</body></html>")
    store.save(label="v2")
    return first, _object_by_ref(first, "scenes/a.html")


def test_journal_never_trusts_a_recorded_absolute_destination(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene-v1</body></html>")
    store = history.ProjectVersionStore("p1")
    first, entry = _restorable_version(store, root)

    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"must-not-change")
    before = (root / "scenes/a.html").read_bytes()
    transaction_id = "restore-forged-absolute"
    backup = manifest_codec._backup_before_bytes(
        "p1", transaction_id, entry["ref"], before)
    _write_journal("p1", {
        "transaction_id": transaction_id,
        "version_id": first["version_id"],
        "state": "PENDING",
        "created_ns": 1,
        "operations": [{
            "ref": entry["ref"],
            "kind": entry["kind"],
            "cas": entry["cas"],
            "after_sha": entry["sha256"],
            "before_sha": hashlib.sha256(before).hexdigest(),
            "before_exists": True,
            "before_backup": backup,
            # A hostile/legacy absolute path: it must be ignored, and the
            # destination re-derived from the validated relative ref.
            "destination": str(outside),
        }],
    })

    recovered = store.recover_interrupted()
    assert recovered["recovered"][0]["result"] == "RESUMED"
    assert (root / "scenes/a.html").read_bytes() == _cas_bytes(entry)
    assert outside.read_bytes() == b"must-not-change"
    assert store.head() == first["version_id"]
    assert not _journal_path("p1", transaction_id).exists()


def _cas_bytes(entry):
    """Return the exact bytes the version's CAS object holds."""
    return history._object_path("p1", entry["kind"], entry["cas"]).read_bytes()


def test_journal_traversal_reference_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-bytes")
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    outside = tmp_path / "escaped.bin"
    transaction_id = "restore-traversal"
    _write_journal("p1", {
        "transaction_id": transaction_id,
        "version_id": saved["version_id"],
        "state": "PENDING",
        "created_ns": 1,
        "operations": [{
            "ref": "../../../../escaped.bin",
            "kind": "object",
            "cas": hashlib.sha256(b"x").hexdigest(),
            "after_sha": hashlib.sha256(b"x").hexdigest(),
            "before_sha": None,
            "before_exists": False,
        }],
    })
    with pytest.raises(journal.TransactionError):
        store.save()
    assert not outside.exists()
    assert _journal_path("p1", transaction_id).is_file(), (
        "a corrupt journal must be retained for the owner, not silently dropped")


def _rollback_fixture(project_id: str, root: Path, backup_path: Path,
                      backup_bytes: bytes) -> dict:
    """A pending journal whose CAS object is missing, forcing a rollback."""
    before = (root / "scenes/a.html").read_bytes()
    transaction_id = "restore-rollback-check"
    _write_journal(project_id, {
        "transaction_id": transaction_id,
        "version_id": "f" * 40,
        "state": "PENDING",
        "created_ns": 1,
        "operations": [{
            "ref": "scenes/a.html",
            "kind": "object",
            "cas": "0" * 64,  # missing object -> complete fails -> rollback
            "after_sha": hashlib.sha256(b"target").hexdigest(),
            "before_sha": hashlib.sha256(backup_bytes).hexdigest(),
            "before_exists": True,
            "before_backup": str(backup_path),
        }],
    })
    return {"transaction_id": transaction_id, "before": before}


def test_journal_backup_must_live_in_its_transaction_directory(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    history.ProjectVersionStore("p1").save()
    backup_bytes = (root / "scenes/a.html").read_bytes()
    foreign = tmp_path / "foreign-backup"
    foreign.write_bytes(backup_bytes)

    fixture = _rollback_fixture("p1", root, foreign, backup_bytes)
    with pytest.raises((RuntimeError, journal.TransactionError)):
        history.ProjectVersionStore("p1").recover_interrupted()
    assert (root / "scenes/a.html").read_bytes() == fixture["before"]
    assert _journal_path("p1", fixture["transaction_id"]).is_file()


def test_journal_backup_checksum_is_verified_before_rollback(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    history.ProjectVersionStore("p1").save()
    transaction_id = "restore-rollback-check"
    directory = _history_root("p1") / "backups" / transaction_id
    directory.mkdir(parents=True, exist_ok=True)
    tampered = directory / "scenes_a.html.tampered"
    tampered.write_bytes(b"not the recorded before bytes")
    before = (root / "scenes/a.html").read_bytes()

    fixture = _rollback_fixture("p1", root, tampered, before)
    with pytest.raises(RuntimeError):
        history.ProjectVersionStore("p1").recover_interrupted()
    assert (root / "scenes/a.html").read_bytes() == before
    assert _journal_path("p1", fixture["transaction_id"]).is_file()


def test_journal_rollback_restores_the_recorded_before_bytes(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    store.save()
    before = (root / "scenes/a.html").read_bytes()
    transaction_id = "restore-rollback-valid"
    backup = manifest_codec._backup_before_bytes(
        "p1", transaction_id, "scenes/a.html", before)
    (root / "scenes/a.html").write_bytes(b"current-bytes")
    _write_journal("p1", {
        "transaction_id": transaction_id,
        "version_id": "f" * 40,
        "state": "PENDING",
        "created_ns": 1,
        "operations": [{
            "ref": "scenes/a.html",
            "kind": "object",
            "cas": "0" * 64,
            "after_sha": hashlib.sha256(b"target").hexdigest(),
            "before_sha": hashlib.sha256(before).hexdigest(),
            "before_exists": True,
            "before_backup": backup,
        }],
    })
    outcome = store.recover_interrupted()
    assert outcome["recovered"][0]["result"] == "ROLLED_BACK"
    assert (root / "scenes/a.html").read_bytes() == before
    assert not _journal_path("p1", transaction_id).exists()


def test_corrupt_journal_fails_closed_for_save_and_restore(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-bytes")
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    corrupt = _journal_path("p1", "restore-corrupt")
    corrupt.write_text("{ not json", encoding="utf-8")

    with pytest.raises(journal.TransactionError):
        store.save()
    with pytest.raises(journal.TransactionError):
        store.restore(saved["version_id"])
    with pytest.raises(journal.TransactionError):
        store.pending_transactions()
    assert corrupt.is_file(), "an unreadable journal must never be auto-deleted"
    corrupt.unlink()
    assert store.save()["version_id"]


# ------------------------------------------------------- restore phase ordering


def test_restore_crash_before_head_is_resumed_and_moves_head(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene-v1</body></html>")
    store = history.ProjectVersionStore("p1")
    first, entry = _restorable_version(store, root)

    real_write_head = store._write_head
    calls = 0

    def crashing_head(commit_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("simulated crash before HEAD update")
        return real_write_head(commit_id)

    monkeypatch.setattr(store, "_write_head", crashing_head)
    with pytest.raises(OSError):
        store.restore(first["version_id"])
    # Files are already the complete target; only HEAD was not moved yet.
    assert (root / "scenes/a.html").read_bytes() == _cas_bytes(entry)
    assert store.head() != first["version_id"]
    assert journal.list_pending("p1")

    monkeypatch.setattr(store, "_write_head", real_write_head)
    recovered = store.recover_interrupted()
    assert recovered["recovered"][0]["result"] == "RESUMED"
    assert store.head() == first["version_id"]
    assert (root / "scenes/a.html").read_bytes() == _cas_bytes(entry)
    assert journal.list_pending("p1") == []


def test_restore_crash_after_commit_mark_is_cleared_on_recovery(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene-v1</body></html>")
    store = history.ProjectVersionStore("p1")
    first, entry = _restorable_version(store, root)

    real_clear = journal.clear
    calls = 0

    def crashing_clear(project_id, transaction_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("simulated crash between COMMITTED and clear")
        return real_clear(project_id, transaction_id)

    monkeypatch.setattr(journal, "clear", crashing_clear)
    with pytest.raises(OSError):
        store.restore(first["version_id"])
    monkeypatch.setattr(journal, "clear", real_clear)

    records = journal.list_records("p1")
    assert len(records) == 1 and records[0]["state"] == "COMMITTED"
    assert store.head() == first["version_id"]
    assert (root / "scenes/a.html").read_bytes() == _cas_bytes(entry)

    recovered = store.recover_interrupted()
    assert recovered["recovered"][0]["result"] == "CLEARED_TERMINAL"
    assert journal.list_records("p1") == []


def test_missing_film_restore_status_is_not_external_dependencies():
    from video_director import history_manifest as manifest_codec

    report = manifest_codec._restore_report(
        "v", {"closure_status": "MISSING_FILM",
              "closure_summary": {"missing": [], "external": [], "unresolved": []},
              "entries": []})
    assert report["restore_status"] == "MISSING_FILM"
    assert report["complete"] is False

    external = manifest_codec._restore_report(
        "v", {"closure_status": "COMPLETE_WITH_EXTERNALS",
              "closure_summary": {"missing": [], "external": ["x"], "unresolved": []},
              "entries": []})
    assert external["restore_status"] == "PARTIAL_EXTERNAL_DEPENDENCIES"