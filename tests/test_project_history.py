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

import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from video_director import film_document as fd
from video_director import history_manifest as manifest_codec
from video_director import history_transaction as journal
from video_director import project_history as history
from video_director import project_version_store as store_module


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
        capture_output=True, text=True, check=False,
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
    _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>scene</body></html>")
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


def test_restore_destination_rejects_history_metadata_tree(tmp_path, monkeypatch):
    """A crafted manifest must not overwrite format.json/transactions/Git DB."""
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-bytes")
    store = history.ProjectVersionStore("p1")

    for ref in (".video-director/history",
                ".video-director/history/format.json",
                ".video-director/history/transactions/x.json"):
        with pytest.raises(history.HistoryError):
            store._restore_destination(ref)
    if os.name == "nt":
        # Windows path comparison is case-insensitive; the guard must be too.
        with pytest.raises(history.HistoryError):
            store._restore_destination(".VIDEO-DIRECTOR/HISTORY/format.json")

    project_root = fd._project_root("p1")
    assert store._restore_destination("scenes/a.html") == project_root / "scenes/a.html"
    assert (root / "scenes/a.html").is_file()


def _link_directory(link: Path, target: Path) -> None:
    """Create a real Windows directory junction, or a POSIX dir symlink."""
    if sys.platform == "win32":
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True, check=False,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
    else:
        os.symlink(target, link, target_is_directory=True)


def _unlink_directory_link(link: Path) -> None:
    """Remove a junction/symlink without letting rmtree traverse it."""
    try:
        os.rmdir(link)
    except NotADirectoryError:
        link.unlink()
    except FileNotFoundError:
        pass


def _saved_project(tmp_path, monkeypatch) -> tuple[Path, object, dict]:
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene-v1</body></html>")
    store = history.ProjectVersionStore("p1")
    return root, store, store.save()


def test_restore_rejects_file_symlink_inside_project(tmp_path, monkeypatch):
    """A file link to another project file must fail before the journal exists."""
    root, store, saved = _saved_project(tmp_path, monkeypatch)
    head = store.head()
    scene = root / "scenes" / "a.html"
    target = root / "media" / "clip.mp4"
    film_before = (root / "film.html").read_bytes()
    target_before = target.read_bytes()
    scene.unlink()
    try:
        os.symlink(target, scene)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314 or exc.errno in (
                errno.EPERM, errno.EACCES):
            pytest.skip(f"OS denies file symlink creation: {exc}")
        raise

    with pytest.raises(history.HistoryError):
        store.restore(saved["version_id"])

    assert (root / "film.html").read_bytes() == film_before
    assert target.read_bytes() == target_before
    assert store.head() == head
    assert journal.list_records("p1") == []


def test_restore_rejects_directory_link_inside_project(tmp_path, monkeypatch):
    """A directory junction/symlink is an internal redirection and is refused."""
    root, store, saved = _saved_project(tmp_path, monkeypatch)
    head = store.head()
    scenes = root / "scenes"
    real = root / "scenes-real"
    scenes.rename(real)
    _link_directory(scenes, real)
    try:
        if sys.platform == "win32":
            attributes = int(getattr(scenes.lstat(), "st_file_attributes", 0))
            assert attributes & 0x400, "the junction must be a reparse point"
        film_before = (root / "film.html").read_bytes()
        scene_before = (real / "a.html").read_bytes()

        with pytest.raises(history.HistoryError):
            store.restore(saved["version_id"])

        assert (root / "film.html").read_bytes() == film_before
        assert (real / "a.html").read_bytes() == scene_before
        assert store.head() == head
        assert journal.list_records("p1") == []
    finally:
        _unlink_directory_link(scenes)


def test_restore_rejects_directory_link_pointing_outside_project(tmp_path, monkeypatch):
    """A link to an outside directory must never redirect the restore."""
    root, store, saved = _saved_project(tmp_path, monkeypatch)
    head = store.head()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "a.html"
    outside_file.write_bytes(b"outside-must-not-change")
    scenes = root / "scenes"
    real = root / "scenes-real"
    scenes.rename(real)
    _link_directory(scenes, outside)
    try:
        if sys.platform == "win32":
            attributes = int(getattr(scenes.lstat(), "st_file_attributes", 0))
            assert attributes & 0x400, "the junction must be a reparse point"
        film_before = (root / "film.html").read_bytes()
        scene_before = (real / "a.html").read_bytes()

        with pytest.raises(history.HistoryError):
            store.restore(saved["version_id"])

        assert outside_file.read_bytes() == b"outside-must-not-change"
        assert (root / "film.html").read_bytes() == film_before
        assert (real / "a.html").read_bytes() == scene_before
        assert store.head() == head
        assert journal.list_records("p1") == []
    finally:
        _unlink_directory_link(scenes)


def test_restore_recreates_missing_nested_parent_directories(tmp_path, monkeypatch):
    """First/nested restore over missing parents is still legal and complete."""
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    _write(root, "input/videos/local.mp4", b"local-v1")
    _write_manifest(root, [
        {"id": "local", "type": "video", "file": "input/videos/local.mp4"},
    ])
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    shutil.rmtree(root / "input")

    result = store.restore(saved["version_id"])

    assert result["restore_status"] == "COMPLETE"
    assert (root / "input/videos/local.mp4").read_bytes() == b"local-v1"
    assert journal.list_records("p1") == []


