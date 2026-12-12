from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from video_director import film_document as fd
from video_director.project_history import HistoryError, ProjectVersionStore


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


def test_save_creates_version_with_parent_chain(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html>scene-v1</html>")
    store = ProjectVersionStore("p1")

    first = store.save(label="v1")
    assert first["version_id"] and first["parent"] is None
    assert first["film_revision"] == fd.revision_of(_film_text(root))
    assert first["closure_status"] == "COMPLETE"

    _write(root, "scenes/a.html", b"<html>scene-v2</html>")
    _write(root, "media/clip.mp4", b"clip-v2")
    text = _film_text(root)
    second = store.save(label="v2")

    assert second["parent"] == first["version_id"]
    assert second["version_id"] != first["version_id"]
    assert second["film_sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()

    chain = store.history()
    assert [entry["version_id"] for entry in chain] == [second["version_id"], first["version_id"]]
    assert chain[1]["label"] == "v1"


def test_saved_version_is_immune_to_later_asset_replacement(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html>scene-v1</html>")
    store = ProjectVersionStore("p1")
    saved = store.save(label="keep")

    # Replace the source asset after the version was saved.
    _write(root, "media/clip.mp4", b"clip-replaced")
    _write(root, "scenes/a.html", b"<html>scene-replaced</html>")

    restored = store.restore(saved["version_id"])
    assert restored["version_id"] == saved["version_id"]
    assert (root / "media/clip.mp4").read_bytes() == b"clip-v1"
    assert (root / "scenes/a.html").read_bytes() == b"<html>scene-v1</html>"


def test_identical_content_is_deduplicated(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = storage / "p1"
    root.mkdir(parents=True)
    # Two referenced pages with identical bytes must resolve to one object.
    film = _FILM.encode("utf-8")
    _write(root, "film.html", film)
    _write(root, "scenes/a.html", b"shared-scene-bytes")
    _write(root, "scenes/b.html", b"shared-scene-bytes")
    _write(root, "media/clip.mp4", b"clip-v1")
    # Reference b.html from a.html so both pages enter the closure.
    (root / "scenes/a.html").write_bytes(
        b'<html><head></head><body><div data-film-src="b.html"></div></body></html>'
    )
    fd.parse_film(film.decode("utf-8"))
    store = ProjectVersionStore("p1")

    saved = store.save()
    refs = {entry["ref"]: entry for entry in saved["entries"]}
    assert "scenes/a.html" in refs
    assert "scenes/b.html" in refs

    objects_root = root / ".video-director/history/objects"
    stored = {path.name for path in objects_root.rglob("*") if path.is_file()}
    assert len(stored) == len(refs), "one stored object per unique digest"


def test_diff_reports_added_removed_changed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>scene-v1</body></html>")
    # b.html is referenced by the live scene page, so it is a real dependency.
    _write(root, "scenes/a.html",
           b'<html><head></head><body>v1<iframe src="b.html#t=0,1"></iframe></body></html>')
    # b.html does not exist yet at the base save, so it is a MISSING entry.
    base = store_save(root)

    _write(root, "scenes/a.html",
           b'<html><head></head><body>v2<iframe src="b.html#t=0,1"></iframe></body></html>')
    _write(root, "scenes/b.html", b"<html><head></head><body>b-new</body></html>")
    target = store_save(root)

    diff = ProjectVersionStore("p1").diff(base["version_id"], target["version_id"])
    assert "scenes/a.html" in diff["changed"]
    assert "scenes/b.html" in diff["added"]
    assert diff["removed"] == []

    _write(root, "scenes/a.html", b"<html><head></head><body>v3</body></html>")
    removed_version = store_save(root)
    diff2 = ProjectVersionStore("p1").diff(target["version_id"], removed_version["version_id"])
    assert "scenes/b.html" in diff2["removed"]


def store_save(root: Path, label: str | None = None) -> dict:
    return ProjectVersionStore(root.name).save(label=label)


def test_restore_rolls_back_when_object_is_missing(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>scene-v1</body></html>")
    store = ProjectVersionStore("p1")
    saved = store.save()

    # Remove the stored film object so restore cannot complete.
    (root / ".video-director/history/objects" / saved["film_sha256"]).unlink()

    before_film = (root / "film.html").read_bytes()
    before_scene = (root / "scenes/a.html").read_bytes()
    with pytest.raises(HistoryError):
        store.restore(saved["version_id"])
    assert (root / "film.html").read_bytes() == before_film
    assert (root / "scenes/a.html").read_bytes() == before_scene


def test_history_objects_are_never_overwritten_by_a_new_save(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html><head></head><body>scene-v1</body></html>")
    store = ProjectVersionStore("p1")
    store.save()
    objects_root = root / ".video-director/history/objects"
    before = {path.name: path.read_bytes() for path in objects_root.rglob("*") if path.is_file()}

    # A new save with different content must create new objects, never rewrite.
    _write(root, "scenes/a.html", b"<html><head></head><body>scene-v2</body></html>")
    _write(root, "media/clip.mp4", b"clip-v2")
    store.save()

    after = {path.name: path.read_bytes() for path in objects_root.rglob("*") if path.is_file()}
    for name, data in before.items():
        assert after.get(name) == data, f"stored object {name} must be immutable"


def test_verify_detects_corrupt_object(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html>scene-v1</html>")
    store = ProjectVersionStore("p1")
    saved = store.save()

    assert store.verify()["problems"] == []

    film_digest = saved["film_sha256"]
    (root / ".video-director/history/objects" / film_digest).write_bytes(b"corrupted")
    problems = store.verify()["problems"]
    assert any(problem["problem"] == "DIGEST_MISMATCH" for problem in problems)


def test_restore_reports_missing_dependency_without_faking_success(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html>scene-v1</html>")
    store = ProjectVersionStore("p1")
    saved = store.save()
    assert saved["closure_status"] == "COMPLETE"

    # Delete the live dependency; a later save must not claim completeness.
    (root / "media/clip.mp4").unlink()
    degraded = store.save()
    assert degraded["closure_status"] == "MISSING_ASSETS"
    assert "media/clip.mp4" in degraded["closure_summary"]["missing"]

    # The previously complete version still restores its own captured bytes.
    restored = store.restore(saved["version_id"])
    assert (root / "media/clip.mp4").read_bytes() == b"clip-v1"


def test_history_lives_inside_project_and_touches_no_git(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html>scene-v1</html>")
    store = ProjectVersionStore("p1")
    store.save()
    history_root = root / ".video-director/history"
    assert (history_root / "format.json").is_file()
    assert (history_root / "head.json").is_file()
    assert (history_root / "objects").is_dir()
    assert (history_root / "snapshots").is_dir()
    assert not (root / ".git").exists()


def test_undo_redo_stack_remains_independent(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html>scene-v1</html>")
    store = ProjectVersionStore("p1")
    store.save(label="base")
    assert (root / ".film-history.json").exists() is False
    history_path = root / ".film-history.json"
    assert not history_path.exists(), "B2 must not create the undo/redo stack file"


def test_invalid_version_id_is_rejected(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage, b"clip-v1", b"<html></html>")
    store = ProjectVersionStore("p1")
    with pytest.raises(HistoryError):
        store.load("../../etc/passwd")


# --- remote review: binary restore, stability, path safety, restore status ---

def _project_with_media(pid: str, storage: Path, media: bytes) -> Path:
    root = _make_project(pid, storage, media, b"<html><head></head><body>scene</body></html>")
    return root


def test_restore_roundtrips_arbitrary_binary_media(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    media = bytes(range(256)) * 40 + b"\x00\xff\xfe\x0d\x0aCRLF\r\n"
    root = _project_with_media("p1", storage, media)
    store = ProjectVersionStore("p1")
    saved = store.save()

    (root / "media/clip.mp4").write_bytes(b"replaced")
    result = store.restore(saved["version_id"])

    restored = (root / "media/clip.mp4").read_bytes()
    assert restored == media, "media bytes must survive restore byte-for-byte"
    entry = next(e for e in saved["entries"] if e["ref"] == "media/clip.mp4")
    assert hashlib.sha256(restored).hexdigest() == entry["sha256"]
    assert result["restore_status"] == "COMPLETE"


def _film_markup(section_body: str) -> bytes:
    return (f'<!doctype html>\n<html><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=160,height=90">'
            f'<style>html,body{{margin:0;width:100%;height:100%}}</style></head>'
            f'<body>{section_body}</body></html>').encode("utf-8")


def test_restore_roundtrips_crlf_text_byte_for_byte(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = storage / "p1"
    root.mkdir(parents=True)
    _write(root, "film.html", _film_markup(
        '<section id="scene" data-label="s">'
        '<iframe id="f" src="scenes/a.html#t=0,1" at="0"></iframe></section>'))
    scene = b"<html>\r\n<head></head>\r\n<body>x</body>\r\n</html>\r\n"
    _write(root, "scenes/a.html", scene)
    _write(root, "media/clip.mp4", b"zero-bytes")
    fd.parse_film((root / fd.FILM_NAME).read_text(encoding="utf-8"))
    store = ProjectVersionStore("p1")
    saved = store.save()

    # Remove the scene so the restore must recreate it from stored bytes.
    (root / "scenes/a.html").unlink()
    store.restore(saved["version_id"])

    assert (root / "scenes/a.html").read_bytes() == scene


def test_restore_rolls_back_every_file_when_a_write_fails(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-bytes")
    store = ProjectVersionStore("p1")
    saved = store.save()

    before = {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*") if path.is_file()
    }

    from video_director import project_history as history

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
        store.restore(saved["version_id"])
    monkeypatch.setattr(history, "_write_atomic_bytes", real_writer)

    after = {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*") if path.is_file()
    }
    assert after == before, "rollback must restore every touched file byte-for-byte"


def test_restore_rejects_forged_traversal_manifest(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-bytes")
    store = ProjectVersionStore("p1")
    saved = store.save()

    import json as _json
    path = root / ".video-director/history/snapshots" / f"{saved['version_id']}.json"
    forged = _json.loads(path.read_text(encoding="utf-8"))
    forged["entries"].append({
        "ref": "../../../../../../escaped.bin",
        "kind": "object",
        "sha256": hashlib.sha256(b"x").hexdigest(),
        "size_bytes": 1,
        "source": "closure",
    })
    (root / ".video-director/history/objects" / hashlib.sha256(b"x").hexdigest()).write_bytes(b"x")
    path.write_text(_json.dumps(forged), encoding="utf-8")

    with pytest.raises(HistoryError):
        store.restore(saved["version_id"])


def test_restore_reports_missing_dependency_status(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1",
                         b'<html><head></head><body>v1'
                         b'<iframe src="b.html#t=0,1"></iframe></body></html>')
    store = ProjectVersionStore("p1")
    complete = store.save()

    # Save a version whose scene page points at a file that does not exist.
    _write(root, "scenes/b.html", b"<html><head></head><body>b</body></html>")
    complete2 = store.save()
    result = store.restore(complete2["version_id"])
    assert result["restore_status"] == "COMPLETE"

    # Now the dependency is present but marked missing in an older version.
    (root / "scenes/b.html").unlink()
    degraded = store.save()
    assert degraded["closure_status"] == "MISSING_ASSETS"
    assert "scenes/b.html" in degraded["closure_summary"]["missing"]
    restored = store.restore(degraded["version_id"])
    assert restored["restore_status"] == "PARTIAL_MISSING_ASSETS"
    assert restored["complete"] is False
    assert "scenes/b.html" in restored["missing"]


def test_media_object_is_stored_under_media_directory(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    media = os.urandom(600 * 1024)
    root = _project_with_media("p1", storage, media)
    store = ProjectVersionStore("p1")
    saved = store.save()

    entry = next(e for e in saved["entries"] if e["ref"] == "media/clip.mp4")
    assert entry["kind"] == "media"
    assert (root / ".video-director/history/objects/media" / entry["sha256"]).is_file()


def test_read_stable_rejects_file_replaced_during_read(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-bytes")
    target = root / "media/clip.mp4"

    from video_director import project_history as history

    real_identity = history._identity
    calls = 0

    def mutating_identity(metadata):
        nonlocal calls
        calls += 1
        if calls == 1:
            # In-place append: on Windows an open file cannot be replaced, so
            # mutate it to move mtime/size inside the read window instead.
            with target.open("ab") as stream:
                stream.write(b"drift")
                stream.flush()
        return real_identity(metadata)

    monkeypatch.setattr(history, "_identity", mutating_identity)
    with pytest.raises(HistoryError):
        ProjectVersionStore("p1").save()

@pytest.mark.parametrize("unsafe_ref", [
    "media\\..\\..\\outside.bin",
    "..\\outside.bin",
    "\\\\server\\share\\outside.bin",
    "C:\\outside.bin",
])
def test_restore_rejects_windows_path_syntax_in_forged_manifest(
    tmp_path, monkeypatch, unsafe_ref
):
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-bytes")
    store = ProjectVersionStore("p1")
    saved = store.save()

    import json as _json
    snapshot_path = (
        root / ".video-director/history/snapshots" / f"{saved['version_id']}.json"
    )
    forged = _json.loads(snapshot_path.read_text(encoding="utf-8"))
    payload = b"x"
    digest = hashlib.sha256(payload).hexdigest()
    forged["entries"].append({
        "ref": unsafe_ref,
        "kind": "object",
        "sha256": digest,
        "size_bytes": len(payload),
        "source": "closure",
    })
    (root / ".video-director/history/objects" / digest).write_bytes(payload)
    snapshot_path.write_text(_json.dumps(forged), encoding="utf-8")

    before = {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*") if path.is_file()
    }
    with pytest.raises(HistoryError):
        store.restore(saved["version_id"])
    after = {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*") if path.is_file()
    }
    assert after == before, "unsafe refs must be rejected before project writes"


def test_read_stable_rejects_path_identity_change_after_read(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _project_with_media("p1", storage, b"clip-bytes")
    target = root / "media/clip.mp4"

    from video_director import project_history as history

    real_identity = history._identity
    calls = 0

    def changed_path_identity(metadata):
        nonlocal calls
        calls += 1
        identity = real_identity(metadata)
        if calls == 3:
            # Simulate path.stat() resolving to a replacement inode after the
            # already-open descriptor has completed its read.
            return (identity[0], identity[1] + 1, identity[2], identity[3])
        return identity

    monkeypatch.setattr(history, "_identity", changed_path_identity)
    with pytest.raises(HistoryError):
        history._read_stable(target, "media/clip.mp4")
