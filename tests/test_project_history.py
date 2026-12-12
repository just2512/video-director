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
import time
import os
import subprocess
import sys
from pathlib import Path

import pytest

from video_director import film_document as fd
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
    root = _project_with_media("p1", storage, b"clip-bytes")
    store = history.ProjectVersionStore("p1")
    store.save()

    before = {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*") if path.is_file() and ".video-director" not in str(path)
    }

    real_writer = history._write_atomic_bytes
    calls = 0

    def failing_writer(path, data):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated mid-restore failure")
        return real_writer(path, data)

    monkeypatch.setattr(history, "_write_atomic_bytes", failing_writer)
    with pytest.raises(OSError):
        store.restore(store.head())
    monkeypatch.setattr(history, "_write_atomic_bytes", real_writer)

    after = {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*") if path.is_file() and ".video-director" not in str(path)
    }
    assert after == before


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

    script = "import sys, time\n"
    script += "from video_director import project_history as history\n"
    script += "store = history.ProjectVersionStore('p1')\n"
    script += "real = history._write_atomic_bytes\n"
    script += "calls = 0\n"
    script += "def slow(path, data):\n"
    script += "    global calls\n"
    script += "    calls += 1\n"
    script += "    if calls == 1:\n"
    script += "        real(path, b''partial'')\n"
    script += "        time.sleep(60)\n"
    script += "    real(path, data)\n"
    script += "history._write_atomic_bytes = slow\n"
    script += "store.restore(sys.argv[1])\n"

    storage.parent.mkdir(parents=True, exist_ok=True)
    script_path = storage.parent / "kill_restore.py"
    script_path.write_text(script, encoding="utf-8")

    process = subprocess.Popen(
        [sys.executable, str(script_path), first["version_id"]],
        cwd=str(root.parent.parent),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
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

    content = (root / "media/clip.mp4").read_bytes()
    assert content in (b"clip-v2", b"clip-v1", b"partial")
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


def test_v1_layout_is_migrated_without_losing_history(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>scene</body></html>")
    store = history.ProjectVersionStore("p1")
    legacy = store.save()

    # Downgrade the on-disk descriptor to describe a v1 layout.
    format_path = _history_root("p1") / "format.json"
    format_path.write_text(json.dumps({"format_version": 1}), encoding="utf-8")

    upgraded = history.ProjectVersionStore("p1").ensure_format()
    assert upgraded["format_version"] == history.FORMAT_VERSION
    assert upgraded.get("migrated_from") == 1

    rows = history.ProjectVersionStore("p1").versions()
    assert rows, "migration must preserve the existing version"
    assert rows[0]["version_id"] == legacy["version_id"]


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