def test_restore_reports_missing_dependency_status(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage, b"clip-v1",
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


# ------------------------------------------- migration mapping / head integrity


def _migration_git(project_id: str):
    from video_director import history_git_store as git_store
    from video_director.project_history import _git_dir, _project_root

    git_dir = _git_dir(project_id)
    work_tree = _project_root(project_id)
    git_store.init_repository(git_dir, work_tree)
    return git_store, git_dir, work_tree


def _forge_migrated_commit(project_id: str, *, migrated_from: str,
                           entries: list[dict], parents: list[str],
                           pointer_overrides: dict[str, bytes] | None = None) -> str:
    """Create a commit that looks like a migration import, valid or not."""
    git_store, git_dir, work_tree = _migration_git(project_id)
    tree_entries: dict[str, str] = {}
    recorded = []
    for entry in entries:
        tree_entries[entry["ref"]] = git_store.write_blob(
            git_dir, work_tree,
            history._pointer_bytes(entry["kind"], entry["sha256"], entry["size_bytes"]))
        recorded.append({
            "ref": entry["ref"], "kind": entry["kind"], "sha256": entry["sha256"],
            "size_bytes": entry["size_bytes"], "cas": entry["sha256"],
        })
    for ref, payload in (pointer_overrides or {}).items():
        tree_entries[ref] = git_store.write_blob(git_dir, work_tree, payload)
    tree = git_store.build_tree(git_dir, work_tree, tree_entries)
    message = manifest_codec._message_from_manifest({
        "parent": parents[0] if parents else None,
        "parents": list(parents),
        "entries": sorted(recorded, key=lambda item: item["ref"]),
        "migrated_from_version": migrated_from,
    })
    return git_store.commit_tree(
        git_dir, work_tree, tree, message=message, parents=list(parents))


def _v1_manifest(history_root: Path, version_id: str) -> dict:
    return json.loads(
        (history_root / "snapshots" / f"{version_id}.json").read_text(encoding="utf-8"))


def _write_migration_mapping(history_root: Path, mapping: dict) -> None:
    (history_root / "migration.json").write_text(
        json.dumps({"source_format": 1, "mapping": mapping}), encoding="utf-8")


def _assert_still_v1(root: Path) -> None:
    descriptor = json.loads(
        (root / ".video-director/history/format.json").read_text(encoding="utf-8"))
    assert descriptor["format_version"] == 1, "a failed migration must not switch format"


def _single_version_project(tmp_path, monkeypatch, *, blob: bytes = b"<html></html>"):
    storage = _storage(tmp_path, monkeypatch)
    root = storage / "p1"
    root.mkdir(parents=True)
    ids = [_v1_id(1)]
    history_root = _write_v1_store(root, [
        {"version_id": ids[0], "parent": None, "created_ns": 10,
         "entries": [("film.html", "object", blob),
                     ("scenes/a.html", "object", b"<html>scene</html>")]},
    ])
    return root, history_root, ids


def test_v1_resume_rejects_mapping_to_a_foreign_commit(tmp_path, monkeypatch):
    root, history_root, ids = _single_version_project(tmp_path, monkeypatch)
    manifest = _v1_manifest(history_root, ids[0])
    forged = _forge_migrated_commit(
        "p1", migrated_from=_v1_id(9), entries=manifest["entries"], parents=[])
    _write_migration_mapping(history_root, {ids[0]: forged})

    with pytest.raises(history.HistoryError):
        history.ProjectVersionStore("p1").ensure_format()
    _assert_still_v1(root)
    assert (history_root / "snapshots" / f"{ids[0]}.json").is_file()
    assert (history_root / "objects").is_dir()


def test_v1_resume_rejects_mapping_to_a_non_commit_object(tmp_path, monkeypatch):
    root, history_root, ids = _single_version_project(tmp_path, monkeypatch)
    git_store, git_dir, work_tree = _migration_git("p1")
    blob = git_store.write_blob(git_dir, work_tree, b"not a commit")
    _write_migration_mapping(history_root, {ids[0]: blob})

    with pytest.raises(history.HistoryError):
        history.ProjectVersionStore("p1").ensure_format()
    _assert_still_v1(root)


def test_v1_resume_rejects_parent_mismatch(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = storage / "p1"
    root.mkdir(parents=True)
    ids = [_v1_id(1), _v1_id(2)]
    history_root = _write_v1_store(root, [
        {"version_id": ids[0], "parent": None, "created_ns": 10,
         "entries": [("film.html", "object", b"<html>v1</html>")]},
        {"version_id": ids[1], "parent": ids[0], "created_ns": 20,
         "entries": [("film.html", "object", b"<html>v2</html>")]},
    ])
    manifest = _v1_manifest(history_root, ids[1])
    forged = _forge_migrated_commit(
        "p1", migrated_from=ids[1], entries=manifest["entries"], parents=[])
    _write_migration_mapping(history_root, {ids[1]: forged})

    with pytest.raises(history.HistoryError):
        history.ProjectVersionStore("p1").ensure_format()
    _assert_still_v1(root)


def test_v1_resume_rejects_tree_that_omits_a_reference(tmp_path, monkeypatch):
    root, history_root, ids = _single_version_project(tmp_path, monkeypatch)
    manifest = _v1_manifest(history_root, ids[0])
    # The tree carries only the first reference; the old manifest has two.
    forged = _forge_migrated_commit(
        "p1", migrated_from=ids[0], entries=[manifest["entries"][0]], parents=[])
    _write_migration_mapping(history_root, {ids[0]: forged})

    with pytest.raises(history.HistoryError):
        history.ProjectVersionStore("p1").ensure_format()
    _assert_still_v1(root)


def test_v1_resume_rejects_mismatched_cas_pointer(tmp_path, monkeypatch):
    root, history_root, ids = _single_version_project(tmp_path, monkeypatch)
    manifest = _v1_manifest(history_root, ids[0])
    entry = manifest["entries"][0]
    forged = _forge_migrated_commit(
        "p1", migrated_from=ids[0], entries=manifest["entries"], parents=[],
        pointer_overrides={entry["ref"]: history._pointer_bytes(
            "object", "d" * 64, entry["size_bytes"])})

    _write_migration_mapping(history_root, {ids[0]: forged})
    with pytest.raises(history.HistoryError):
        history.ProjectVersionStore("p1").ensure_format()
    _assert_still_v1(root)


def test_v1_resume_rejects_unknown_or_malformed_mapping_entries(tmp_path, monkeypatch):
    for mapping in (
        {_v1_id(9): "a" * 40},      # unknown legacy version
        {_v1_id(1): "zzzz"},        # illegal commit id
        {_v1_id(1): "a" * 40},      # well-formed but nonexistent commit
    ):
        storage = _storage(tmp_path, monkeypatch)
        root = storage / "p1"
        root.mkdir(parents=True, exist_ok=True)
        ids = [_v1_id(1)]
        history_root = _write_v1_store(root, [
            {"version_id": ids[0], "parent": None, "created_ns": 10,
             "entries": [("film.html", "object", b"<html></html>")]},
        ])
        _write_migration_mapping(history_root, mapping)
        with pytest.raises(history.HistoryError):
            history.ProjectVersionStore("p1").ensure_format()
        _assert_still_v1(root)


def test_v1_migration_requires_a_unique_tip_without_head_json(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = storage / "p1"
    root.mkdir(parents=True)
    ids = [_v1_id(1), _v1_id(2)]
    history_root = _write_v1_store(root, [
        {"version_id": ids[0], "parent": None, "created_ns": 10,
         "entries": [("film.html", "object", b"<html>a</html>")]},
        {"version_id": ids[1], "parent": None, "created_ns": 20,
         "entries": [("film.html", "object", b"<html>b</html>")]},
    ])
    (history_root / "head.json").unlink()

    with pytest.raises(history.HistoryError):
        history.ProjectVersionStore("p1").ensure_format()
    _assert_still_v1(root)


def test_v1_migration_rebuilds_head_from_a_unique_tip(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = storage / "p1"
    root.mkdir(parents=True)
    ids = [_v1_id(1), _v1_id(2)]
    history_root = _write_v1_store(root, [
        {"version_id": ids[0], "parent": None, "created_ns": 10,
         "entries": [("film.html", "object", b"<html>v1</html>")]},
        {"version_id": ids[1], "parent": ids[0], "created_ns": 20,
         "entries": [("film.html", "object", b"<html>v2</html>")]},
    ])
    (history_root / "head.json").unlink()

    migrated = history.ProjectVersionStore("p1").ensure_format()
    assert migrated["format_version"] == history.FORMAT_VERSION
    assert history.ProjectVersionStore("p1").head() == migrated["version_id_map"][ids[1]]


def test_v1_migration_rejects_a_head_pointer_without_a_version(tmp_path, monkeypatch):
    root, history_root, _ids = _single_version_project(tmp_path, monkeypatch)
    (history_root / "head.json").write_text(json.dumps({"saved_ns": 1}), encoding="utf-8")

    with pytest.raises(history.HistoryError):
        history.ProjectVersionStore("p1").ensure_format()
    _assert_still_v1(root)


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
    _project_with_media("p1", storage, b"clip-bytes")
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
    _project_with_media("p1", storage, b"clip-bytes")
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


def test_unrecognized_journal_file_name_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-bytes")
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    bad = _history_root("p1") / "transactions" / "not a legal id!.json"
    bad.write_text("{}", encoding="utf-8")

    with pytest.raises(journal.TransactionError):
        store.save()
    with pytest.raises(journal.TransactionError):
        store.restore(saved["version_id"])
    with pytest.raises(journal.TransactionError):
        store.pending_transactions()
    with pytest.raises(journal.TransactionError):
        journal.list_records("p1")
    assert bad.is_file(), "an unrecognized journal file must be retained for the owner"

    bad.unlink()
    assert store.save()["version_id"]


# ------------------------------------------------ journal before-state integrity


def _journal_record(operations: list[dict]) -> dict:
    return {
        "transaction_id": "restore-before-state",
        "version_id": "f" * 40,
        "state": "PENDING",
        "created_ns": 1,
        "operations": operations,
    }


def _before_operation(**overrides) -> dict:
    operation = {
        "ref": "scenes/a.html",
        "kind": "object",
        "cas": "a" * 64,
        "after_sha": "b" * 64,
        "before_sha": "c" * 64,
        "before_exists": True,
        "before_backup": "backup-path",
    }
    operation.update(overrides)
    return operation


@pytest.mark.parametrize("operation", [
    _before_operation(before_sha=None),
    _before_operation(before_sha="not-a-digest"),
    _before_operation(before_sha=""),
    _before_operation(before_backup=None),
    _before_operation(before_backup=""),
    _before_operation(before_exists=False),  # digest + backup for a new file
    _before_operation(before_exists=False, before_sha=None),  # backup for a new file
], ids=[
    "missing-before-sha", "invalid-before-sha", "empty-before-sha",
    "missing-backup", "empty-backup",
    "new-file-with-digest-and-backup", "new-file-with-backup",
])
def test_journal_rejects_inconsistent_before_state(tmp_path, monkeypatch, operation):
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-bytes")
    history.ProjectVersionStore("p1").save()
    _write_journal("p1", _journal_record([operation]))

    with pytest.raises(journal.TransactionError):
        journal.list_pending("p1")
    with pytest.raises(journal.TransactionError):
        history.ProjectVersionStore("p1").save()
    assert _journal_path("p1", "restore-before-state").is_file()


def test_journal_rejects_missing_backup_file_before_rollback(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    store.save()
    before = (root / "scenes/a.html").read_bytes()
    transaction_id = "restore-missing-backup"
    backup = manifest_codec._backup_before_bytes(
        "p1", transaction_id, "scenes/a.html", before)
    Path(backup).unlink()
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
    with pytest.raises(RuntimeError):
        store.recover_interrupted()
    assert (root / "scenes/a.html").read_bytes() == b"current-bytes"
    assert _journal_path("p1", transaction_id).is_file()


# ------------------------------------------------------- restore phase ordering


def _file_hashes(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file() and ".video-director" not in str(path)
    }


def _target_hashes(version: dict) -> dict[str, str]:
    return {entry["ref"]: entry["sha256"] for entry in version["entries"]}


def _write_pending_journal(project_id: str, store, version: dict,
                           transaction_id: str = "restore-phase-test") -> str:
    """Persist a complete, valid PENDING journal for a saved version."""
    operations = []
    for entry in version["entries"]:
        destination = store._restore_destination(entry["ref"])
        before = destination.read_bytes() if destination.is_file() else None
        operations.append({
            "ref": entry["ref"],
            "kind": entry["kind"],
            "cas": entry["cas"],
            "after_sha": entry["sha256"],
            "before_sha": hashlib.sha256(before).hexdigest() if before is not None else None,
            "before_exists": before is not None,
            "before_backup": manifest_codec._backup_before_bytes(
                project_id, transaction_id, entry["ref"], before),
        })
    _write_journal(project_id, {
        "transaction_id": transaction_id,
        "version_id": version["version_id"],
        "state": "PENDING",
        "created_ns": 1,
        "operations": operations,
    })
    return transaction_id


def test_restore_head_failure_rolls_back_every_file(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene-v1</body></html>")
    store = history.ProjectVersionStore("p1")
    first, _entry = _restorable_version(store, root)
    before = _file_hashes(root)
    old_head = store.head()

    def failing_head(commit_id):
        raise OSError("simulated HEAD update failure")

    monkeypatch.setattr(store, "_write_head", failing_head)
    with pytest.raises(OSError):
        store.restore(first["version_id"])
    monkeypatch.setattr(store, "_write_head", store.__class__._write_head.__get__(store))

    assert _file_hashes(root) == before, "a failed HEAD update must roll back every file"
    assert store.head() == old_head
    assert journal.list_records("p1") == []


def test_restore_journal_clear_failure_keeps_target_and_stays_recoverable(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene-v1</body></html>")
    store = history.ProjectVersionStore("p1")
    first, _entry = _restorable_version(store, root)

    real_clear = journal.clear
    calls = 0

    def crashing_clear(project_id, transaction_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("simulated crash between COMMITTED and clear")
        return real_clear(project_id, transaction_id)

    monkeypatch.setattr(journal, "clear", crashing_clear)
    report = store.restore(first["version_id"])
    monkeypatch.setattr(journal, "clear", real_clear)

    # HEAD is durable: the files must stay at the target, never roll back.
    assert report["journal_pending"] is True
    assert _file_hashes(root) == _target_hashes(first)
    assert store.head() == first["version_id"]
    records = journal.list_records("p1")
    assert len(records) == 1 and records[0]["state"] == "COMMITTED"

    recovered = store.recover_interrupted()
    assert recovered["recovered"][0]["result"] == "CLEARED_TERMINAL"
    assert journal.list_records("p1") == []
    assert _file_hashes(root) == _target_hashes(first)
    assert store.head() == first["version_id"]


def test_recovery_file_write_failure_rolls_back_every_file(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene-v1</body></html>")
    store = history.ProjectVersionStore("p1")
    first, _entry = _restorable_version(store, root)
    before = _file_hashes(root)
    old_head = store.head()
    transaction_id = _write_pending_journal("p1", store, first)

    target = next(entry for entry in first["entries"] if entry["ref"] == "scenes/a.html")
    destination = store._restore_destination("scenes/a.html")
    real_writer = history._write_atomic_bytes

    def failing_writer(path, data):
        # Fail only the target bytes for one destination; rollback (which writes
        # the different before-bytes) must still succeed.
        if Path(path) == destination and hashlib.sha256(data).hexdigest() == target["sha256"]:
            raise OSError("simulated file write failure")
        return real_writer(path, data)

    monkeypatch.setattr(history, "_write_atomic_bytes", failing_writer)
    outcome = store.recover_interrupted()
    monkeypatch.setattr(history, "_write_atomic_bytes", real_writer)

    assert outcome["recovered"][0]["result"] == "ROLLED_BACK"
    assert _file_hashes(root) == before
    assert store.head() == old_head
    assert not _journal_path("p1", transaction_id).exists()


def test_recovery_file_phase_failure_rolls_back_every_file(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene-v1</body></html>")
    store = history.ProjectVersionStore("p1")
    first, _entry = _restorable_version(store, root)
    before = _file_hashes(root)
    old_head = store.head()
    transaction_id = _write_pending_journal("p1", store, first)

    # Remove the last CAS object so the file phase fails after partial writes.
    last = first["entries"][-1]
    history._object_path("p1", last["kind"], last["cas"]).unlink()

    outcome = store.recover_interrupted()
    assert outcome["recovered"][0]["result"] == "ROLLED_BACK"
    assert _file_hashes(root) == before
    assert store.head() == old_head
    assert not _journal_path("p1", transaction_id).exists()


def test_recovery_head_failure_rolls_back_every_file(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene-v1</body></html>")
    store = history.ProjectVersionStore("p1")
    first, _entry = _restorable_version(store, root)
    before = _file_hashes(root)
    old_head = store.head()
    transaction_id = _write_pending_journal("p1", store, first)

    def failing_head(commit_id):
        raise OSError("simulated HEAD update failure")

    monkeypatch.setattr(store, "_write_head", failing_head)
    outcome = store.recover_interrupted()

    assert outcome["recovered"][0]["result"] == "ROLLED_BACK"
    assert _file_hashes(root) == before
    assert store.head() == old_head
    assert not _journal_path("p1", transaction_id).exists()


def test_recovery_commit_mark_failure_keeps_files_and_resumes(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene-v1</body></html>")
    store = history.ProjectVersionStore("p1")
    first, _entry = _restorable_version(store, root)
    transaction_id = _write_pending_journal("p1", store, first)

    real_mark_state = journal.mark_state

    def failing_committed(project_id, tid, state):
        if state == "COMMITTED":
            raise OSError("simulated COMMITTED write failure")
        return real_mark_state(project_id, tid, state)

    monkeypatch.setattr(journal, "mark_state", failing_committed)
    outcome = store.recover_interrupted()
    monkeypatch.setattr(journal, "mark_state", real_mark_state)

    # HEAD was already moved; files must be the target and never rolled back.
    assert outcome["recovered"][0]["result"] == "HEAD_COMMITTED_JOURNAL_INCOMPLETE"
    assert _file_hashes(root) == _target_hashes(first)
    assert store.head() == first["version_id"]
    assert _journal_path("p1", transaction_id).is_file()

    resumed = store.recover_interrupted()
    assert resumed["recovered"][0]["result"] == "RESUMED"
    assert not _journal_path("p1", transaction_id).exists()
    assert _file_hashes(root) == _target_hashes(first)
    assert store.head() == first["version_id"]


def test_recovery_journal_clear_failure_keeps_files_and_clears_later(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene-v1</body></html>")
    store = history.ProjectVersionStore("p1")
    first, _entry = _restorable_version(store, root)
    _write_pending_journal("p1", store, first)

    real_clear = journal.clear

    def failing_clear(project_id, tid):
        raise OSError("simulated journal clear failure")

    monkeypatch.setattr(journal, "clear", failing_clear)
    outcome = store.recover_interrupted()
    monkeypatch.setattr(journal, "clear", real_clear)

    assert outcome["recovered"][0]["result"] == "HEAD_COMMITTED_JOURNAL_INCOMPLETE"
    assert _file_hashes(root) == _target_hashes(first)
    assert store.head() == first["version_id"]
    records = journal.list_records("p1")
    assert len(records) == 1 and records[0]["state"] == "COMMITTED"

    cleared = store.recover_interrupted()
    assert cleared["recovered"][0]["result"] == "CLEARED_TERMINAL"
    assert journal.list_records("p1") == []
    assert _file_hashes(root) == _target_hashes(first)
    assert store.head() == first["version_id"]


def test_recovery_fails_closed_on_mid_restore_link_and_resumes_after_repair(
        tmp_path, monkeypatch):
    """A path swapped to a junction/symlink after journalling blocks recovery.

    The project is at v2 while the pending journal restores v1, so a write
    through the link would be visible as v2 bytes turning into v1 bytes.  The
    record must be retained (never silently cleared) and v2 bytes must survive.
    Once the external change is repaired, the same journal completes and clears.
    """
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>v1</body></html>")
    store = history.ProjectVersionStore("p1")
    first, entry = _restorable_version(store, root)
    pre_head = store.head()
    assert pre_head != first["version_id"]
    v1_scene = _cas_bytes(entry)
    v2_scene = (root / "scenes" / "a.html").read_bytes()
    assert v2_scene != v1_scene

    transaction_id = _write_pending_journal("p1", store, first)
    scenes = root / "scenes"
    real = root / "scenes-real"
    film_before = (root / "film.html").read_bytes()
    scenes.rename(real)
    _link_directory(scenes, real)
    try:
        if sys.platform == "win32":
            attributes = int(getattr(scenes.lstat(), "st_file_attributes", 0))
            assert attributes & 0x400, "the junction must be a reparse point"

        with pytest.raises(history.HistoryError):
            store.recover_interrupted()

        assert (real / "a.html").read_bytes() == v2_scene, (
            "v1 bytes were written through the junction")
        assert (root / "film.html").read_bytes() == film_before
        assert store.head() == pre_head
        records = journal.list_records("p1")
        assert len(records) == 1
        assert records[0]["transaction_id"] == transaction_id
        assert records[0]["state"] == "IN_PROGRESS"
        assert _journal_path("p1", transaction_id).is_file()
    finally:
        _unlink_directory_link(scenes)
        if real.exists():
            real.rename(scenes)

    # External repair: the journal must now be re-applied, never abandoned.
    outcome = store.recover_interrupted()

    result = outcome["recovered"][0]["result"]
    assert result in {"RESUMED", "ROLLED_BACK"}
    assert journal.list_records("p1") == []
    final = (root / "scenes" / "a.html").read_bytes()
    if result == "RESUMED":
        # The journaled v1 target is committed: HEAD moves to v1.
        assert final == v1_scene
        assert store.head() == first["version_id"]
    else:
        assert final == v2_scene
        assert store.head() == pre_head


def test_rollback_ref_set_preflight_rejects_parent_child_without_side_effects(
        tmp_path, monkeypatch):
    """A file ref and its child are rejected before any backup/journal write."""
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    head = store.head()
    before = _file_hashes(root)

    forged = store.load(saved["version_id"])
    forged["entries"] = [
        dict(_object_by_ref(saved, fd.FILM_NAME), ref="media"),
        dict(_object_by_ref(saved, "media/clip.mp4"), ref="media/clip.mp4"),
    ]
    monkeypatch.setattr(store, "load", lambda _vid: dict(forged, version_id="v"))

    with pytest.raises(history.HistoryError):
        store.restore(saved["version_id"])

    transactions = _history_root("p1") / "transactions"
    assert list(transactions.glob("*.json")) == [], "no journal may be started"
    backups = _history_root("p1") / "backups"
    assert not backups.exists() or not any(backups.rglob("*")), (
        "preflight must run before any backup object is written")
    assert _transaction_backup_dirs("p1") == set()
    assert store.head() == head
    assert _file_hashes(root) == before


def test_journal_begin_rejects_parent_child_ref_set(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-bytes")

    def operation(ref: str) -> dict:
        return {
            "ref": ref, "kind": "object",
            "cas": "a" * 64, "after_sha": "b" * 64,
            "before_sha": None, "before_exists": False,
        }

    with pytest.raises(journal.TransactionError):
        journal.begin("p1", "restore-begin-conflict", version_id="f" * 40,
                      operations=[operation("media"),
                                  operation("media/clip.mp4")])
    assert not _journal_path("p1", "restore-begin-conflict").exists()


def test_ref_set_case_rules_follow_platform():
    """Windows folds case (its filesystem does); POSIX keeps refs distinct."""
    refs = ["Media/clip.mp4", "media/clip.mp4"]
    with pytest.raises(journal.TransactionError):
        journal.validate_ref_set(refs, case_insensitive=True)
    assert journal.validate_ref_set(refs, case_insensitive=False) == refs

    parent_child = ["Media", "media/clip.mp4"]
    with pytest.raises(journal.TransactionError):
        journal.validate_ref_set(parent_child, case_insensitive=True)
    assert journal.validate_ref_set(parent_child, case_insensitive=False) == parent_child

    if os.name == "nt":
        with pytest.raises(journal.TransactionError):
            journal.validate_ref_set(refs)
    else:
        assert journal.validate_ref_set(refs) == refs


def test_windows_trailing_dot_and_space_refs_are_rejected(tmp_path, monkeypatch):
    """Windows strips trailing dots/spaces, so those refs must not validate."""
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-bytes")
    store = history.ProjectVersionStore("p1")
    if os.name != "nt":
        # POSIX keeps trailing dots/spaces as literal, distinct file names.
        assert journal.validate_ref("scenes./a.html") == "scenes./a.html"
        assert journal.validate_ref("scenes/a.html") == "scenes/a.html"
        return
    for ref in (".video-director/history./format.json",
                "scenes./a.html",
                "media/clip.mp4 "):
        with pytest.raises(journal.TransactionError):
            journal.validate_ref(ref)
        with pytest.raises(history.HistoryError):
            store._restore_destination(ref)
    assert journal.validate_ref("scenes/a.html") == "scenes/a.html"
    assert store._restore_destination("scenes/a.html") == (
        fd._project_root("p1") / "scenes" / "a.html")


def _transaction_backup_dirs(project_id: str) -> set[str]:
    root = _history_root(project_id) / "backups"
    if not root.is_dir():
        return set()
    return {path.name for path in root.iterdir() if path.is_dir()}


def test_successful_restore_cleans_its_transaction_backups(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>v1</body></html>")
    store = history.ProjectVersionStore("p1")
    first, _entry = _restorable_version(store, root)
    assert _transaction_backup_dirs("p1") == set()

    result = store.restore(first["version_id"])

    assert result["journal_pending"] is False
    assert journal.list_records("p1") == []
    assert _transaction_backup_dirs("p1") == set(), (
        "a committed restore must not leak before-copies")
    assert _file_hashes(root) == _target_hashes(first)


def test_full_rollback_cleans_its_transaction_backups(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>v1</body></html>")
    store = history.ProjectVersionStore("p1")
    first, _entry = _restorable_version(store, root)
    transaction_id = _write_pending_journal("p1", store, first)
    backups = _history_root("p1") / "backups" / transaction_id
    assert any(backups.iterdir())

    # A missing CAS object forces the materialization phase to roll back.
    missing = _object_by_ref(first, "scenes/a.html")
    history._object_path("p1", missing["kind"], missing["cas"]).unlink()

    outcome = store.recover_interrupted()

    assert outcome["recovered"][0]["result"] == "ROLLED_BACK"
    assert not backups.exists(), "a full rollback must not leak before-copies"
    assert _transaction_backup_dirs("p1") == set()


def test_cleanup_backups_refuses_a_junction_backups_root(tmp_path, monkeypatch):
    """A junction at backups/ must never let cleanup delete outside files."""
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-bytes")
    history.ProjectVersionStore("p1").save()
    backups = _history_root("p1") / "backups"
    if backups.exists():
        shutil.rmtree(backups)

    outside = tmp_path / "outside-backups"
    outside.mkdir()
    transaction_id = "restore-cleanup-junction"
    sentinel = outside / transaction_id
    sentinel.mkdir()
    (sentinel / "scene.bin").write_bytes(b"must-survive")
    (outside / "keep.txt").write_bytes(b"keep")

    _link_directory(backups, outside)
    try:
        if sys.platform == "win32":
            attributes = int(getattr(backups.lstat(), "st_file_attributes", 0))
            assert attributes & 0x400, "the junction must be a reparse point"

        manifest_codec._cleanup_backups("p1", transaction_id)

        assert (sentinel / "scene.bin").read_bytes() == b"must-survive"
        assert (outside / "keep.txt").read_bytes() == b"keep"
        assert sentinel.is_dir()
    finally:
        _unlink_directory_link(backups)


def test_cleanup_backups_refuses_a_junction_video_director_ancestor(tmp_path, monkeypatch):
    """A junction at .video-director must not redirect cleanup into outside files."""
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-bytes")
    history.ProjectVersionStore("p1").save()
    dot = root / ".video-director"
    real = root / ".video-director-real"
    dot.rename(real)

    outside = tmp_path / "outside-video-director"
    transaction_id = "restore-ancestor-vd"
    sentinel_dir = outside / "history" / "backups" / transaction_id
    sentinel_dir.mkdir(parents=True)
    sentinel = sentinel_dir / "scene.bin"
    sentinel.write_bytes(b"must-survive")
    keep = outside / "keep.txt"
    keep.write_bytes(b"keep")
    _link_directory(dot, outside)
    try:
        if sys.platform == "win32":
            attributes = int(getattr(dot.lstat(), "st_file_attributes", 0))
            assert attributes & 0x400, "the junction must be a reparse point"

        manifest_codec._cleanup_backups("p1", transaction_id)

        assert sentinel.read_bytes() == b"must-survive"
        assert keep.read_bytes() == b"keep"
        assert sentinel_dir.is_dir()
        assert sorted(p.name for p in (outside / "history" / "backups").iterdir()) == [
            transaction_id]
    finally:
        _unlink_directory_link(dot)


def test_cleanup_backups_refuses_a_junction_history_ancestor(tmp_path, monkeypatch):
    """A junction at .video-director/history must not redirect cleanup either."""
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-bytes")
    history.ProjectVersionStore("p1").save()
    history_dir = root / ".video-director" / "history"
    real = root / ".video-director" / "history-real"
    history_dir.rename(real)

    outside = tmp_path / "outside-history"
    transaction_id = "restore-ancestor-history"
    sentinel_dir = outside / "backups" / transaction_id
    sentinel_dir.mkdir(parents=True)
    sentinel = sentinel_dir / "scene.bin"
    sentinel.write_bytes(b"must-survive")
    keep = outside / "keep.txt"
    keep.write_bytes(b"keep")
    _link_directory(history_dir, outside)
    try:
        if sys.platform == "win32":
            attributes = int(getattr(history_dir.lstat(), "st_file_attributes", 0))
            assert attributes & 0x400, "the junction must be a reparse point"

        manifest_codec._cleanup_backups("p1", transaction_id)

        assert sentinel.read_bytes() == b"must-survive"
        assert keep.read_bytes() == b"keep"
        assert sentinel_dir.is_dir()
        assert sorted(p.name for p in (outside / "backups").iterdir()) == [transaction_id]
    finally:
        _unlink_directory_link(history_dir)


def test_cleanup_backups_creates_nothing_without_history_root(tmp_path, monkeypatch):
    """No .video-director means nothing to clean; cleanup must not create it."""
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-bytes")
    dot = root / ".video-director"
    assert not dot.exists()

    manifest_codec._cleanup_backups("p1", "restore-absent")

    assert not dot.exists(), "cleanup must not create a history directory"


def test_cleanup_backups_removes_only_the_transaction_directory(tmp_path, monkeypatch):
    """Normal cleanup deletes the intended files and leaves sibling backups alone."""
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-bytes")
    history.ProjectVersionStore("p1").save()
    backups = _history_root("p1") / "backups"
    target = backups / "restore-safe"
    target.mkdir(parents=True)
    (target / "scenes_a.html.before").write_bytes(b"before")
    other = backups / "restore-other"
    other.mkdir(parents=True)
    (other / "keep.bin").write_bytes(b"other")

    manifest_codec._cleanup_backups("p1", "restore-safe")

    assert not target.exists()
    assert (other / "keep.bin").read_bytes() == b"other"


def test_cleanup_backups_rejects_a_trailing_dot_alias_id(tmp_path, monkeypatch):
    """An id that aliases the real directory name on Windows must not delete it."""
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-bytes")
    history.ProjectVersionStore("p1").save()
    backups = _history_root("p1") / "backups"
    real = backups / "restore-alias"
    real.mkdir(parents=True)
    (real / "scene.bin").write_bytes(b"before")

    manifest_codec._cleanup_backups("p1", "restore-alias.")

    assert (real / "scene.bin").read_bytes() == b"before"
    assert real.is_dir()


def test_crafted_journal_parent_child_refs_fail_closed(tmp_path, monkeypatch):
    """A crafted journal with a parent/child pair is rejected on read."""
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-bytes")
    store = history.ProjectVersionStore("p1")
    store.save()
    transaction_id = "restore-parent-child"
    _write_journal("p1", {
        "transaction_id": transaction_id,
        "version_id": "f" * 40,
        "state": "PENDING",
        "created_ns": 1,
        "operations": [
            {"ref": "media", "kind": "object", "cas": "a" * 64,
             "after_sha": "b" * 64, "before_sha": None, "before_exists": False},
            {"ref": "media/clip.mp4", "kind": "object", "cas": "c" * 64,
             "after_sha": "d" * 64, "before_sha": None, "before_exists": False},
        ],
    })

    with pytest.raises(journal.TransactionError):
        journal.list_pending("p1")
    with pytest.raises(journal.TransactionError):
        store.save()

    path = _journal_path("p1", transaction_id)
    assert path.is_file(), "a rejected journal must be retained, never dropped"
    assert json.loads(path.read_text(encoding="utf-8"))["state"] == "PENDING", (
        "a rejected journal must never be marked ROLLED_BACK")


def test_partial_rollback_isolates_blocked_link_and_completes_after_repair(
        tmp_path, monkeypatch):
    """One junction-blocked destination must not strand the other safe files.

    The journal also names a missing CAS object, so recovery always reaches the
    rollback phase even after the junction is repaired; that keeps HEAD fixed
    and lets the same journal be retried to completion.
    """
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>v1</body></html>")
    store = history.ProjectVersionStore("p1")
    first, _entry = _restorable_version(store, root)
    pre_head = store.head()
    before = _file_hashes(root)
    transaction_id = _write_pending_journal("p1", store, first)

    missing = _object_by_ref(first, "media/clip.mp4")
    history._object_path("p1", missing["kind"], missing["cas"]).unlink()

    scenes = root / "scenes"
    real = root / "scenes-real"
    scenes.rename(real)
    _link_directory(scenes, real)
    try:
        if sys.platform == "win32":
            attributes = int(getattr(scenes.lstat(), "st_file_attributes", 0))
            assert attributes & 0x400, "the junction must be a reparse point"

        with pytest.raises(history.HistoryError) as failure:
            store.recover_interrupted()

        message = str(failure.value)
        assert "ROLLBACK_INCOMPLETE" in message
        assert "scenes/a.html" in message
        outcome = failure.value.outcome["recovered"][0]
        assert outcome["result"] == "ROLLBACK_INCOMPLETE"
        assert outcome["failed_refs"] == ["scenes/a.html"]
        assert "film.html" in outcome["rolled_back_refs"]
        # The blocked destination was never written through the junction ...
        assert hashlib.sha256((real / "a.html").read_bytes()).hexdigest() == (
            before["scenes/a.html"])
        # ... while every other safe file already rolled back.
        assert hashlib.sha256((root / "film.html").read_bytes()).hexdigest() == (
            before["film.html"])
        assert hashlib.sha256(
            (root / "media" / "clip.mp4").read_bytes()).hexdigest() == (
                before["media/clip.mp4"])
        assert store.head() == pre_head
        record = json.loads(
            _journal_path("p1", transaction_id).read_text(encoding="utf-8"))
        assert record["state"] == "IN_PROGRESS"
        assert record["state"] != "ROLLED_BACK"
        kept = _history_root("p1") / "backups" / transaction_id
        assert any(kept.iterdir()), (
            "an incomplete rollback must keep its before-copies for retry")
    finally:
        _unlink_directory_link(scenes)
        if real.exists():
            real.rename(scenes)

    # External repair: retrying the same journal must complete the rollback.
    outcome = store.recover_interrupted()
    assert outcome["recovered"][0]["result"] == "ROLLED_BACK"
    assert journal.list_records("p1") == []
    assert not kept.exists(), "a completed rollback must delete its before-copies"
    assert store.head() == pre_head
    now = _file_hashes(root)
    assert now == before, "every restored file must match its recorded before digest"


def test_rollback_continues_after_one_injected_write_failure(
        tmp_path, monkeypatch):
    """A failed before-state write must not prevent the other files rolling back."""
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>v1</body></html>")
    store = history.ProjectVersionStore("p1")
    first, _entry = _restorable_version(store, root)
    pre_head = store.head()
    before = _file_hashes(root)
    transaction_id = _write_pending_journal("p1", store, first)

    # Force the materialization phase to fail, so recovery rolls back.
    missing = _object_by_ref(first, "scenes/a.html")
    history._object_path("p1", missing["kind"], missing["cas"]).unlink()

    blocked_ref = "media/clip.mp4"
    blocked_destination = store._restore_destination(blocked_ref)
    blocked_sha = before[blocked_ref]
    real_writer = history._write_atomic_bytes

    def failing_writer(path, data):
        if (Path(path) == blocked_destination
                and hashlib.sha256(data).hexdigest() == blocked_sha):
            raise OSError("simulated rollback write failure")
        return real_writer(path, data)

    monkeypatch.setattr(history, "_write_atomic_bytes", failing_writer)
    with pytest.raises(history.HistoryError) as failure:
        store.recover_interrupted()
    monkeypatch.setattr(history, "_write_atomic_bytes", real_writer)

    message = str(failure.value)
    assert "ROLLBACK_INCOMPLETE" in message
    assert blocked_ref in message
    # The refs around the injected failure still rolled back.
    assert hashlib.sha256((root / "film.html").read_bytes()).hexdigest() == (
        before["film.html"])
    assert hashlib.sha256(
        (root / "scenes" / "a.html").read_bytes()).hexdigest() == (
            before["scenes/a.html"])
    record = json.loads(
        _journal_path("p1", transaction_id).read_text(encoding="utf-8"))
    assert record["state"] == "IN_PROGRESS"
    assert any((_history_root("p1") / "backups" / transaction_id).iterdir()), (
        "an incomplete rollback must keep its before-copies for retry")
    assert store.head() == pre_head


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


def _write_manifest(root: Path, entries: list[dict]) -> None:
    _write(root, "assets/manifest.json",
           json.dumps(entries, ensure_ascii=False).encode("utf-8"))


def _sha_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_manifest_and_declared_local_asset_round_trip(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    _write(root, "input/videos/local.mp4", b"local-v1")
    _write_manifest(root, [
        {"id": "local", "type": "video", "file": "input/videos/local.mp4"},
    ])
    store = history.ProjectVersionStore("p1")

    saved = store.save(label="manifest-v1")

    assert saved["closure_status"] == "COMPLETE"
    refs = {entry["ref"] for entry in saved["entries"]}
    assert {"assets/manifest.json", "input/videos/local.mp4"} <= refs
    manifest_sha = _sha_file(root / "assets/manifest.json")
    asset_sha = _sha_file(root / "input/videos/local.mp4")

    _write_manifest(root, [
        {"id": "local", "type": "video", "file": "input/videos/local.mp4",
         "description": "changed-after-save"},
    ])
    _write(root, "input/videos/local.mp4", b"local-v2")

    result = store.restore(saved["version_id"])

    assert result["restore_status"] == "COMPLETE"
    assert result["complete"] is True
    assert _sha_file(root / "assets/manifest.json") == manifest_sha
    assert _sha_file(root / "input/videos/local.mp4") == asset_sha


def test_absent_manifest_keeps_existing_history_behavior(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")

    saved = store.save()

    assert saved["closure_status"] == "COMPLETE"
    assert "assets/manifest.json" not in {entry["ref"] for entry in saved["entries"]}
    assert saved["closure_summary"]["missing"] == []
    assert not (root / "assets").exists()


def test_manifest_external_asset_is_not_copied_or_restored(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    library = tmp_path / "library"
    library.mkdir()
    external = library / "lib.mp4"
    external.write_bytes(b"external-library-v1")
    _write_manifest(root, [{"id": "lib", "file": str(external)}])
    store = history.ProjectVersionStore("p1")

    saved = store.save()

    assert saved["closure_status"] == "COMPLETE_WITH_EXTERNALS"
    assert str(external) in saved["closure_summary"]["external"]
    assert str(external) not in {entry["ref"] for entry in saved["entries"]}

    external.write_bytes(b"external-library-changed")
    result = store.restore(saved["version_id"])

    assert result["restore_status"] == "PARTIAL_EXTERNAL_DEPENDENCIES"
    assert result["complete"] is False
    assert str(external) in result["external"]
    assert external.read_bytes() == b"external-library-changed"


def test_manifest_missing_declared_asset_stays_missing(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    _write_manifest(root, [{"id": "gone", "file": "input/videos/missing.mp4"}])
    store = history.ProjectVersionStore("p1")

    saved = store.save()

    assert saved["closure_status"] == "MISSING_ASSETS"
    assert "input/videos/missing.mp4" in saved["closure_summary"]["missing"]
    result = store.restore(saved["version_id"])
    assert result["restore_status"] == "PARTIAL_MISSING_ASSETS"
    assert result["complete"] is False


def test_manifest_unknown_dependency_never_reports_complete(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    _write_manifest(root, [])
    from video_director import film_dependency_closure as closure

    real_snapshot = closure._snapshot

    def drifting_snapshot(path):
        snapshot = real_snapshot(path)
        if path.name == "manifest.json":
            snapshot["stable"] = False
        return snapshot

    monkeypatch.setattr(closure, "_snapshot", drifting_snapshot)
    store = history.ProjectVersionStore("p1")

    saved = store.save()

    assert saved["closure_status"] == "UNKNOWN_ASSETS"
    unknown_refs = {item["ref"] for item in saved["closure_summary"]["unknown"]}
    assert "assets/manifest.json" in unknown_refs
    result = store.restore(saved["version_id"])
    assert result["restore_status"] == "PARTIAL_UNKNOWN_ASSETS"
    assert result["complete"] is False
    assert "assets/manifest.json" in {item["ref"] for item in result["unknown"]}


def test_manifest_declared_asset_changed_during_read_is_unknown(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    _write(root, "input/videos/local.mp4", b"asset-v1")
    _write_manifest(root, [{"id": "local", "file": "input/videos/local.mp4"}])
    from video_director import film_dependency_closure as closure

    real_snapshot = closure._snapshot

    def drifting_snapshot(path):
        snapshot = real_snapshot(path)
        if path.name == "local.mp4":
            snapshot["stable"] = False
        return snapshot

    monkeypatch.setattr(closure, "_snapshot", drifting_snapshot)
    store = history.ProjectVersionStore("p1")

    saved = store.save()

    assert saved["closure_status"] == "UNKNOWN_ASSETS"
    unknown_refs = {item["ref"] for item in saved["closure_summary"]["unknown"]}
    assert "input/videos/local.mp4" in unknown_refs
    result = store.restore(saved["version_id"])
    assert result["restore_status"] == "PARTIAL_UNKNOWN_ASSETS"
    assert result["complete"] is False
    assert "input/videos/local.mp4" in {item["ref"] for item in result["unknown"]}


def test_manifest_invalid_dependency_never_reports_complete(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    _write(root, "assets/manifest.json", b"{broken-json")
    store = history.ProjectVersionStore("p1")

    saved = store.save()

    assert saved["closure_status"] == "INVALID_ASSETS"
    invalid_refs = {item["ref"] for item in saved["closure_summary"]["invalid"]}
    assert "assets/manifest.json" in invalid_refs
    result = store.restore(saved["version_id"])
    assert result["restore_status"] == "PARTIAL_INVALID_ASSETS"
    assert result["complete"] is False
    assert "assets/manifest.json" in {item["ref"] for item in result["invalid"]}


def test_restore_report_distinguishes_unresolved_from_external():
    report = manifest_codec._restore_report(
        "v", {"closure_status": "COMPLETE_WITH_EXTERNALS",
              "closure_summary": {
                  "missing": [],
                  "external": ["https://cdn.example.com/x.png"],
                  "unresolved": ["../escape.png"],
                  "invalid": [],
                  "unknown": [],
              },
              "entries": []})
    assert report["restore_status"] == "PARTIAL_UNRESOLVED_DEPENDENCIES"
    assert report["complete"] is False
    assert report["external"] == ["https://cdn.example.com/x.png"]
    assert report["unresolved"] == ["../escape.png"]


def _history_state(project_id: str) -> dict:
    root = _history_root(project_id)
    git_dir = root / "git"
    refs = subprocess.run(
        ["git", "--git-dir", str(git_dir), "show-ref"],
        capture_output=True, text=True, check=False,
    ).stdout
    objects = sorted(
        str(path.relative_to(root))
        for path in (root / "objects").rglob("*")
        if path.is_file()
    )
    head = history.ProjectVersionStore(project_id).head()
    return {"refs": refs, "objects": objects, "head": head}


def _project_file_hashes(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file()
    }


@pytest.mark.parametrize("mode", ["unknown", "missing_sha", "mismatch"])
def test_save_rejects_unverified_film_closure_without_side_effects(
    tmp_path, monkeypatch, mode
):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    store.save()
    before_state = _history_state("p1")
    before_files = _project_file_hashes(root)

    real_closure = store_module.compute_dependency_closure

    def altered_closure(project_id):
        closure = real_closure(project_id)
        film = dict(closure["film"])
        if mode == "unknown":
            film.update(status="UNKNOWN", sha256=None)
        elif mode == "missing_sha":
            film.update(sha256=None)
        else:
            film.update(sha256=hashlib.sha256(b"different-film-bytes").hexdigest())
        return dict(closure, film=film)

    monkeypatch.setattr(store_module, "compute_dependency_closure", altered_closure)

    with pytest.raises(history.HistoryError):
        store.save()

    assert _history_state("p1") == before_state
    assert _project_file_hashes(root) == before_files


def _synthetic_closure(*, nodes=(), missing=(), unresolved=(), external=()):
    return {
        "film": {"status": "PRESENT", "sha256": "a" * 64},
        "nodes": list(nodes),
        "missing": list(missing),
        "unresolved": list(unresolved),
        "external": list(external),
    }


@pytest.mark.parametrize(("closure", "expected"), [
    (_synthetic_closure(unresolved=[{"ref": "u"}]), "UNRESOLVED_ASSETS"),
    (_synthetic_closure(external=[{"ref": "e"}]), "COMPLETE_WITH_EXTERNALS"),
    (_synthetic_closure(unresolved=[{"ref": "u"}], external=[{"ref": "e"}]),
     "UNRESOLVED_ASSETS"),
    (_synthetic_closure(nodes=[{"status": "UNKNOWN"}], unresolved=[{"ref": "u"}]),
     "UNKNOWN_ASSETS"),
    (_synthetic_closure(nodes=[{"status": "INVALID"}]), "INVALID_ASSETS"),
    (_synthetic_closure(nodes=[{"status": "MISSING"}]), "MISSING_ASSETS"),
    (_synthetic_closure(), "COMPLETE"),
])
def test_closure_status_separates_unresolved_from_external(closure, expected):
    assert history._closure_status(closure) == expected


def test_save_records_unresolved_separately_and_restore_reports_it(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    film = _FILM.replace("media/clip.mp4#t=0,1", "../../escape.mp4#t=0,1")
    _write(root, "film.html", film.encode("utf-8"))
    store = history.ProjectVersionStore("p1")

    saved = store.save()

    assert saved["closure_status"] == "UNRESOLVED_ASSETS"
    assert any(
        ref.startswith("../../escape.mp4")
        for ref in saved["closure_summary"]["unresolved"]
    )
    result = store.restore(saved["version_id"])
    assert result["restore_status"] == "PARTIAL_UNRESOLVED_DEPENDENCIES"
    assert result["complete"] is False
    assert any(ref.startswith("../../escape.mp4") for ref in result["unresolved"])


def test_restore_report_reads_legacy_manifest_without_new_summary_keys():
    legacy_external = manifest_codec._restore_report(
        "v", {"closure_status": "COMPLETE_WITH_EXTERNALS",
              "closure_summary": {"missing": [], "external": ["e"], "unresolved": []},
              "entries": []})
    assert legacy_external["restore_status"] == "PARTIAL_EXTERNAL_DEPENDENCIES"
    assert legacy_external["invalid"] == []
    assert legacy_external["unknown"] == []

    legacy_unresolved = manifest_codec._restore_report(
        "v", {"closure_status": "COMPLETE_WITH_EXTERNALS",
              "closure_summary": {"missing": [], "external": ["e"], "unresolved": ["u"]},
              "entries": []})
    assert legacy_unresolved["restore_status"] == "PARTIAL_UNRESOLVED_DEPENDENCIES"
    assert legacy_unresolved["external"] == ["e"]
    assert legacy_unresolved["unresolved"] == ["u"]


# ------------------------------------------------ history metadata root guard


_PROJECT_CONTENT = ("film.html", "scenes/a.html", "media/clip.mp4")


def _files_state(root: Path) -> dict[str, bytes]:
    """Exact bytes of every file under a real (junction-free) directory."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*") if path.is_file()
    }


def _project_content(root: Path) -> dict[str, bytes]:
    return {rel: (root / rel).read_bytes() for rel in _PROJECT_CONTENT}


def _seed_history_tree(history_root: Path, transaction_id: str) -> None:
    """A forged metadata tree that must never be read, written or accepted."""
    (history_root / "format.json").write_text(
        json.dumps({"format_version": history.FORMAT_VERSION}), encoding="utf-8")
    (history_root / "git").mkdir()
    (history_root / "git" / "HEAD").write_bytes(b"outside-head")
    media = history_root / "objects" / "media"
    media.mkdir(parents=True)
    (media / hashlib.sha256(b"outside").hexdigest()).write_bytes(b"outside-object")
    transactions = history_root / "transactions"
    transactions.mkdir()
    (transactions / f"{transaction_id}.json").write_text(
        json.dumps({"transaction_id": transaction_id}), encoding="utf-8")
    backup = history_root / "backups" / transaction_id
    backup.mkdir(parents=True)
    (backup / "scene.bin").write_bytes(b"outside-backup")
    (history_root / "sentinel.bin").write_bytes(b"outside-sentinel")


def _outside_target(tmp_path: Path, component: str, transaction_id: str) -> Path:
    """Build the outside directory a planted junction points at."""
    target = tmp_path / f"outside-{component.replace('/', '-')}"
    target.mkdir()
    (target / "sentinel.bin").write_bytes(b"outside-sentinel")
    if component == ".video-director":
        (target / "history").mkdir()
        _seed_history_tree(target / "history", transaction_id)
    elif component in (".video-director/history",):
        _seed_history_tree(target, transaction_id)
    elif component.endswith("/git"):
        (target / "HEAD").write_bytes(b"outside-head")
        (target / "objects").mkdir()
        (target / "objects" / hashlib.sha256(b"outside").hexdigest()).write_bytes(
            b"outside-git-object")
    elif component.endswith("/objects"):
        media = target / "media"
        media.mkdir()
        (media / hashlib.sha256(b"outside").hexdigest()).write_bytes(b"outside-media")
    elif component.endswith("/objects/media"):
        (target / hashlib.sha256(b"outside").hexdigest()).write_bytes(b"outside-media")
    elif component.endswith("/transactions"):
        (target / f"{transaction_id}.json").write_text(
            json.dumps({"transaction_id": transaction_id}), encoding="utf-8")
    elif component.endswith("/backups"):
        (target / transaction_id).mkdir()
        (target / transaction_id / "scene.bin").write_bytes(b"outside-backup")
    return target


def _replace_with_junction(component: Path, target: Path) -> Path | None:
    """Rename an existing real directory aside and plant a junction in its place."""
    real = None
    if component.exists() or component.is_symlink():
        real = component.with_name(component.name + "-real")
        component.rename(real)
    else:
        component.parent.mkdir(parents=True, exist_ok=True)
    _link_directory(component, target)
    return real


def _restore_real_directory(component: Path, real: Path | None) -> None:
    _unlink_directory_link(component)
    if real is not None and real.exists() and not component.exists():
        real.rename(component)


def _assert_reparse_point(path: Path) -> None:
    if sys.platform == "win32":
        attributes = int(getattr(path.lstat(), "st_file_attributes", 0))
        assert attributes & 0x400, "the junction must be a reparse point"


@pytest.mark.parametrize("component", [
    ".video-director",
    ".video-director/history",
    ".video-director/history/git",
    ".video-director/history/objects",
    ".video-director/history/objects/media",
    ".video-director/history/transactions",
    ".video-director/history/backups",
])
def test_history_metadata_junction_fails_closed(component, tmp_path, monkeypatch):
    """Every History metadata root refuses a junction instead of following it."""
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    transaction_id = "restore-root-guard"

    target = _outside_target(tmp_path, component, transaction_id)
    outside_before = _files_state(target)
    project_before = _project_content(root)
    path = root / component
    real = _replace_with_junction(path, target)
    try:
        _assert_reparse_point(path)

        save_refused = component != ".video-director/history/backups" and not (
            component.endswith("/objects/media"))
        if save_refused:
            with pytest.raises(RuntimeError):
                store.save()
        if component in (".video-director", ".video-director/history",
                         ".video-director/history/git",
                         ".video-director/history/objects"):
            with pytest.raises(history.HistoryError):
                store.restore(saved["version_id"])
        if component in (".video-director", ".video-director/history",
                         ".video-director/history/git"):
            with pytest.raises(history.HistoryError):
                store.head()
        if component in (".video-director", ".video-director/history",
                         ".video-director/history/transactions"):
            with pytest.raises(RuntimeError):
                store.pending_transactions()
        if component in (".video-director", ".video-director/history",
                         ".video-director/history/backups"):
            with pytest.raises(RuntimeError):
                manifest_codec._backup_before_bytes(
                    "p1", transaction_id, "scenes/a.html", b"before-bytes")
            with pytest.raises(RuntimeError):
                store.restore(saved["version_id"])
        if component.endswith("/objects/media"):
            with pytest.raises(history.HistoryError):
                history._store_object(
                    "p1", b"x" * (history.MEDIA_THRESHOLD_BYTES + 1))
        if component.endswith("/backups"):
            # Terminal cleanup must silently do nothing, never delete outside.
            manifest_codec._cleanup_backups("p1", transaction_id)

        assert _files_state(target) == outside_before, (
            f"outside files changed through the {component} junction")
        assert _project_content(root) == project_before
    finally:
        _restore_real_directory(path, real)


def test_history_transaction_id_junction_fails_closed(tmp_path, monkeypatch):
    """A junction planted at backups/<transaction id> blocks backup read/write."""
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage, b"clip-v1",
                  b"<html><head></head><body>scene</body></html>")
    transaction_id = "restore-child-guard"
    backups = _history_root("p1") / "backups"
    backups.mkdir(exist_ok=True)
    target = tmp_path / "outside-transaction-child"
    target.mkdir()
    sentinel = target / "scene.bin"
    sentinel.write_bytes(b"outside-must-survive")
    outside_before = _files_state(target)
    child = backups / transaction_id
    _link_directory(child, target)
    try:
        _assert_reparse_point(child)
        with pytest.raises(RuntimeError):
            manifest_codec._backup_before_bytes(
                "p1", transaction_id, "scenes/a.html", b"before-bytes")

        record = {"transaction_id": transaction_id}
        operation = {
            "ref": "scenes/a.html",
            "before_backup": str(child / "scene.bin"),
            "before_sha": hashlib.sha256(b"outside-must-survive").hexdigest(),
        }
        with pytest.raises(RuntimeError):
            manifest_codec._validated_backup("p1", record, operation)

        manifest_codec._cleanup_backups("p1", transaction_id)

        assert _files_state(target) == outside_before
        assert sentinel.read_bytes() == b"outside-must-survive"
    finally:
        _unlink_directory_link(child)


def test_absent_history_root_created_one_level_and_ancestor_junction_refused(
        tmp_path, monkeypatch):
    """A missing history tree is created one level at a time; a planted ancestor
    junction is refused instead of being followed and populated outside."""
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b"<html><head></head><body>scene</body></html>")
    dot = root / ".video-director"
    assert not dot.exists()

    created = history._history_root("p1")

    assert created == dot / "history"
    assert dot.is_dir() and created.is_dir()
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    store.restore(saved["version_id"])

    storage2 = tmp_path / "storage2"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage2))
    root2 = _make_project("p2", storage2, b"clip-v1",
                          b"<html><head></head><body>scene2</body></html>")
    outside = tmp_path / "outside-absent-history"
    outside.mkdir()
    keep = outside / "keep.txt"
    keep.write_bytes(b"outside-must-survive")
    _link_directory(root2 / ".video-director", outside)
    try:
        _assert_reparse_point(root2 / ".video-director")
        with pytest.raises(history.HistoryError):
            history._history_root("p2")
        assert sorted(entry.name for entry in outside.iterdir()) == ["keep.txt"]
        assert keep.read_bytes() == b"outside-must-survive"
    finally:
        _unlink_directory_link(root2 / ".video-director")


def _link_file(link: Path, target: Path) -> None:
    """Create a file symlink, skipping when the OS denies the privilege."""
    try:
        os.symlink(target, link)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314 or exc.errno in (
                errno.EPERM, errno.EACCES):
            pytest.skip(f"OS denies file symlink creation: {exc}")
        raise


def test_head_ref_refuses_a_linked_packed_refs(tmp_path, monkeypatch):
    """A symlinked packed-refs must never supply an outside commit id."""
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage, b"clip-v1",
                  b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    git_dir = history._git_dir("p1")
    (git_dir / "refs" / "heads" / "main").unlink()
    outside = tmp_path / "outside-packed-refs"
    outside.write_bytes(f"{saved['version_id']} refs/heads/main\n".encode())
    before = outside.read_bytes()
    packed = git_dir / "packed-refs"
    packed.unlink(missing_ok=True)
    _link_file(packed, outside)
    try:
        assert manifest_codec.read_head_ref("p1") == (None, "corrupt")
        with pytest.raises(history.HistoryError):
            store.head()
        assert outside.read_bytes() == before
    finally:
        packed.unlink(missing_ok=True)


def test_ensure_format_refuses_a_linked_format_descriptor(tmp_path, monkeypatch):
    """format.json is never read through a file symlink."""
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage, b"clip-v1",
                  b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    store.save()
    format_path = history._history_root("p1") / "format.json"
    outside = tmp_path / "outside-format.json"
    outside.write_text(json.dumps({"format_version": history.FORMAT_VERSION}),
                       encoding="utf-8")
    before = outside.read_bytes()
    format_path.unlink()
    _link_file(format_path, outside)
    try:
        with pytest.raises(history.HistoryError, match="format.json"):
            store.ensure_format()
        assert outside.read_bytes() == before
    finally:
        format_path.unlink(missing_ok=True)


def test_v1_migration_refuses_a_linked_migration_journal(tmp_path, monkeypatch):
    """migration.json is never read through a file symlink."""
    _root, history_root, _ids = _single_version_project(tmp_path, monkeypatch)
    outside = tmp_path / "outside-migration.json"
    outside.write_text(json.dumps({"source_format": 1, "mapping": {}}),
                       encoding="utf-8")
    before = outside.read_bytes()
    migration = history_root / "migration.json"
    _link_file(migration, outside)
    try:
        with pytest.raises(history.HistoryError, match="migration.json"):
            history.ProjectVersionStore("p1").ensure_format()
        assert outside.read_bytes() == before
    finally:
        migration.unlink(missing_ok=True)


def test_v1_migration_refuses_a_linked_head_descriptor(tmp_path, monkeypatch):
    """head.json is never read through a file symlink."""
    _root, history_root, ids = _single_version_project(tmp_path, monkeypatch)
    outside = tmp_path / "outside-head.json"
    outside.write_text(json.dumps({"version_id": ids[0]}), encoding="utf-8")
    before = outside.read_bytes()
    head_path = history_root / "head.json"
    head_path.unlink()
    _link_file(head_path, outside)
    try:
        with pytest.raises(history.HistoryError, match="head.json"):
            history.ProjectVersionStore("p1").ensure_format()
        assert outside.read_bytes() == before
    finally:
        head_path.unlink(missing_ok=True)


def test_v1_migration_refuses_a_linked_snapshot(tmp_path, monkeypatch):
    """A snapshots/*.json file symlink is never read."""
    _root, history_root, ids = _single_version_project(tmp_path, monkeypatch)
    snapshot = history_root / "snapshots" / f"{ids[0]}.json"
    outside = tmp_path / "outside-snapshot.json"
    outside.write_text(snapshot.read_text(encoding="utf-8"), encoding="utf-8")
    before = outside.read_bytes()
    snapshot.unlink()
    _link_file(snapshot, outside)
    try:
        with pytest.raises(history.HistoryError, match="metadata file is a link"):
            history.ProjectVersionStore("p1").ensure_format()
        assert outside.read_bytes() == before
    finally:
        snapshot.unlink(missing_ok=True)


def test_v1_migration_refuses_a_junction_snapshots_root(tmp_path, monkeypatch):
    """A junction at snapshots/ must not read legacy manifests outside."""
    _root, history_root, ids = _single_version_project(tmp_path, monkeypatch)
    snapshots = history_root / "snapshots"
    real = history_root / "snapshots-real"
    snapshots.rename(real)
    outside = tmp_path / "outside-snapshots-root"
    outside.mkdir()
    forged = outside / f"{ids[0]}.json"
    forged.write_text((real / f"{ids[0]}.json").read_text(encoding="utf-8"),
                      encoding="utf-8")
    keep = outside / "keep.txt"
    keep.write_bytes(b"outside-must-survive")
    before = _files_state(outside)
    _link_directory(snapshots, outside)
    try:
        _assert_reparse_point(snapshots)
        with pytest.raises(history.HistoryError):
            history.ProjectVersionStore("p1").ensure_format()
        assert _files_state(outside) == before
    finally:
        _unlink_directory_link(snapshots)


def test_pending_transactions_refuses_a_linked_journal_file(tmp_path, monkeypatch):
    """A transactions/*.json file symlink is neither accepted nor cleared."""
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage, b"clip-v1",
                  b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    store.save()
    transaction_id = "restore-linked-journal"
    outside = tmp_path / "outside-journal.json"
    outside.write_text(json.dumps({
        "transaction_id": transaction_id, "version_id": "f" * 40,
        "state": "PENDING", "created_ns": 1, "operations": [],
    }), encoding="utf-8")
    before = outside.read_bytes()
    path = history._history_root("p1") / "transactions" / f"{transaction_id}.json"
    _link_file(path, outside)
    try:
        with pytest.raises(journal.TransactionError):
            store.pending_transactions()
        with pytest.raises(journal.TransactionError):
            journal.read("p1", transaction_id)
        assert outside.read_bytes() == before
        assert path.is_symlink()
    finally:
        path.unlink(missing_ok=True)


# ------------------------------------------------- B2 shared asset History CAS


def _shared_library_asset(
    storage: Path,
    asset_id: str = "lib-clip",
    data: bytes = b"library-v1",
    asset_type: str = "video",
) -> tuple[Path, str]:
    library = storage / "assets" / "local"
    library.mkdir(parents=True, exist_ok=True)
    payload = library / f"{asset_id}.mp4"
    payload.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    catalog = {
        asset_id: {
            "asset_id": asset_id,
            "type": asset_type,
            "file": str(payload),
            "content_hash": digest,
        }
    }
    (storage / "assets" / "catalog.json").write_text(
        json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    (storage / "assets" / ".catalog.lock").write_bytes(b"0")
    return payload, digest


def _update_shared_catalog(
    storage: Path, asset_id: str, payload: Path, data: bytes,
) -> str:
    digest = hashlib.sha256(data).hexdigest()
    catalog_path = storage / "assets" / "catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog[asset_id]["file"] = str(payload)
    catalog[asset_id]["content_hash"] = digest
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    return digest


def _use_shared_asset_graph(
    monkeypatch,
    *,
    asset_id: str = "lib-clip",
    digest: str | None = None,
    size_bytes: int | None = None,
    status: str = "PRESENT",
    reason: str | None = None,
    storage_scope: str = "asset_library",
    asset_type: str = "video",
):
    real_closure = store_module.compute_dependency_closure

    def fake_closure(project_id):
        closure = real_closure(project_id)
        node = {
            "id": f"asset:{asset_id}",
            "node_type": "asset",
            "asset_id": asset_id,
            "status": status,
            "reason": reason,
            "sha256": digest if status == "PRESENT" else None,
            "size_bytes": size_bytes if status == "PRESENT" else None,
            "asset_type": asset_type,
            "storage_scope": storage_scope,
            "catalog_content_hash": None,
        }
        return dict(closure, asset_graph={
            "schema_version": 1,
            "catalog": {"status": "PRESENT", "reason": None},
            "nodes": [node],
            "edges": [],
            "issues": [],
        })

    monkeypatch.setattr(store_module, "compute_dependency_closure", fake_closure)


def _asset_entry(manifest: dict) -> dict:
    return next(
        entry for entry in manifest["entries"]
        if entry.get("entry_type") == "asset_id"
    )


def _asset_library_state(storage: Path) -> dict[str, tuple[bytes, int, int]]:
    root = storage / "assets"
    state = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            info = path.stat()
            state[path.relative_to(root).as_posix()] = (
                path.read_bytes(), info.st_size, info.st_mtime_ns)
    return state


def _forge_version_commit(store, manifest: dict, tree_payloads: dict[str, bytes]) -> str:
    from video_director import history_git_store as git_store

    git_dir = _history_root("p1") / "git"
    work_tree = store.work_tree
    tree_entries = {
        ref: git_store.write_blob(git_dir, work_tree, payload)
        for ref, payload in tree_payloads.items()
    }
    tree_id = git_store.build_tree(git_dir, work_tree, tree_entries)
    commit_id = git_store.commit_tree(
        git_dir, work_tree, tree_id,
        message=manifest_codec._message_from_manifest(manifest),
        parents=[],
    )
    git_store.update_ref(
        git_dir, work_tree, f"refs/heads/version/{commit_id}", commit_id)
    return commit_id


def test_shared_library_asset_save_keeps_old_bytes_after_catalog_replacement(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-v1")
    payload, digest = _shared_library_asset(storage, "lib-clip", b"library-v1")
    _use_shared_asset_graph(
        monkeypatch, asset_id="lib-clip", digest=digest, size_bytes=len(b"library-v1"))
    store = history.ProjectVersionStore("p1")

    saved = store.save(label="v1")

    entry = _asset_entry(saved)
    assert entry["ref"] == "asset-id/lib-clip"
    assert entry["asset_id"] == "lib-clip"
    assert entry["sha256"] == digest
    assert entry["cas"] == digest
    assert entry["size_bytes"] == len(b"library-v1")
    assert entry["asset_type"] == "video"
    assert entry["storage_scope"] == "asset_library"
    cas_path = history._object_path("p1", entry["kind"], entry["cas"])
    assert cas_path.read_bytes() == b"library-v1"
    assert store.verify()["problems"] == []

    payload.write_bytes(b"library-v2")
    _update_shared_catalog(storage, "lib-clip", payload, b"library-v2")
    before_library = _asset_library_state(storage)

    assert store.read_asset_bytes(saved["version_id"], "lib-clip") == b"library-v1"
    loaded = store.load(saved["version_id"])
    assert _asset_entry(loaded)["sha256"] == digest
    assert store.verify()["problems"] == []
    before_project = _project_file_hashes(root)
    with pytest.raises(history.HistoryError, match="SHA 不一致"):
        store.restore(saved["version_id"])
    assert _project_file_hashes(root) == before_project

    # A conflicting Asset ID content is refused without touching Library.
    assert payload.read_bytes() == b"library-v2"
    assert _asset_library_state(storage) == before_library


def test_same_asset_id_with_changed_sha_keeps_both_historical_versions(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-v1")
    payload, digest1 = _shared_library_asset(storage, "lib-clip", b"library-v1")
    _use_shared_asset_graph(
        monkeypatch, asset_id="lib-clip", digest=digest1, size_bytes=len(b"library-v1"))
    store = history.ProjectVersionStore("p1")
    first = store.save(label="v1")

    payload.write_bytes(b"library-v2-newer")
    digest2 = _update_shared_catalog(storage, "lib-clip", payload, b"library-v2-newer")
    _use_shared_asset_graph(
        monkeypatch, asset_id="lib-clip", digest=digest2, size_bytes=len(b"library-v2-newer"))
    second = store.save(label="v2")

    first_entry = _asset_entry(first)
    second_entry = _asset_entry(second)
    assert first_entry["asset_id"] == second_entry["asset_id"] == "lib-clip"
    assert first_entry["sha256"] == digest1
    assert second_entry["sha256"] == digest2
    assert first_entry["cas"] != second_entry["cas"]
    assert store.read_asset_bytes(first["version_id"], "lib-clip") == b"library-v1"
    assert store.read_asset_bytes(second["version_id"], "lib-clip") == b"library-v2-newer"
    assert store.load(first["version_id"])["entries"]
    assert store.verify()["problems"] == []
    diff = store.diff(first["version_id"], second["version_id"])
    assert "asset-id/lib-clip" in diff["changed"]
    assert payload.read_bytes() == b"library-v2-newer"


def test_shared_asset_cas_missing_object_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-v1")
    _payload, digest = _shared_library_asset(storage, "lib-clip", b"library-v1")
    _use_shared_asset_graph(
        monkeypatch, asset_id="lib-clip", digest=digest, size_bytes=len(b"library-v1"))
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    entry = _asset_entry(saved)
    history._object_path("p1", entry["kind"], entry["cas"]).unlink()
    before_files = _project_file_hashes(root)
    before_library = _asset_library_state(storage)

    with pytest.raises(history.HistoryError):
        store.read_asset_bytes(saved["version_id"], "lib-clip")
    problems = store.verify()["problems"]
    assert any(problem["ref"] == "asset-id/lib-clip"
               and problem["problem"] == "OBJECT_MISSING" for problem in problems)
    with pytest.raises(history.HistoryError):
        store.restore(saved["version_id"])
    assert _project_file_hashes(root) == before_files
    assert _asset_library_state(storage) == before_library


def test_shared_asset_cas_corrupt_object_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-v1")
    _payload, digest = _shared_library_asset(storage, "lib-clip", b"library-v1")
    _use_shared_asset_graph(
        monkeypatch, asset_id="lib-clip", digest=digest, size_bytes=len(b"library-v1"))
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    entry = _asset_entry(saved)
    history._object_path("p1", entry["kind"], entry["cas"]).write_bytes(b"corrupted")
    before_library = _asset_library_state(storage)

    with pytest.raises(history.HistoryError):
        store.read_asset_bytes(saved["version_id"], "lib-clip")
    problems = store.verify()["problems"]
    assert any(problem["ref"] == "asset-id/lib-clip"
               and problem["problem"] == "DIGEST_MISMATCH" for problem in problems)
    with pytest.raises(history.HistoryError):
        store.restore(saved["version_id"])
    assert _asset_library_state(storage) == before_library


def test_shared_asset_manifest_and_pointer_mismatch_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-v1")
    _payload, digest = _shared_library_asset(storage, "lib-clip", b"library-v1")
    _use_shared_asset_graph(
        monkeypatch, asset_id="lib-clip", digest=digest, size_bytes=len(b"library-v1"))
    store = history.ProjectVersionStore("p1")
    store.save()
    ref = "asset-id/lib-clip"
    entry = {
        "ref": ref,
        "entry_type": "asset_id",
        "asset_id": "lib-clip",
        "asset_type": "video",
        "storage_scope": "asset_library",
        "kind": "object",
        "sha256": digest,
        "size_bytes": len(b"library-v1"),
        "cas": digest,
    }
    manifest = {
        "parent": None,
        "parents": [],
        "film_revision": "x",
        "film_sha256": digest,
        "entries": [entry],
        "closure_status": "COMPLETE",
        "closure_summary": {},
    }
    wrong_pointer = history._pointer_bytes(
        "object", "f" * 64, len(b"library-v1"))
    forged = _forge_version_commit(store, manifest, {ref: wrong_pointer})

    with pytest.raises(history.HistoryError):
        store.load(forged)
    problems = store.verify()["problems"]
    assert any(problem["version_id"] == forged for problem in problems)


def test_shared_asset_manifest_metadata_is_validated(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-v1")
    _payload, digest = _shared_library_asset(storage, "lib-clip", b"library-v1")
    _use_shared_asset_graph(
        monkeypatch, asset_id="lib-clip", digest=digest, size_bytes=len(b"library-v1"))
    store = history.ProjectVersionStore("p1")
    base = store.save()
    good = _asset_entry(base)
    pointer = history._pointer_bytes(good["kind"], digest, len(b"library-v1"))
    for overrides in (
        {"asset_id": "other-id"},
        {"storage_scope": "bad scope!"},
        {"asset_type": ""},
        {"entry_type": "unknown_type"},
        {"asset_metadata": {"zone": "outside", "suffix": ".mp4", "catalog": {}}},
        {"asset_metadata": {"zone": "local", "suffix": "..", "catalog": {}}},
        {"asset_metadata": {"zone": "local", "suffix": ".mp4", "catalog": {"file": "/tmp/x"}}},
    ):
        entry = dict(good, **overrides)
        manifest = {
            "parent": None,
            "parents": [],
            "film_revision": "x",
            "film_sha256": digest,
            "entries": [entry],
            "closure_status": "COMPLETE",
            "closure_summary": {},
        }
        forged = _forge_version_commit(store, manifest, {good["ref"]: pointer})
        with pytest.raises(history.HistoryError):
            store.load(forged)


def test_shared_asset_graph_sha_mismatch_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-v1")
    _payload, _digest = _shared_library_asset(storage, "lib-clip", b"library-v1")
    before_library = _asset_library_state(storage)
    _use_shared_asset_graph(
        monkeypatch, asset_id="lib-clip", digest="0" * 64,
        size_bytes=len(b"library-v1"))
    store = history.ProjectVersionStore("p1")

    with pytest.raises(history.HistoryError):
        store.save()

    assert store.head() is None
    assert store.versions() == []
    assert _asset_library_state(storage) == before_library


@pytest.mark.parametrize(("status", "expected_closure", "bucket", "expected_restore"), [
    ("MISSING", "MISSING_ASSETS", "missing", "PARTIAL_MISSING_ASSETS"),
    ("CATALOG_ENTRY_MISSING", "MISSING_ASSETS", "missing", "PARTIAL_MISSING_ASSETS"),
    ("UNSAFE_PATH", "INVALID_ASSETS", "invalid", "PARTIAL_INVALID_ASSETS"),
    ("CONTENT_MISMATCH", "INVALID_ASSETS", "invalid", "PARTIAL_INVALID_ASSETS"),
    ("UNKNOWN", "UNKNOWN_ASSETS", "unknown", "PARTIAL_UNKNOWN_ASSETS"),
    ("CHANGED_DURING_READ", "UNKNOWN_ASSETS", "unknown", "PARTIAL_UNKNOWN_ASSETS"),
])
def test_non_present_shared_asset_degrades_closure_without_asset_entry(
        tmp_path, monkeypatch, status, expected_closure, bucket, expected_restore):
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-v1")
    _shared_library_asset(storage, "lib-clip", b"library-v1")
    _use_shared_asset_graph(
        monkeypatch, asset_id="lib-clip", status=status, reason=f"SIMULATED_{status}")
    store = history.ProjectVersionStore("p1")

    saved = store.save()

    assert saved["closure_status"] == expected_closure
    assert not any(entry.get("entry_type") == "asset_id" for entry in saved["entries"])
    node_ref = "asset:lib-clip"
    if bucket == "missing":
        assert node_ref in saved["closure_summary"]["missing"]
    else:
        assert any(item["ref"] == node_ref and item["reason"] == f"SIMULATED_{status}"
                   for item in saved["closure_summary"][bucket])
    assert store.verify()["problems"] == []
    result = store.restore(saved["version_id"])
    assert result["restore_status"] == expected_restore
    assert result["complete"] is False
    assert result["asset_entries"] == 0


def test_legacy_manifest_without_entry_type_remains_readable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project_with_media("p1", storage, b"clip-v1")
    store = history.ProjectVersionStore("p1")
    store.ensure_format()
    store._ensure_git()
    data = b"legacy-project-bytes"
    digest = hashlib.sha256(data).hexdigest()
    ref = "media/legacy.bin"
    manifest = {
        "parent": None,
        "parents": [],
        "film_revision": "legacy-rev",
        "film_sha256": digest,
        "entries": [{
            "ref": ref,
            "kind": "object",
            "sha256": digest,
            "size_bytes": len(data),
            "cas": digest,
            "source": "closure",
        }],
        "closure_status": "COMPLETE",
        "closure_summary": {"missing": [], "external": [], "unresolved": []},
    }
    pointer = history._pointer_bytes("object", digest, len(data))
    commit_id = _forge_version_commit(store, manifest, {ref: pointer})
    history._write_atomic_bytes(
        history._object_path("p1", "object", digest), data)

    loaded = store.load(commit_id)
    assert loaded["entries"] == [{
        "ref": ref,
        "entry_type": "project_file",
        "kind": "object",
        "sha256": digest,
        "size_bytes": len(data),
        "cas": digest,
        "source": "closure",
    }]
    with pytest.raises(history.HistoryError):
        store.read_asset_bytes(commit_id, "lib-clip")
    assert store.verify()["problems"] == []


# ------------------------------- Batch IV: real B1 Asset Graph + B2 CAS integration


_REAL_B1_FILM = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90"></head>
<body><section id="clip-track" data-label="clip">
<video id="v1" src="media/clip.mp4#t=0,2" at="0" data-asset-id="lib-clip"
 style="left:0px;top:0px;width:160px;height:90px"></video>
</section></body></html>"""


def _real_b1_library_project(
    tmp_path, monkeypatch, *, catalog_mode: str = "present",
    library_data: bytes = b"library-video-v1",
):
    """Real project + real storage/assets catalog for genuine B1 closure tests."""
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p1"
    (root / "media").mkdir(parents=True)
    (root / "film.html").write_text(_REAL_B1_FILM, encoding="utf-8")
    (root / "media" / "clip.mp4").write_bytes(b"clip-bytes")
    library_dir = storage / "assets" / "local"
    library_dir.mkdir(parents=True)
    payload = library_dir / "lib-clip.mp4"
    payload.write_bytes(library_data)
    digest = hashlib.sha256(library_data).hexdigest()
    if catalog_mode != "absent":
        content_hash = "0" * 64 if catalog_mode == "mismatch" else digest
        catalog = {
            "lib-clip": {
                "asset_id": "lib-clip",
                "type": "video",
                "source": "user",
                "file": str(payload),
                "content_hash": content_hash,
                "tags": [],
                "description": "",
                "created_at": 1,
            }
        }
        (storage / "assets" / "catalog.json").write_text(
            json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    return storage, root, payload, library_data


def _real_b1_asset_node(project_id: str) -> dict:
    closure = store_module.compute_dependency_closure(project_id)
    return next(
        node for node in closure["asset_graph"]["nodes"]
        if node.get("node_type") == "asset" and node.get("asset_id") == "lib-clip"
    )


def test_real_b1_graph_to_b2_cas_reads_old_bytes_after_library_replacement(
        tmp_path, monkeypatch):
    storage, root, payload, library_data = _real_b1_library_project(
        tmp_path, monkeypatch)
    node = _real_b1_asset_node("p1")
    assert node["status"] == "PRESENT"
    assert node["storage_scope"] == "asset_library"
    assert node["sha256"] == hashlib.sha256(library_data).hexdigest()
    assert node["size_bytes"] == len(library_data)

    store = history.ProjectVersionStore("p1")
    saved = store.save(label="real-b1-v1")

    assert saved["closure_status"] == "COMPLETE"
    entry = _asset_entry(saved)
    assert entry["asset_id"] == "lib-clip"
    assert entry["sha256"] == hashlib.sha256(library_data).hexdigest()
    assert entry["size_bytes"] == len(library_data)
    assert entry["storage_scope"] == "asset_library"
    assert entry["asset_type"] == "video"
    cas_path = history._object_path("p1", entry["kind"], entry["cas"])
    assert cas_path.read_bytes() == library_data
    assert store.verify()["problems"] == []

    # Replace the real current Library file and update the real catalog row.
    new_library = b"library-video-v2-replaced"
    payload.write_bytes(new_library)
    new_digest = hashlib.sha256(new_library).hexdigest()
    catalog_path = storage / "assets" / "catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog["lib-clip"]["content_hash"] = new_digest
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    before_library = {
        "payload": payload.read_bytes(),
        "catalog": catalog_path.read_bytes(),
    }

    assert store.read_asset_bytes(saved["version_id"], "lib-clip") == library_data
    loaded = store.load(saved["version_id"])
    assert _asset_entry(loaded)["sha256"] == entry["sha256"]
    assert store.verify()["problems"] == []
    before_project = _project_file_hashes(root)
    with pytest.raises(history.HistoryError, match="SHA 不一致"):
        store.restore(saved["version_id"])
    assert _project_file_hashes(root) == before_project
    assert payload.read_bytes() == before_library["payload"] == new_library
    assert catalog_path.read_bytes() == before_library["catalog"]

    # Deleting the current Library file cannot affect historical CAS bytes.
    payload.unlink()
    assert store.read_asset_bytes(saved["version_id"], "lib-clip") == library_data
    assert store.verify()["problems"] == []


def test_real_b1_missing_shared_catalog_degrades_without_asset_entry(
        tmp_path, monkeypatch):
    _storage_path, _root, _payload, _data = _real_b1_library_project(
        tmp_path, monkeypatch, catalog_mode="absent")
    node = _real_b1_asset_node("p1")
    assert node["status"] == "CATALOG_ENTRY_MISSING"
    assert node["storage_scope"] == "unknown"

    store = history.ProjectVersionStore("p1")
    saved = store.save()

    assert saved["closure_status"] == "MISSING_ASSETS"
    assert not any(entry.get("entry_type") == "asset_id"
                   for entry in saved["entries"])
    assert "asset:lib-clip" in saved["closure_summary"]["missing"]
    result = store.restore(saved["version_id"])
    assert result["restore_status"] == "PARTIAL_MISSING_ASSETS"
    assert result["complete"] is False
    assert result["asset_entries"] == 0


def test_real_b1_content_mismatch_degrades_invalid_without_asset_entry(
        tmp_path, monkeypatch):
    _storage_path, _root, _payload, _data = _real_b1_library_project(
        tmp_path, monkeypatch, catalog_mode="mismatch")
    node = _real_b1_asset_node("p1")
    assert node["status"] == "CONTENT_MISMATCH"
    assert node["storage_scope"] == "asset_library"

    store = history.ProjectVersionStore("p1")
    saved = store.save()

    assert saved["closure_status"] == "INVALID_ASSETS"
    assert not any(entry.get("entry_type") == "asset_id"
                   for entry in saved["entries"])
    assert any(item["ref"] == "asset:lib-clip"
               for item in saved["closure_summary"]["invalid"])
    result = store.restore(saved["version_id"])
    assert result["restore_status"] == "PARTIAL_INVALID_ASSETS"
    assert result["complete"] is False


# ------------------------- B1/B2 historical Asset reference integrity


def _saved_shared_asset(tmp_path, monkeypatch):
    storage, root, payload, library_data = _real_b1_library_project(
        tmp_path, monkeypatch)
    store = history.ProjectVersionStore("p1")
    saved = store.save(label="v1")
    return storage, root, payload, library_data, store, saved


def _catalog_file(storage: Path) -> Path:
    return storage / "assets" / "catalog.json"


def _child_process(script_text: str, tmp_path: Path, name: str, *args: str):
    repo_root = Path(__file__).resolve().parents[1]
    script_path = tmp_path / f"{name}.py"
    script_path.write_text(script_text, encoding="utf-8")
    environment = dict(os.environ)
    environment["PYTHONPATH"] = (
        str(repo_root) + os.pathsep + environment.get("PYTHONPATH", ""))
    return subprocess.Popen(
        [sys.executable, str(script_path), *args],
        cwd=str(repo_root),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
    )


def _finish_child(process, timeout: float = 30.0) -> tuple[int, str, str]:
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate()
        pytest.fail(f"concurrent history/delete operation deadlocked: {stdout} {stderr}")
    return process.returncode, stdout, stderr


def test_historical_asset_reference_blocks_delete_after_current_reference_removed(
        tmp_path, monkeypatch):
    storage, root, payload, library_data, store, v1 = _saved_shared_asset(
        tmp_path, monkeypatch)
    film_without = _REAL_B1_FILM.replace(' data-asset-id="lib-clip"', "")
    (root / "film.html").write_text(film_without, encoding="utf-8")
    v2 = store.save(label="v2")
    assert _asset_entry(v1)["asset_id"] == "lib-clip"
    assert not any(entry.get("entry_type") == "asset_id"
                   for entry in v2["entries"])
    before_library = _asset_library_state(storage)

    from video_director import asset_catalog as ac
    single = ac.delete_asset("lib-clip")
    assert single["ok"] is False
    assert single["code"] == "ASSET_IN_USE"
    assert single["used_in"] == ["p1"]
    assert single["used_in_versions"] == [{
        "project_id": "p1", "version_id": v1["version_id"]}]
    batch = ac.delete_assets(["lib-clip"])
    assert batch["ok"] is False
    assert batch["code"] == "ASSET_IN_USE"
    assert batch["used_in"]["lib-clip"] == ["p1"]
    assert batch["used_in_versions"] == [{
        "asset_id": "lib-clip",
        "project_id": "p1",
        "version_id": v1["version_id"],
    }]
    assert payload.read_bytes() == library_data
    assert _asset_library_state(storage) == before_library


@pytest.mark.parametrize("mode", ["asset_id", "lut"])
def test_current_film_document_asset_reference_without_manifest_blocks_delete(
        tmp_path, monkeypatch, mode):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    asset_id = "lib-direct" if mode == "asset_id" else "lut-direct"
    payload, _digest = _shared_library_asset(
        storage, asset_id, b"library-direct", asset_type="video")
    root = storage / "p1"
    (root / "media").mkdir(parents=True)
    (root / "media" / "clip.mp4").write_bytes(b"clip-bytes")
    if mode == "asset_id":
        film = _REAL_B1_FILM.replace("lib-clip", asset_id)
    else:
        grade = json.dumps({
            "version": 1,
            "basic": {"exposure_ev": 0.1},
            "lut": {"asset_id": asset_id},
        })
        film = _REAL_B1_FILM.replace(
            'data-asset-id="lib-clip"',
            f"data-film-grade='{grade}'",
        )
    (root / "film.html").write_text(film, encoding="utf-8")
    assert not (root / "assets" / "manifest.json").exists()

    from video_director import asset_catalog as ac
    details = ac.asset_usage_details(asset_id)
    assert details["used_in"] == ["p1"]
    result = ac.delete_asset(asset_id)
    assert result["ok"] is False
    assert result["code"] == "ASSET_IN_USE"
    assert result["used_in"] == ["p1"]
    assert result["used_in_versions"] == []
    assert payload.is_file()


def test_retained_version_branches_report_all_history_references(
        tmp_path, monkeypatch):
    _storage, root, payload, library_data, store, v1 = _saved_shared_asset(
        tmp_path, monkeypatch)
    film_without = _REAL_B1_FILM.replace(' data-asset-id="lib-clip"', "")
    (root / "film.html").write_text(film_without, encoding="utf-8")
    v2 = store.save(label="v2-no-asset")
    store.restore(v1["version_id"])
    (root / "film.html").write_text(
        _REAL_B1_FILM.replace('id="v1"', 'id="v1" data-label="branch"'),
        encoding="utf-8")
    v3 = store.save(label="v3-branch")

    from video_director import asset_catalog as ac
    details = ac.asset_usage_details("lib-clip")
    expected = {
        ("p1", v1["version_id"]),
        ("p1", v3["version_id"]),
    }
    found = {
        (item["project_id"], item["version_id"])
        for item in details["used_in_versions"]
    }
    assert found == expected
    assert ("p1", v2["version_id"]) not in found
    result = ac.delete_asset("lib-clip")
    assert result["code"] == "ASSET_IN_USE"
    assert result["ok"] is False
    assert {item["version_id"] for item in result["used_in_versions"]} == {
        v1["version_id"], v3["version_id"]}
    assert payload.read_bytes() == library_data


@pytest.mark.parametrize("mode", [
    "missing_cas", "corrupt_manifest", "partial_history", "malformed_version_ref",
])
def test_delete_fails_closed_for_corrupt_retained_history(
        tmp_path, monkeypatch, mode):
    storage, _root, payload, library_data, store, saved = _saved_shared_asset(
        tmp_path, monkeypatch)
    from video_director import history_git_store as git_store
    if mode == "missing_cas":
        entry = _asset_entry(saved)
        history._object_path("p1", entry["kind"], entry["cas"]).unlink()
    elif mode == "corrupt_manifest":
        git_dir = store.existing_git_dir()
        blob = git_store.write_blob(git_dir, store.work_tree, b"x")
        tree = git_store.build_tree(git_dir, store.work_tree, {"film.html": blob})
        bad = git_store.commit_tree(
            git_dir, store.work_tree, tree,
            message="VERSION not-json", parents=[])
        git_store.update_ref(
            git_dir, store.work_tree,
            f"{history.VERSION_REF_PREFIX}/{bad}", bad)
    elif mode == "partial_history":
        (_history_root("p1") / "format.json").unlink()
    else:
        git_store.update_ref(
            store.existing_git_dir(), store.work_tree,
            f"{history.VERSION_REF_PREFIX}/not-a-pin", saved["version_id"])
    catalog_before = _catalog_file(storage).read_bytes()
    payload_before = payload.read_bytes()

    from video_director import asset_catalog as ac
    single = ac.delete_asset("lib-clip")
    assert single["ok"] is False
    assert single["code"] == "ASSET_USAGE_UNKNOWN"
    batch = ac.delete_assets(["lib-clip"])
    assert batch["ok"] is False
    assert batch["code"] == "ASSET_USAGE_UNKNOWN"
    assert _catalog_file(storage).read_bytes() == catalog_before
    assert payload.read_bytes() == payload_before == library_data


def test_restore_recreates_missing_shared_library_asset_from_trusted_cas(
        tmp_path, monkeypatch):
    storage, root, payload, library_data, store, saved = _saved_shared_asset(
        tmp_path, monkeypatch)
    catalog_path = _catalog_file(storage)
    other_payload = storage / "assets" / "local" / "other-asset.mp4"
    other_payload.write_bytes(b"other-asset-bytes")
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    other_row = {
        "asset_id": "other-asset", "type": "video", "source": "user",
        "file": str(other_payload),
        "content_hash": hashlib.sha256(b"other-asset-bytes").hexdigest(),
    }
    catalog["other-asset"] = other_row
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")

    film_without = _REAL_B1_FILM.replace(' data-asset-id="lib-clip"', "")
    (root / "film.html").write_text(film_without, encoding="utf-8")
    payload.unlink()
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog.pop("lib-clip")
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    catalog_before = catalog_path.read_bytes()

    result = store.restore(saved["version_id"])

    assert result["asset_entries"] == 1
    assert result["restored_library_assets"] == ["lib-clip"]
    assert payload.read_bytes() == library_data
    assert 'data-asset-id="lib-clip"' in (root / "film.html").read_text(encoding="utf-8")
    restored_catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    row = restored_catalog["lib-clip"]
    assert row["asset_id"] == "lib-clip"
    assert row["type"] == "video"
    assert row["source"] == "user"
    assert os.path.normcase(row["file"]) == os.path.normcase(str(payload))
    assert row["content_hash"] in (
        hashlib.sha256(library_data).hexdigest(),
        hashlib.sha256(library_data).hexdigest()[:24],
    )
    assert restored_catalog["other-asset"] == other_row
    assert other_payload.read_bytes() == b"other-asset-bytes"
    assert catalog_path.read_bytes() != catalog_before
    assert store.pending_transactions() == []

    second = store.restore(saved["version_id"])
    assert second["restored_library_assets"] == []
    assert payload.read_bytes() == library_data
    assert store.verify()["problems"] == []


@pytest.mark.parametrize("failure", ["catalog_write", "payload_write"])
def test_restore_library_failure_leaves_no_dangling_catalog_or_removed_asset(
        tmp_path, monkeypatch, failure):
    storage, root, payload, _library_data, store, saved = _saved_shared_asset(
        tmp_path, monkeypatch)
    catalog_path = _catalog_file(storage)
    keep_payload = storage / "assets" / "local" / "keep-asset.mp4"
    keep_payload.write_bytes(b"keep-existing-bytes")
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    keep_row = {
        "asset_id": "keep-asset", "type": "video", "source": "user",
        "file": str(keep_payload),
        "content_hash": hashlib.sha256(b"keep-existing-bytes").hexdigest(),
    }
    catalog["keep-asset"] = keep_row
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    payload.unlink()
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog.pop("lib-clip")
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")

    film_without = _REAL_B1_FILM.replace(' data-asset-id="lib-clip"', "")
    (root / "film.html").write_text(film_without, encoding="utf-8")
    film_before = (root / "film.html").read_bytes()
    clip_before = (root / "media" / "clip.mp4").read_bytes()
    catalog_before = catalog_path.read_bytes()
    head_before = store.head()

    from video_director import asset_catalog as ac
    if failure == "catalog_write":
        def fail_catalog(_catalog):
            raise OSError("simulated catalog write failure")
        monkeypatch.setattr(ac, "_save_catalog", fail_catalog)
    else:
        def fail_replace(*_args, **_kwargs):
            raise OSError("simulated payload write failure")
        monkeypatch.setattr(store_module, "atomic_replace", fail_replace)

    with pytest.raises(history.HistoryError):
        store.restore(saved["version_id"])

    assert not payload.exists()
    assert catalog_path.read_bytes() == catalog_before
    assert keep_payload.read_bytes() == b"keep-existing-bytes"
    assert json.loads(catalog_path.read_text(encoding="utf-8"))["keep-asset"] == keep_row
    assert (root / "film.html").read_bytes() == film_before
    assert (root / "media" / "clip.mp4").read_bytes() == clip_before
    assert store.head() == head_before
    assert store.pending_transactions() == []
    assert list(payload.parent.glob(".*.tmp")) == []


def test_asset_usage_scan_is_read_only_without_history_or_lock_side_effects(
        tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    payload, digest = _shared_library_asset(
        storage, "lib-read", b"library-readonly", asset_type="video")
    root = storage / "p1"
    (root / "media").mkdir(parents=True)
    (root / "media" / "clip.mp4").write_bytes(b"clip-bytes")
    film = _REAL_B1_FILM.replace("lib-clip", "lib-read")
    (root / "film.html").write_text(film, encoding="utf-8")
    (root / "assets").mkdir()
    (root / "assets" / "manifest.json").write_text(json.dumps([{
        "id": "lib-read", "type": "video", "file": str(payload),
        "content_hash": digest,
    }]), encoding="utf-8")
    before = _project_file_hashes(root)

    from video_director import asset_catalog as ac
    details = ac.asset_usage_details("lib-read")
    assert details == {"used_in": ["p1"], "used_in_versions": []}
    assert _project_file_hashes(root) == before
    assert not (root / ".video-director").exists()
    assert not (root / "plans").exists()

    result = ac.delete_asset("lib-read")
    assert result["ok"] is False
    assert result["code"] == "ASSET_IN_USE"
    assert _project_file_hashes(root) == before
    assert not (root / ".video-director").exists()
    assert not (root / "plans").exists()
    assert payload.read_bytes() == b"library-readonly"


def test_asset_usage_scan_with_existing_history_is_read_only(
        tmp_path, monkeypatch):
    _storage, root, payload, library_data, _store, saved = _saved_shared_asset(
        tmp_path, monkeypatch)
    before = _project_file_hashes(root)

    from video_director import asset_catalog as ac
    details = ac.asset_usage_details("lib-clip")
    assert details["used_in"] == ["p1"]
    assert details["used_in_versions"] == [{
        "project_id": "p1", "version_id": saved["version_id"]}]
    assert _project_file_hashes(root) == before
    assert payload.read_bytes() == library_data


def test_concurrent_restore_and_delete_finish_without_deadlock_or_dangling(
        tmp_path, monkeypatch):
    storage, root, payload, library_data, store, saved = _saved_shared_asset(
        tmp_path, monkeypatch)
    payload.unlink()
    catalog_path = _catalog_file(storage)
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog.pop("lib-clip")
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")

    restore_process = _child_process(
        "import sys\n"
        "from video_director import project_history as history\n"
        "result = history.restore_project_version('p1', sys.argv[1])\n"
        "print(result['restored_library_assets'])\n",
        tmp_path, "child_restore", saved["version_id"])
    delete_process = _child_process(
        "import json\n"
        "from video_director import asset_catalog as ac\n"
        "print(json.dumps(ac.delete_asset('lib-clip'), ensure_ascii=False))\n",
        tmp_path, "child_delete")
    restore_code, restore_out, restore_err = _finish_child(restore_process)
    delete_code, delete_out, delete_err = _finish_child(delete_process)
    assert restore_code == 0, (restore_out, restore_err)
    assert delete_code == 0, (delete_out, delete_err)
    delete_result = json.loads(delete_out.strip().splitlines()[-1])
    assert delete_result["code"] in {"ASSET_IN_USE", "NOT_FOUND"}

    assert payload.read_bytes() == library_data
    restored_catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    assert restored_catalog["lib-clip"]["asset_id"] == "lib-clip"
    assert (root / "film.html").read_text(encoding="utf-8") == _REAL_B1_FILM
    assert store.pending_transactions() == []
    for row in restored_catalog.values():
        assert Path(row["file"]).is_file()


def test_concurrent_save_and_delete_finish_without_deadlock_or_dangling(
        tmp_path, monkeypatch):
    storage, root, _payload, _library_data, store, _saved = _saved_shared_asset(
        tmp_path, monkeypatch)
    catalog_path = _catalog_file(storage)
    unused_payload = storage / "assets" / "local" / "unused-asset.mp4"
    unused_payload.write_bytes(b"unused-asset-bytes")
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog["unused-asset"] = {
        "asset_id": "unused-asset", "type": "video", "source": "user",
        "file": str(unused_payload),
        "content_hash": hashlib.sha256(b"unused-asset-bytes").hexdigest(),
    }
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")

    save_process = _child_process(
        "from video_director import project_history as history\n"
        "saved = history.save_project_version('p1', label='concurrent-save')\n"
        "print(saved['version_id'])\n",
        tmp_path, "child_save")
    delete_process = _child_process(
        "import json\n"
        "from video_director import asset_catalog as ac\n"
        "print(json.dumps(ac.delete_asset('unused-asset'), ensure_ascii=False))\n",
        tmp_path, "child_delete_unused")
    save_code, save_out, save_err = _finish_child(save_process)
    delete_code, delete_out, delete_err = _finish_child(delete_process)
    assert save_code == 0, (save_out, save_err)
    assert delete_code == 0, (delete_out, delete_err)
    saved_result = json.loads(delete_out.strip().splitlines()[-1])
    assert saved_result["ok"] is True
    assert saved_result["asset_id"] == "unused-asset"

    final_catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    assert "unused-asset" not in final_catalog
    assert "lib-clip" in final_catalog
    assert not unused_payload.exists()
    for row in final_catalog.values():
        assert Path(row["file"]).is_file()
    version_id = save_out.strip().splitlines()[-1]
    assert len(version_id) == 40
    assert store.load(version_id)["film_revision"]
    assert (root / "film.html").read_text(encoding="utf-8") == _REAL_B1_FILM


def test_interrupted_restore_recovers_shared_library_asset_before_head(
        tmp_path, monkeypatch):
    storage, root, payload, library_data, store, saved = _saved_shared_asset(
        tmp_path, monkeypatch)
    payload.unlink()
    catalog_path = _catalog_file(storage)
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog.pop("lib-clip")
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    film_without = _REAL_B1_FILM.replace(' data-asset-id="lib-clip"', "")
    (root / "film.html").write_text(film_without, encoding="utf-8")

    process = _child_process(
        "import sys, time\n"
        "from video_director import project_version_store as sm\n"
        "from video_director import project_history as ph\n"
        "def blocked(self, *args, **kwargs):\n"
        "    time.sleep(60)\n"
        "    return original(self, *args, **kwargs)\n"
        "original = sm.ProjectVersionStore._apply_shared_asset_restores\n"
        "sm.ProjectVersionStore._apply_shared_asset_restores = blocked\n"
        "ph.restore_project_version('p1', sys.argv[1])\n",
        tmp_path, "child_interrupted_restore", saved["version_id"])
    deadline = time.time() + 30
    ready = False
    while time.time() < deadline:
        film_now = (root / "film.html").read_text(encoding="utf-8")
        if ('data-asset-id="lib-clip"' in film_now
                and journal.list_pending("p1")):
            ready = True
            break
        if process.poll() is not None:
            break
        time.sleep(0.05)
    process.kill()
    process.wait()
    assert ready, "restore did not reach the pre-library-apply journal state"
    assert not payload.exists()
    assert _asset_entry(saved)["asset_id"] == "lib-clip"

    recovered = history.recover_interrupted_restore("p1")
    assert recovered["recovered"]
    assert payload.read_bytes() == library_data
    restored_catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    assert restored_catalog["lib-clip"]["asset_id"] == "lib-clip"
    assert (root / "film.html").read_text(encoding="utf-8") == _REAL_B1_FILM
    assert store.head() == saved["version_id"]
    assert journal.list_pending("p1") == []


# ------------------------------------------------- plugin state in history

_PLUGIN_STATE_REL = ".video-director/plugin-state/state.json"


def _plugin_state_bytes(disabled: list[str]) -> bytes:
    return json.dumps({
        "schema": "video-director-plugin-state/1",
        "disabled": disabled,
    }, ensure_ascii=False).encode("utf-8")


def test_save_and_restore_preserve_plugin_state_bytes(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-v1")
    state_path = root / _PLUGIN_STATE_REL
    state_path.parent.mkdir(parents=True)
    state_v1 = _plugin_state_bytes(["video-director.screening"])
    state_path.write_bytes(state_v1)
    film_before = (root / "film.html").read_bytes()
    revision_before = fd.read_project_film("p1")["rev"]

    store = history.ProjectVersionStore("p1")
    saved = store.save(label="with-plugin-state")
    entry = _object_by_ref(saved, _PLUGIN_STATE_REL)
    assert entry["sha256"] == hashlib.sha256(state_v1).hexdigest()
    assert saved["closure_status"] == "COMPLETE"
    assert store.load(saved["version_id"])["closure_status"] == "COMPLETE"

    state_v2 = _plugin_state_bytes(
        ["video-director.color", "video-director.screening"])
    state_path.write_bytes(state_v2)
    newer = store.save(label="with-plugin-state-v2")
    assert _object_by_ref(newer, _PLUGIN_STATE_REL)["sha256"] == (
        hashlib.sha256(state_v2).hexdigest())

    result = history.restore_project_version("p1", saved["version_id"])
    assert result["restore_status"] == "COMPLETE"
    assert result["complete"] is True
    assert state_path.read_bytes() == state_v1
    assert (root / "film.html").read_bytes() == film_before
    assert fd.read_project_film("p1")["rev"] == revision_before


def test_save_without_plugin_state_does_not_create_plugin_state_directory(
    tmp_path, monkeypatch,
):
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-v1")
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    assert not (root / ".video-director" / "plugin-state").exists()
    refs = {entry["ref"] for entry in saved["entries"]}
    assert _PLUGIN_STATE_REL not in refs
    assert saved["closure_status"] == "COMPLETE"


def test_invalid_plugin_state_bytes_are_preserved_as_opaque_content(
    tmp_path, monkeypatch,
):
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-v1")
    state_path = root / _PLUGIN_STATE_REL
    state_path.parent.mkdir(parents=True)
    raw = b"{not valid plugin state json"
    state_path.write_bytes(raw)
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    entry = _object_by_ref(saved, _PLUGIN_STATE_REL)
    assert entry["sha256"] == hashlib.sha256(raw).hexdigest()
    assert entry["size_bytes"] == len(raw)

    state_path.write_bytes(_plugin_state_bytes(["video-director.history"]))
    history.restore_project_version("p1", saved["version_id"])
    assert state_path.read_bytes() == raw


def test_unsafe_plugin_state_path_fails_closed_before_creating_a_version(
    tmp_path, monkeypatch,
):
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-v1")
    blocker = root / ".video-director" / "plugin-state"
    blocker.parent.mkdir(parents=True)
    blocker.write_bytes(b"not a directory")
    store = history.ProjectVersionStore("p1")
    with pytest.raises(history.HistoryError) as excinfo:
        store.save()
    assert "插件状态" in str(excinfo.value)
    assert blocker.is_file() and blocker.read_bytes() == b"not a directory"
    assert store.versions() == []


@pytest.mark.skipif(sys.platform != "win32",
                    reason="requires a real Windows NTFS junction")
def test_storage_root_ancestor_junction_before_dotdot_is_rejected(
        tmp_path, monkeypatch):
    """A raw ancestor junction is rejected even when a later '..' leaves it."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sentinel.bin").write_bytes(b"must-remain-unchanged")
    safe_storage = tmp_path / "safe-storage"
    _make_project("p1", safe_storage, b"clip-v1",
                  b"<html><head></head><body>scene</body></html>")
    junction = tmp_path / "storage-ancestor-junction"
    _link_directory(junction, outside)

    # The normalized destination is the safe sibling, but the raw path first
    # traverses the junction. Validation must reject before resolving '..'.
    raw_storage = junction / ".." / "safe-storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(raw_storage))
    outside_before = _files_state(outside)
    safe_before = _project_content(safe_storage / "p1")
    try:
        _assert_reparse_point(junction)
        with pytest.raises(history.HistoryError):
            history._project_root("p1")
        with pytest.raises(history.HistoryError):
            history._project_root("p1", create=False)
        with pytest.raises(history.HistoryError):
            history.project_versions("p1")
        assert _files_state(outside) == outside_before
        assert _project_content(safe_storage / "p1") == safe_before
        assert not (outside / "p1" / ".video-director").exists()
    finally:
        _unlink_directory_link(junction)


def _spy_history_side_effects(monkeypatch, root: Path) -> list[tuple[str, str]]:
    """Record resolve/mkdir calls under ``root`` so rejection timing is asserted.

    Events outside ``root`` (for example background watcher threads started by
    earlier browser tests) are ignored: this spy observes only the storage and
    project trees used by the current test.
    """
    events: list[tuple[str, str]] = []
    root_text = os.path.normcase(os.path.abspath(str(root)))

    def _record(kind: str, path) -> None:
        text = os.path.normcase(os.path.abspath(str(path)))
        if text == root_text or text.startswith(root_text + os.sep):
            events.append((kind, str(path)))

    real_resolve = Path.resolve
    real_mkdir = Path.mkdir
    real_os_mkdir = os.mkdir
    real_os_makedirs = os.makedirs

    def resolve(self, *args, **kwargs):
        _record("resolve", self)
        return real_resolve(self, *args, **kwargs)

    def mkdir(self, *args, **kwargs):
        _record("mkdir", self)
        return real_mkdir(self, *args, **kwargs)

    def os_mkdir(path, *args, **kwargs):
        _record("os.mkdir", path)
        return real_os_mkdir(path, *args, **kwargs)

    def os_makedirs(name, *args, **kwargs):
        _record("os.makedirs", name)
        return real_os_makedirs(name, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    monkeypatch.setattr(Path, "mkdir", mkdir)
    monkeypatch.setattr(os, "mkdir", os_mkdir)
    monkeypatch.setattr(os, "makedirs", os_makedirs)

    from video_director import history_git_store as git_store

    for name in ("run_git", "init_repository", "list_refs"):
        def _git_spy(*args, _name=name, **kwargs):
            events.append(("git." + _name, ""))
            raise AssertionError(
                f"history git operation must not run after rejection: {_name}")
        monkeypatch.setattr(git_store, name, _git_spy)
    return events


@pytest.mark.skipif(sys.platform != "win32",
                    reason="requires a real Windows NTFS junction")
def test_storage_root_itself_junction_is_rejected_before_side_effects(
        tmp_path, monkeypatch):
    """A junction at the storage root is rejected before resolve/mkdir/history."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sentinel.bin").write_bytes(b"must-remain-unchanged")
    _make_project("p1", outside, b"outside-clip",
                  b"<html><head></head><body>outside</body></html>")
    storage_link = tmp_path / "storage-root-junction"
    _link_directory(storage_link, outside)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage_link))
    outside_before = _files_state(outside)
    events = _spy_history_side_effects(monkeypatch, tmp_path)
    try:
        _assert_reparse_point(storage_link)
        for create in (False, True):
            with pytest.raises(history.HistoryError):
                history._project_root("p1", create=create)
        with pytest.raises(history.HistoryError):
            history.project_versions("p1")
        assert events == []
        assert _files_state(outside) == outside_before
        assert not (outside / "p1" / ".video-director").exists()
    finally:
        _unlink_directory_link(storage_link)


@pytest.mark.skipif(sys.platform != "win32",
                    reason="requires a real Windows NTFS junction")
def test_storage_root_ancestor_junction_is_rejected_before_side_effects(
        tmp_path, monkeypatch):
    """A junction above the storage root is rejected before resolve/mkdir/history."""
    outside = tmp_path / "outside"
    _make_project("p1", outside / "storage", b"outside-clip",
                  b"<html><head></head><body>outside</body></html>")
    (outside / "sentinel.bin").write_bytes(b"must-remain-unchanged")
    linked_parent = tmp_path / "linked-parent"
    _link_directory(linked_parent, outside)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(linked_parent / "storage"))
    outside_before = _files_state(outside)
    events = _spy_history_side_effects(monkeypatch, tmp_path)
    try:
        _assert_reparse_point(linked_parent)
        for create in (False, True):
            with pytest.raises(history.HistoryError):
                history._project_root("p1", create=create)
        with pytest.raises(history.HistoryError):
            history.project_versions("p1")
        assert events == []
        assert _files_state(outside) == outside_before
        assert not (outside / "storage" / "p1" / ".video-director").exists()
    finally:
        _unlink_directory_link(linked_parent)


@pytest.mark.skipif(sys.platform != "win32",
                    reason="requires a real Windows NTFS junction")
def test_storage_root_junction_before_dotdot_rejected_before_side_effects(
        tmp_path, monkeypatch):
    """`junction/../safe-storage` is rejected before resolve/mkdir/history."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sentinel.bin").write_bytes(b"must-remain-unchanged")
    safe_storage = tmp_path / "safe-storage"
    _make_project("p1", safe_storage, b"clip-v1",
                  b"<html><head></head><body>scene</body></html>")
    junction = tmp_path / "storage-ancestor-junction"
    _link_directory(junction, outside)
    monkeypatch.setenv(
        "VIDEO_DIRECTOR_STORAGE_ROOT", str(junction / ".." / "safe-storage"))
    outside_before = _files_state(outside)
    safe_before = _files_state(safe_storage / "p1")
    events = _spy_history_side_effects(monkeypatch, tmp_path)
    try:
        _assert_reparse_point(junction)
        for create in (False, True):
            with pytest.raises(history.HistoryError):
                history._project_root("p1", create=create)
        with pytest.raises(history.HistoryError):
            history.project_versions("p1")
        assert events == []
        assert _files_state(outside) == outside_before
        assert _files_state(safe_storage / "p1") == safe_before
    finally:
        _unlink_directory_link(junction)


def test_storage_root_creation_semantics_preserved_without_junction(
        tmp_path, monkeypatch):
    """create=False never makes the storage root; create=True still makes it."""
    storage = tmp_path / "fresh-storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))

    with pytest.raises(history.HistoryError):
        history._project_root("p1", create=False)
    assert not storage.exists()

    with pytest.raises(history.HistoryError):
        history._project_root("p1", create=True)
    assert storage.is_dir()
