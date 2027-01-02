"""Residual path guards for project version history (post #474/D).

Three gaps left after the merged directory guard:

- a junction/symlink at the *project root* must not retarget History at a
  sibling project (``fd._project_root`` resolves first, so History inspects the
  lexical directory itself);
- a pre-planted file symlink/reparse point at a CAS object leaf must fail
  closed, and CAS reads verify digest and recorded length;
- ``history_git_store.init_repository`` must require an already-existing, real
  ``git`` directory instead of ``mkdir(parents=True)``.

Real Windows junctions/symlinks are created under ``tmp_path`` and removed in
``finally``; a file-symlink test skips only when the OS denies the privilege.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from video_director import film_document as fd
from video_director import history_git_store as git_store
from video_director import history_manifest as manifest_codec
from video_director import history_transaction as journal
from video_director import project_history as history
from video_director import project_version_store as version_store

_REPARSE_POINT_ATTRIBUTE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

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


def _storage(tmp_path: Path, monkeypatch) -> Path:
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    return storage


def _write(root: Path, rel: str, data: bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _make_project(pid: str, storage: Path, clip_bytes: bytes,
                  scene_bytes: bytes) -> Path:
    root = storage / pid
    root.mkdir(parents=True, exist_ok=True)
    _write(root, "film.html", _FILM.encode("utf-8"))
    _write(root, "scenes/a.html", scene_bytes)
    _write(root, "media/clip.mp4", clip_bytes)
    fd.parse_film((root / fd.FILM_NAME).read_text(encoding="utf-8"))
    return root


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
    try:
        os.rmdir(link)
    except NotADirectoryError:
        link.unlink()
    except FileNotFoundError:
        pass


def _link_file(link: Path, target: Path) -> None:
    """Create a file symlink, skipping only when the OS denies the privilege."""
    try:
        os.symlink(target, link)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314 or exc.errno in (
                errno.EPERM, errno.EACCES):
            pytest.skip(f"OS denies file symlink creation: {exc}")
        raise


def _assert_reparse_point(path: Path) -> None:
    if sys.platform == "win32":
        attributes = int(getattr(path.lstat(), "st_file_attributes", 0))
        assert attributes & _REPARSE_POINT_ATTRIBUTE, (
            "the junction must be a reparse point")


def _files_state(root: Path) -> dict[str, bytes]:
    """Exact bytes of every regular, non-linked file under a directory."""
    state: dict[str, bytes] = {}
    for path in root.rglob("*"):
        try:
            metadata = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(metadata.st_mode) and not (
                int(getattr(metadata, "st_file_attributes", 0) or 0)
                & _REPARSE_POINT_ATTRIBUTE):
            state[path.relative_to(root).as_posix()] = path.read_bytes()
    return state


def _saved_project(tmp_path, monkeypatch, pid="p1", clip=b"clip-v1",
                   scene=b"<html><head></head><body>scene-v1</body></html>"):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project(pid, storage, clip, scene)
    store = history.ProjectVersionStore(pid)
    return storage, root, store, store.save()


# ------------------------------------------------------- project-root junction


def test_project_root_junction_to_sibling_project_fails_closed(
        tmp_path, monkeypatch):
    """A junction at <storage>/p1 -> <storage>/p2 must never reach p2 History."""
    storage = _storage(tmp_path, monkeypatch)
    p1 = _make_project("p1", storage, b"clip-p1", b"<html>scene-p1</html>")
    p2 = _make_project("p2", storage, b"clip-p2", b"<html>scene-p2</html>")
    store1 = history.ProjectVersionStore("p1")
    saved1 = store1.save()
    store2 = history.ProjectVersionStore("p2")
    store2.save()

    p2_before = _files_state(p2)
    head2_before = store2.head()

    real = storage / "p1-real"
    p1.rename(real)
    _link_directory(p1, p2)
    try:
        _assert_reparse_point(p1)
        # The global FilmDocument path helper still resolves through the
        # junction; History must not rely on it.
        assert fd._project_root("p1") == p2.resolve()

        with pytest.raises(history.HistoryError):
            history._project_root("p1")
        with pytest.raises(history.HistoryError):
            history._history_root("p1")
        with pytest.raises(history.HistoryError):
            history._git_dir("p1")
        with pytest.raises(history.HistoryError):
            store1.save()
        with pytest.raises(history.HistoryError):
            store1.head()
        with pytest.raises(history.HistoryError):
            store1.versions()
        with pytest.raises(history.HistoryError):
            store1.verify()
        with pytest.raises(history.HistoryError):
            store1.load(saved1["version_id"])
        with pytest.raises(history.HistoryError):
            store1.restore(saved1["version_id"])
        with pytest.raises(history.HistoryError):
            store1.recover_interrupted()
        with pytest.raises(history.HistoryError):
            history.project_versions("p1")
        with pytest.raises(journal.TransactionError):
            store1.pending_transactions()
        with pytest.raises(journal.TransactionError):
            journal.list_records("p1")
        with pytest.raises(journal.TransactionError):
            journal.read("p1", "restore-root-junction")

        assert _files_state(p2) == p2_before
        assert store2.head() == head2_before
        assert journal.list_records("p2") == []
    finally:
        _unlink_directory_link(p1)
        real.rename(p1)


def test_project_root_with_spaces_and_unicode_still_works(tmp_path, monkeypatch):
    storage = tmp_path / "存储 根 with spaces"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = _make_project("p1", storage, b"clip-v1", b"<html>scene-v1</html>")
    store = history.ProjectVersionStore("p1")

    assert history._project_root("p1") == (storage / "p1").resolve()
    saved = store.save()
    assert store.head() == saved["version_id"]
    assert [row["version_id"] for row in store.versions()] == [saved["version_id"]]
    store.restore(saved["version_id"])
    assert (root / "scenes" / "a.html").read_bytes() == b"<html>scene-v1</html>"


# ------------------------------------------------------------ CAS object leafs


def _cas_entry(saved: dict, ref: str = "scenes/a.html") -> dict:
    return next(entry for entry in saved["entries"] if entry["ref"] == ref)


def test_cas_leaf_file_symlink_fails_closed(tmp_path, monkeypatch):
    """A CAS leaf symlink is refused even when the outside file has the bytes."""
    _storage_path, root, store, saved = _saved_project(tmp_path, monkeypatch)
    entry = _cas_entry(saved)
    cas_path = history._object_path("p1", entry["kind"], entry["cas"])
    original = cas_path.read_bytes()
    outside = tmp_path / "outside-cas.bin"
    outside.write_bytes(original)
    outside_before = outside.read_bytes()
    film_before = (root / "film.html").read_bytes()
    scene_before = (root / "scenes" / "a.html").read_bytes()
    head_before = store.head()

    cas_path.unlink()
    _link_file(cas_path, outside)
    try:
        with pytest.raises(history.HistoryError):
            manifest_codec._read_cas_verified(cas_path, entry["sha256"])
        with pytest.raises(history.HistoryError):
            history._read_cas_object(cas_path, entry["sha256"])

        record = {"transaction_id": "restore-cas-link", "operations": [{
            "ref": entry["ref"], "kind": entry["kind"],
            "cas": entry["cas"], "after_sha": entry["sha256"],
        }]}
        with pytest.raises(RuntimeError):
            manifest_codec._complete_journal(
                "p1", record, lambda ref: root / ref)

        with pytest.raises(history.HistoryError):
            store.restore(saved["version_id"])

        assert outside.read_bytes() == outside_before
        assert (root / "film.html").read_bytes() == film_before
        assert (root / "scenes" / "a.html").read_bytes() == scene_before
        assert store.head() == head_before
        assert journal.list_records("p1") == []
    finally:
        cas_path.unlink(missing_ok=True)
        cas_path.write_bytes(original)


def test_cas_leaf_junction_fails_closed(tmp_path, monkeypatch):
    """A junction at a CAS object leaf is refused without reading through it."""
    _storage_path, root, store, saved = _saved_project(tmp_path, monkeypatch)
    entry = _cas_entry(saved)
    cas_path = history._object_path("p1", entry["kind"], entry["cas"])
    original = cas_path.read_bytes()
    outside = tmp_path / "outside-cas-dir"
    outside.mkdir()
    keep = outside / "keep.txt"
    keep.write_bytes(b"outside-must-survive")
    film_before = (root / "film.html").read_bytes()
    head_before = store.head()

    cas_path.unlink()
    _link_directory(cas_path, outside)
    try:
        _assert_reparse_point(cas_path)
        with pytest.raises(history.HistoryError):
            history._read_cas_object(cas_path, entry["sha256"])
        record = {"transaction_id": "restore-cas-junction", "operations": [{
            "ref": entry["ref"], "kind": entry["kind"],
            "cas": entry["cas"], "after_sha": entry["sha256"],
        }]}
        with pytest.raises(RuntimeError):
            manifest_codec._complete_journal(
                "p1", record, lambda ref: root / ref)
        with pytest.raises(history.HistoryError):
            store.restore(saved["version_id"])

        assert sorted(item.name for item in outside.iterdir()) == ["keep.txt"]
        assert keep.read_bytes() == b"outside-must-survive"
        assert (root / "film.html").read_bytes() == film_before
        assert store.head() == head_before
        assert journal.list_records("p1") == []
    finally:
        _unlink_directory_link(cas_path)
        cas_path.write_bytes(original)


def test_cas_missing_and_wrong_hash_fail_closed_without_mutation(
        tmp_path, monkeypatch):
    _storage_path, root, store, saved = _saved_project(tmp_path, monkeypatch)
    entry = _cas_entry(saved)
    cas_path = history._object_path("p1", entry["kind"], entry["cas"])
    original = cas_path.read_bytes()
    film_before = (root / "film.html").read_bytes()
    scene_before = (root / "scenes" / "a.html").read_bytes()
    head_before = store.head()

    cas_path.unlink()
    with pytest.raises(history.HistoryError):
        history._read_cas_object(cas_path, entry["sha256"])
    with pytest.raises(history.HistoryError):
        store.restore(saved["version_id"])
    assert store.head() == head_before
    assert journal.list_records("p1") == []

    cas_path.write_bytes(b"\x00" * len(original))
    with pytest.raises(history.HistoryError):
        history._read_cas_object(cas_path, entry["sha256"])
    with pytest.raises(history.HistoryError):
        store.restore(saved["version_id"])

    assert (root / "film.html").read_bytes() == film_before
    assert (root / "scenes" / "a.html").read_bytes() == scene_before
    assert store.head() == head_before
    assert journal.list_records("p1") == []

    cas_path.write_bytes(original)
    store.restore(saved["version_id"])
    assert (root / "scenes" / "a.html").read_bytes() == scene_before


def test_cas_recorded_length_is_verified(tmp_path, monkeypatch):
    _storage_path, _root, _store, saved = _saved_project(tmp_path, monkeypatch)
    entry = _cas_entry(saved)
    cas_path = history._object_path("p1", entry["kind"], entry["cas"])

    with pytest.raises(history.HistoryError, match="size mismatch"):
        history._read_cas_object(
            cas_path, entry["sha256"], len(cas_path.read_bytes()) + 1)


def test_v1_migration_rejects_recorded_length_and_digest_mismatch(
        tmp_path, monkeypatch):
    """The legacy manifest records size_bytes; migration must verify it."""
    storage = _storage(tmp_path, monkeypatch)
    root = storage / "p1"
    root.mkdir(parents=True)
    version_id = "00000001-00000000-00000000-00000001"
    history_root = _write_v1_store(root, version_id, [
        ("film.html", "object", b"<html>film</html>"),
        ("scenes/a.html", "object", b"<html>scene</html>"),
    ])
    snapshot = history_root / "snapshots" / f"{version_id}.json"
    manifest = json.loads(snapshot.read_text(encoding="utf-8"))
    manifest["entries"][0]["size_bytes"] += 1
    snapshot.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(history.HistoryError, match="size mismatch"):
        history.ProjectVersionStore("p1").ensure_format()
    assert json.loads(
        (history_root / "format.json").read_text(encoding="utf-8")
    )["format_version"] == 1

    # Restore the correct length and corrupt the bytes instead, same length.
    manifest["entries"][0]["size_bytes"] -= 1
    snapshot.write_text(json.dumps(manifest), encoding="utf-8")
    digest = manifest["entries"][0]["sha256"]
    object_path = history_root / "objects" / digest
    data = object_path.read_bytes()
    object_path.write_bytes(b"\x00" * len(data))

    with pytest.raises(history.HistoryError, match="corrupted"):
        history.ProjectVersionStore("p1").ensure_format()
    assert json.loads(
        (history_root / "format.json").read_text(encoding="utf-8")
    )["format_version"] == 1


def _write_v1_store(root: Path, version_id: str,
                    entries: list[tuple[str, str, bytes]]) -> Path:
    history_root = root / ".video-director" / "history"
    snapshots = history_root / "snapshots"
    snapshots.mkdir(parents=True)
    objects = history_root / "objects"
    (objects / "media").mkdir(parents=True)
    recorded = []
    total = 0
    for ref, kind, data in entries:
        digest = hashlib.sha256(data).hexdigest()
        target = (objects / "media" if kind == "media" else objects) / digest
        target.write_bytes(data)
        recorded.append({"ref": ref, "kind": kind, "sha256": digest,
                         "size_bytes": len(data), "source": "closure"})
        total += len(data)
    manifest = {
        "version_id": version_id,
        "parent": None,
        "film_revision": version_id,
        "film_sha256": None,
        "label": None,
        "created_ns": 1,
        "entries": recorded,
        "total_bytes": total,
        "closure_status": "COMPLETE",
        "closure_summary": {"node_count": len(recorded), "missing": [],
                            "external": [], "unresolved": [],
                            "duplicate_content": []},
    }
    (snapshots / f"{version_id}.json").write_text(
        json.dumps(manifest), encoding="utf-8")
    (history_root / "head.json").write_text(
        json.dumps({"version_id": version_id, "saved_ns": 2}), encoding="utf-8")
    (history_root / "format.json").write_text(
        json.dumps({"format_version": 1}), encoding="utf-8")
    return history_root


# --------------------------------------------------------- git init boundary


def test_init_repository_rejects_a_missing_directory_without_creating_it(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html>scene</html>")
    work_tree = history._project_root("p1")

    absent = root / ".video-director" / "history" / "git"
    assert not absent.exists()
    with pytest.raises(git_store.GitStoreError):
        git_store.init_repository(absent, work_tree)
    assert not absent.exists()
    assert not absent.parent.exists()

    deeper = tmp_path / "no-parent" / "git"
    with pytest.raises(git_store.GitStoreError):
        git_store.init_repository(deeper, work_tree)
    assert not deeper.parent.exists()


def test_init_repository_rejects_a_junction_at_the_git_directory(
        tmp_path, monkeypatch):
    _storage_path, root, store, saved = _saved_project(tmp_path, monkeypatch)
    film_before = (root / "film.html").read_bytes()
    scene_before = (root / "scenes" / "a.html").read_bytes()
    head_before = store.head()
    git_dir = history._git_dir("p1")
    real = git_dir.with_name("git-real")
    git_dir.rename(real)
    outside = tmp_path / "outside-git"
    outside.mkdir()
    keep = outside / "keep.txt"
    keep.write_bytes(b"outside-must-survive")
    _link_directory(git_dir, outside)
    try:
        _assert_reparse_point(git_dir)
        with pytest.raises(git_store.GitStoreError):
            git_store.init_repository(git_dir, history._project_root("p1"))
        with pytest.raises(history.HistoryError):
            history._git_dir("p1")
        with pytest.raises(history.HistoryError):
            store.save()
        assert sorted(entry.name for entry in outside.iterdir()) == ["keep.txt"]
        assert keep.read_bytes() == b"outside-must-survive"
    finally:
        _unlink_directory_link(git_dir)
        real.rename(git_dir)
    _assert_rejected_write_preserved(
        root, store, saved, film_before, scene_before, head_before)


def test_git_objects_junction_blocks_all_object_writes(tmp_path, monkeypatch):
    """A junction at git/objects must stop blob, tree and commit writes."""
    _storage_path, root, store, saved = _saved_project(tmp_path, monkeypatch)
    film_before = (root / "film.html").read_bytes()
    scene_before = (root / "scenes" / "a.html").read_bytes()
    head_before = store.head()
    git_dir = history._git_dir("p1")
    work_tree = history._project_root("p1")
    objects = git_dir / "objects"
    real = git_dir / "objects-real"
    objects.rename(real)
    outside = tmp_path / "outside-git-objects"
    outside.mkdir()
    _link_directory(objects, outside)
    try:
        _assert_reparse_point(objects)
        with pytest.raises(git_store.GitStoreError):
            git_store.write_blob(git_dir, work_tree, b"escape-object")
        with pytest.raises(git_store.GitStoreError):
            git_store.build_tree(git_dir, work_tree, {})
        with pytest.raises(git_store.GitStoreError):
            git_store.commit_tree(
                git_dir, work_tree, "0" * 40, message="escape-commit")
        assert list(outside.iterdir()) == []
    finally:
        _unlink_directory_link(objects)
        real.rename(objects)
    _assert_rejected_write_preserved(
        root, store, saved, film_before, scene_before, head_before)


def test_git_refs_junction_blocks_ref_updates(tmp_path, monkeypatch):
    """A junction at git/refs must stop ref writes before Git runs."""
    _storage_path, root, store, saved = _saved_project(tmp_path, monkeypatch)
    film_before = (root / "film.html").read_bytes()
    scene_before = (root / "scenes" / "a.html").read_bytes()
    head_before = store.head()
    git_dir = history._git_dir("p1")
    work_tree = history._project_root("p1")
    refs = git_dir / "refs"
    real = git_dir / "refs-real"
    refs.rename(real)
    outside = tmp_path / "outside-git-refs"
    outside.mkdir()
    _link_directory(refs, outside)
    try:
        _assert_reparse_point(refs)
        with pytest.raises(git_store.GitStoreError):
            git_store.update_ref(
                git_dir, work_tree, "refs/heads/escape",
                saved["version_id"])
        assert list(outside.iterdir()) == []
    finally:
        _unlink_directory_link(refs)
        real.rename(refs)
    _assert_rejected_write_preserved(
        root, store, saved, film_before, scene_before, head_before)


@pytest.mark.parametrize("name", ["objects", "refs"])
def test_init_repository_rejects_preplanted_git_target_links(
        tmp_path, monkeypatch, name):
    """git init must not follow a pre-planted objects/refs junction."""
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html>scene</html>")
    git_dir = root / ".video-director" / "history" / "git"
    git_dir.mkdir(parents=True)
    outside = tmp_path / f"outside-init-{name}"
    outside.mkdir()
    keep = outside / "keep.txt"
    keep.write_bytes(b"outside-must-survive")
    target = git_dir / name
    _link_directory(target, outside)
    try:
        _assert_reparse_point(target)
        with pytest.raises(git_store.GitStoreError):
            git_store.init_repository(git_dir, root)
        assert sorted(item.name for item in outside.iterdir()) == ["keep.txt"]
        assert keep.read_bytes() == b"outside-must-survive"
    finally:
        _unlink_directory_link(target)


# ------------------------------------------------- git deeper layout guards


def _blob_id(data: bytes) -> str:
    return hashlib.sha1(
        b"blob " + str(len(data)).encode("ascii") + b"\0" + data
    ).hexdigest()


def _fresh_blob(git_dir: Path, prefix: str) -> tuple[bytes, str]:
    """Return bytes whose loose-object fan-out directory does not exist yet."""
    objects = git_dir / "objects"
    for index in range(1000):
        data = f"{prefix}-{index}".encode()
        blob_id = _blob_id(data)
        if not (objects / blob_id[:2]).exists():
            return data, blob_id
    pytest.fail(f"could not find a free object fan-out directory for {prefix}")


def _outside_with_sentinel(tmp_path: Path, name: str) -> Path:
    outside = tmp_path / name
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"outside-must-survive")
    return outside


def _assert_rejected_write_preserved(
        root: Path, store, saved: dict, film_before: bytes,
        scene_before: bytes, head_before: str) -> None:
    assert (root / "film.html").read_bytes() == film_before
    assert (root / "scenes" / "a.html").read_bytes() == scene_before
    assert store.head() == head_before == saved["version_id"]
    assert journal.list_records("p1") == []


def test_git_object_fanout_junction_blocks_real_hash_object_write(
        tmp_path, monkeypatch):
    """A junction at objects/<2-hex> rejects a real hash-object -w write."""
    _storage_path, root, store, saved = _saved_project(tmp_path, monkeypatch)
    film_before = (root / "film.html").read_bytes()
    scene_before = (root / "scenes" / "a.html").read_bytes()
    head_before = store.head()
    git_dir = history._git_dir("p1")
    work_tree = history._project_root("p1")
    data, blob_id = _fresh_blob(git_dir, "escape-object")
    assert git_store.run_git(
        git_dir, work_tree, "hash-object", "--stdin", stdin=data
    ).stdout.decode("utf-8").strip() == blob_id
    fanout = git_dir / "objects" / blob_id[:2]
    assert not fanout.exists()
    outside = _outside_with_sentinel(tmp_path, "outside-git-fanout")
    outside_before = _files_state(outside)
    _link_directory(fanout, outside)
    try:
        _assert_reparse_point(fanout)
        with pytest.raises(git_store.GitStoreError):
            git_store.run_git(
                git_dir, work_tree, "hash-object", "-w", "--stdin",
                stdin=data)
        with pytest.raises(git_store.GitStoreError):
            git_store.write_blob(git_dir, work_tree, data)
        assert _files_state(outside) == outside_before
        assert sorted(item.name for item in outside.iterdir()) == ["keep.txt"]
        assert not (outside / blob_id[2:]).exists()
    finally:
        _unlink_directory_link(fanout)
    _assert_rejected_write_preserved(
        root, store, saved, film_before, scene_before, head_before)


@pytest.mark.parametrize("relative,ref", [
    ("refs/heads", "refs/heads/escape"),
    ("refs/heads/nested", "refs/heads/nested/escape"),
])
def test_git_ref_namespace_junction_blocks_real_update_ref(
        tmp_path, monkeypatch, relative, ref):
    """A junction at refs/heads or a nested namespace rejects update-ref."""
    _storage_path, root, store, saved = _saved_project(tmp_path, monkeypatch)
    film_before = (root / "film.html").read_bytes()
    scene_before = (root / "scenes" / "a.html").read_bytes()
    head_before = store.head()
    git_dir = history._git_dir("p1")
    work_tree = history._project_root("p1")
    target = git_dir / relative
    target.mkdir(exist_ok=True)
    assert target.is_dir(), f"expected a real {relative} directory"
    real = target.with_name(target.name + "-real")
    target.rename(real)
    outside = _outside_with_sentinel(
        tmp_path, f"outside-git-ref-{relative.replace('/', '-')}")
    outside_before = _files_state(outside)
    _link_directory(target, outside)
    try:
        _assert_reparse_point(target)
        with pytest.raises(git_store.GitStoreError):
            git_store.update_ref(git_dir, work_tree, ref, saved["version_id"])
        with pytest.raises(git_store.GitStoreError):
            git_store.run_git(
                git_dir, work_tree, "update-ref", ref, saved["version_id"])
        assert _files_state(outside) == outside_before
        assert sorted(item.name for item in outside.iterdir()) == ["keep.txt"]
        assert not (outside / "escape").exists()
    finally:
        _unlink_directory_link(target)
        real.rename(target)
    _assert_rejected_write_preserved(
        root, store, saved, film_before, scene_before, head_before)


@pytest.mark.parametrize("name,command", [
    ("info", ("update-server-info",)),
    ("pack", ("repack", "-a", "-d")),
])
def test_git_objects_info_and_pack_links_block_real_commands(
        tmp_path, monkeypatch, name, command):
    """Links at objects/info and objects/pack reject commands that write them."""
    _storage_path, root, store, saved = _saved_project(tmp_path, monkeypatch)
    film_before = (root / "film.html").read_bytes()
    scene_before = (root / "scenes" / "a.html").read_bytes()
    head_before = store.head()
    git_dir = history._git_dir("p1")
    work_tree = history._project_root("p1")
    target = git_dir / "objects" / name
    assert target.is_dir()
    real = target.with_name(name + "-real")
    target.rename(real)
    outside = _outside_with_sentinel(tmp_path, f"outside-git-objects-{name}")
    outside_before = _files_state(outside)
    _link_directory(target, outside)
    try:
        _assert_reparse_point(target)
        with pytest.raises(git_store.GitStoreError):
            git_store.run_git(git_dir, work_tree, *command)
        with pytest.raises(git_store.GitStoreError):
            git_store.write_blob(git_dir, work_tree, b"escape-info-pack")
        assert _files_state(outside) == outside_before
        assert sorted(item.name for item in outside.iterdir()) == ["keep.txt"]
    finally:
        _unlink_directory_link(target)
        real.rename(target)
    _assert_rejected_write_preserved(
        root, store, saved, film_before, scene_before, head_before)


@pytest.mark.parametrize("relative", [
    "objects/info", "objects/pack", "objects/ab", "refs/heads", "refs/tags",
])
def test_git_expected_subdirectory_that_is_a_file_fails_closed(
        tmp_path, monkeypatch, relative):
    """A regular file where Git expects a directory fails closed."""
    _storage_path, _root, _store, saved = _saved_project(tmp_path, monkeypatch)
    git_dir = history._git_dir("p1")
    work_tree = history._project_root("p1")
    target = git_dir / relative
    real = None
    if target.exists():
        real = target.with_name(target.name + "-real")
        target.rename(real)
    target.write_bytes(b"not-a-directory")
    try:
        with pytest.raises(git_store.GitStoreError):
            git_store.write_blob(git_dir, work_tree, b"escape-nondir")
        with pytest.raises(git_store.GitStoreError):
            git_store.update_ref(
                git_dir, work_tree, "refs/heads/escape", saved["version_id"])
    finally:
        target.unlink()
        if real is not None:
            real.rename(target)


def test_git_object_fanout_symlink_fails_closed(tmp_path, monkeypatch):
    """A directory symlink at objects/<2-hex> fails closed when permitted."""
    _storage_path, _root, _store, _saved = _saved_project(tmp_path, monkeypatch)
    git_dir = history._git_dir("p1")
    work_tree = history._project_root("p1")
    data, blob_id = _fresh_blob(git_dir, "symlink-object")
    fanout = git_dir / "objects" / blob_id[:2]
    outside = _outside_with_sentinel(tmp_path, "outside-git-fanout-symlink")
    outside_before = _files_state(outside)
    try:
        os.symlink(outside, fanout, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314 or exc.errno in (
                errno.EPERM, errno.EACCES):
            pytest.skip(f"OS denies directory symlink creation: {exc}")
        raise
    try:
        with pytest.raises(git_store.GitStoreError):
            git_store.write_blob(git_dir, work_tree, data)
        assert _files_state(outside) == outside_before
        assert sorted(item.name for item in outside.iterdir()) == ["keep.txt"]
    finally:
        _unlink_directory_link(fanout)


def test_git_ref_heads_symlink_fails_closed(tmp_path, monkeypatch):
    """A directory symlink at refs/heads fails closed when permitted."""
    _storage_path, _root, _store, saved = _saved_project(tmp_path, monkeypatch)
    git_dir = history._git_dir("p1")
    work_tree = history._project_root("p1")
    target = git_dir / "refs" / "heads"
    real = target.with_name("heads-real")
    target.rename(real)
    outside = _outside_with_sentinel(tmp_path, "outside-git-heads-symlink")
    outside_before = _files_state(outside)
    try:
        os.symlink(outside, target, target_is_directory=True)
    except OSError as exc:
        real.rename(target)
        if getattr(exc, "winerror", None) == 1314 or exc.errno in (
                errno.EPERM, errno.EACCES):
            pytest.skip(f"OS denies directory symlink creation: {exc}")
        raise
    try:
        with pytest.raises(git_store.GitStoreError):
            git_store.update_ref(
                git_dir, work_tree, "refs/heads/escape", saved["version_id"])
        assert _files_state(outside) == outside_before
        assert sorted(item.name for item in outside.iterdir()) == ["keep.txt"]
    finally:
        _unlink_directory_link(target)
        real.rename(target)


def test_git_real_nested_directories_allow_object_and_ref_writes(
        tmp_path, monkeypatch):
    """Normal real directories still permit hash-object -w and update-ref."""
    _storage_path, _root, _store, saved = _saved_project(tmp_path, monkeypatch)
    git_dir = history._git_dir("p1")
    work_tree = history._project_root("p1")

    data = b"positive-object-write"
    blob_id = git_store.write_blob(git_dir, work_tree, data)
    assert blob_id == _blob_id(data)
    loose = git_dir / "objects" / blob_id[:2] / blob_id[2:]
    assert loose.is_file()
    assert git_store.read_blob(git_dir, work_tree, blob_id) == data

    ref = "refs/heads/positive/nested"
    git_store.update_ref(git_dir, work_tree, ref, saved["version_id"])
    ref_file = git_dir / "refs" / "heads" / "positive" / "nested"
    assert ref_file.is_file()
    assert git_store.read_ref(git_dir, work_tree, ref) == saved["version_id"]


def test_object_path_rejects_non_digest_cas_names(tmp_path, monkeypatch):
    """A forged cas field must not become a traversal/absolute path."""
    _saved_project(tmp_path, monkeypatch)
    for bad in ("../../outside", "C:/Windows/win.ini", "..\\..\\outside",
                "0" * 63, "A" * 64, None):
        with pytest.raises(history.HistoryError):
            history._object_path("p1", "object", bad)
    digest = "0" * 64
    assert history._object_path("p1", "object", digest).name == digest


def test_fresh_and_existing_history_still_open(tmp_path, monkeypatch):
    _storage_path, _root, _store, saved = _saved_project(tmp_path, monkeypatch)
    git_dir = history._git_dir("p1")

    assert (git_dir / "HEAD").is_file()
    reopened = history.ProjectVersionStore("p1")
    assert reopened.head() == saved["version_id"]
    assert [row["version_id"] for row in reopened.versions()] == [
        saved["version_id"]]
    reopened.restore(saved["version_id"])


# -------------------------------------- shared Library storage-root junction

_SHARED_FILM = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90"></head>
<body><section id="clip-track" data-label="clip">
<video id="v1" src="media/clip.mp4#t=0,2" at="0" data-asset-id="lib-clip"
 style="left:0px;top:0px;width:160px;height:90px"></video>
</section></body></html>"""


def _shared_library_project(
    root: Path,
    asset_id: str = "lib-clip",
    library_data: bytes = b"library-video-v1",
) -> Path:
    project = root / "p1"
    (project / "media").mkdir(parents=True, exist_ok=True)
    (project / "film.html").write_text(_SHARED_FILM, encoding="utf-8")
    (project / "media" / "clip.mp4").write_bytes(b"clip-bytes")
    library = root / "assets" / "local"
    library.mkdir(parents=True, exist_ok=True)
    payload = library / f"{asset_id}.mp4"
    payload.write_bytes(library_data)
    digest = hashlib.sha256(library_data).hexdigest()
    catalog = {
        asset_id: {
            "asset_id": asset_id,
            "type": "video",
            "source": "user",
            "file": str(payload),
            "content_hash": digest,
            "tags": [],
            "description": "",
            "created_at": 1,
        }
    }
    (root / "assets" / "catalog.json").write_text(
        json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    return payload


def _tree_snapshot(root: Path) -> dict[str, bytes | None]:
    state: dict[str, bytes | None] = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        if stat.S_ISREG(info.st_mode):
            state[path.relative_to(root).as_posix()] = path.read_bytes()
        elif stat.S_ISDIR(info.st_mode):
            state[path.relative_to(root).as_posix()] = None
    return state


def _shared_asset_entry(manifest: dict) -> dict:
    return next(
        entry for entry in manifest["entries"]
        if entry.get("entry_type") == "asset_id"
    )


def _require_junction_attributes(link: Path) -> None:
    info = link.lstat()
    assert link.is_junction()
    assert link.is_symlink() is False
    assert int(getattr(info, "st_file_attributes", 0)) & _REPARSE_POINT_ATTRIBUTE


def _junction(link: Path, target: Path) -> None:
    """Create a real Windows NTFS junction; never skip on creation failure."""
    completed = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, text=True, check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    _require_junction_attributes(link)


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS junction test")
def test_shared_asset_storage_root_junction_blocks_save_before_resolve(
        tmp_path, monkeypatch):
    """A storage-root junction must fail closed before Catalog/Library access."""
    external = tmp_path / "external"
    _shared_library_project(external)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(external))
    store = history.ProjectVersionStore("p1")
    first = store.save(label="v1")
    assert _shared_asset_entry(first)["asset_id"] == "lib-clip"

    storage = tmp_path / "storage"
    _junction(storage, external)
    try:
        monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
        before = _tree_snapshot(external)
        # The raw configured root must be rejected before any resolve().
        with pytest.raises(history.HistoryError):
            version_store._readonly_storage_root()
        with pytest.raises(history.HistoryError):
            store.save(label="v2")
        assert _tree_snapshot(external) == before
        # With the storage root still redirected, history reads fail closed too
        # (main #555 validates storage ancestry for every project-root lookup).
        with pytest.raises(history.HistoryError):
            store.head()
    finally:
        _unlink_directory_link(storage)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(external))
    assert store.head() == first["version_id"]


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS junction test")
def test_shared_asset_storage_root_junction_rejects_restore_preflight_and_write(
        tmp_path, monkeypatch):
    """Restore preflight and write paths reject the junction before mutation."""
    external = tmp_path / "external"
    payload = _shared_library_project(external)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(external))
    store = history.ProjectVersionStore("p1")
    saved = store.save(label="v1")
    manifest = store.load(saved["version_id"])
    entry = _shared_asset_entry(manifest)
    data = store._read_cas_entry_bytes(entry)

    film_path = external / "p1" / "film.html"
    film_path.write_text(
        _SHARED_FILM.replace(' data-asset-id="lib-clip"', ""), encoding="utf-8")
    no_asset = store.save(label="v2-no-asset")
    assert not any(
        item.get("entry_type") == "asset_id" for item in no_asset["entries"])

    # External target lacks the payload and its catalog row, so a restore
    # write path would recreate them through the junction if it got that far.
    payload.unlink()
    catalog_path = external / "assets" / "catalog.json"
    catalog_path.write_text("{}", encoding="utf-8")

    storage = tmp_path / "storage"
    _junction(storage, external)
    try:
        monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
        before = _tree_snapshot(external)
        with pytest.raises(history.HistoryError):
            store._prepare_shared_asset_restores([(entry, data)], manifest)
        with pytest.raises(history.HistoryError):
            store.restore(saved["version_id"])
        with pytest.raises(history.HistoryError):
            store.restore(no_asset["version_id"])
        assert _tree_snapshot(external) == before
        assert not payload.exists()
        assert catalog_path.read_text(encoding="utf-8") == "{}"
        # With the storage root still redirected, history reads fail closed too
        # (main #555 validates storage ancestry for every project-root lookup).
        with pytest.raises(history.HistoryError):
            store.head()
        with pytest.raises((history.HistoryError, journal.TransactionError)):
            store.pending_transactions()
    finally:
        _unlink_directory_link(storage)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(external))
    assert store.pending_transactions() == []
    assert store.head() == no_asset["version_id"]


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS junction test")
def test_shared_asset_storage_root_junction_rejected_for_monkeypatched_root(
        tmp_path, monkeypatch):
    """The legacy monkeypatched composer_storage_root is validated too."""
    from video_director import config as config_module

    external = tmp_path / "external"
    _shared_library_project(external)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(external))
    store = history.ProjectVersionStore("p1")
    store.save(label="v1")

    storage = tmp_path / "storage"
    _junction(storage, external)
    try:
        monkeypatch.setattr(
            config_module, "composer_storage_root", lambda **_kwargs: storage)
        before = _tree_snapshot(external)
        with pytest.raises(history.HistoryError):
            store.save(label="v2")
        assert _tree_snapshot(external) == before
    finally:
        _unlink_directory_link(storage)


@pytest.mark.parametrize("mode", [
    "existing_catalog_missing_payload", "missing_catalog", "corrupt_catalog",
])
def test_restore_shared_asset_catalog_scenarios_in_regular_storage_root(
        tmp_path, monkeypatch, mode):
    """Existing/missing/corrupt catalog behavior is unchanged for a real root."""
    storage = tmp_path / "storage"
    payload = _shared_library_project(storage)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    store = history.ProjectVersionStore("p1")
    saved = store.save(label="v1")
    assert _shared_asset_entry(saved)["asset_id"] == "lib-clip"
    library_data = payload.read_bytes()
    catalog_path = storage / "assets" / "catalog.json"
    catalog_before = catalog_path.read_bytes()

    payload.unlink()
    film_path = storage / "p1" / "film.html"
    film_path.write_text(
        _SHARED_FILM.replace(' data-asset-id="lib-clip"', ""), encoding="utf-8")
    if mode == "missing_catalog":
        catalog_path.unlink()
    elif mode == "corrupt_catalog":
        catalog_path.write_text("{not-json", encoding="utf-8")

    if mode == "corrupt_catalog":
        corrupt_before = catalog_path.read_bytes()
        with pytest.raises(history.HistoryError):
            store.restore(saved["version_id"])
        assert not payload.exists()
        assert catalog_path.read_bytes() == corrupt_before
        assert store.pending_transactions() == []
        return

    result = store.restore(saved["version_id"])
    assert result["restored_library_assets"] == ["lib-clip"]
    assert payload.read_bytes() == library_data
    restored = json.loads(catalog_path.read_text(encoding="utf-8"))
    assert restored["lib-clip"]["asset_id"] == "lib-clip"
    if mode == "existing_catalog_missing_payload":
        assert catalog_path.read_bytes() == catalog_before
    else:
        digest = hashlib.sha256(library_data).hexdigest()
        assert restored["lib-clip"]["content_hash"] in (digest, digest[:24])
    assert store.pending_transactions() == []


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS junction test")
def test_restore_shared_asset_rejects_reparse_catalog_under_regular_root(
        tmp_path, monkeypatch):
    """A junction at catalog.json is refused and never read/written through."""
    storage = tmp_path / "storage"
    payload = _shared_library_project(storage)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    store = history.ProjectVersionStore("p1")
    saved = store.save(label="v1")
    library_data = payload.read_bytes()
    catalog_path = storage / "assets" / "catalog.json"
    catalog_text = catalog_path.read_text(encoding="utf-8")

    outside = tmp_path / "outside-catalog"
    outside.mkdir()
    keep = outside / "keep.txt"
    keep.write_bytes(b"outside-must-survive")
    (outside / "catalog.json").write_text(catalog_text, encoding="utf-8")
    catalog_path.unlink()
    _junction(catalog_path, outside)
    try:
        payload.unlink()
        film_path = storage / "p1" / "film.html"
        film_path.write_text(
            _SHARED_FILM.replace(' data-asset-id="lib-clip"', ""),
            encoding="utf-8")
        with pytest.raises(history.HistoryError):
            store.restore(saved["version_id"])
        assert not payload.exists()
        assert sorted(item.name for item in outside.iterdir()) == [
            "catalog.json", "keep.txt"]
        assert keep.read_bytes() == b"outside-must-survive"
        assert store.pending_transactions() == []
    finally:
        _unlink_directory_link(catalog_path)

    catalog_path.write_text(catalog_text, encoding="utf-8")
    result = store.restore(saved["version_id"])
    assert result["restored_library_assets"] == ["lib-clip"]
    assert payload.read_bytes() == library_data


# ------------------------------------------- history read/save performance guards


def test_version_load_batches_pointer_blob_reads_into_one_git_process(
        tmp_path, monkeypatch):
    """CAS pointer blobs are read with one ``cat-file --batch``, not one per entry."""
    _storage_path, _root, _store, saved = _saved_project(tmp_path, monkeypatch)
    reopened = history.ProjectVersionStore("p1")
    calls: list[tuple[str, ...]] = []
    real_run_git = git_store.run_git

    def counting_run_git(git_dir, work_tree, *args, **kwargs):
        calls.append(tuple(str(arg) for arg in args))
        return real_run_git(git_dir, work_tree, *args, **kwargs)

    def forbidden_read_blob(*_args, **_kwargs):
        raise AssertionError("per-pointer read_blob must not be used for load")

    monkeypatch.setattr(git_store, "run_git", counting_run_git)
    monkeypatch.setattr(git_store, "read_blob", forbidden_read_blob)

    manifest = reopened.load_existing(saved["version_id"])
    assert [entry["ref"] for entry in manifest["entries"]] == [
        entry["ref"] for entry in saved["entries"]]
    batch_calls = [args for args in calls if args[:2] == ("cat-file", "--batch")]
    blob_calls = [args for args in calls if args[:2] == ("cat-file", "blob")]
    assert len(batch_calls) == 1, calls
    assert blob_calls == []
    # log + rev-parse + ls-tree + one batch cat-file + rev-list
    assert len(calls) <= 6, calls

    calls.clear()
    reopened.load(saved["version_id"])
    assert len(calls) <= 6, calls
    assert len([args for args in calls
                if args[:2] == ("cat-file", "--batch")]) == 1
    assert not [args for args in calls if args[:2] == ("cat-file", "blob")]

    calls.clear()
    rows = reopened.versions()
    assert [row["version_id"] for row in rows] == [saved["version_id"]]
    assert rows[0]["entry_count"] == len(saved["entries"])
    assert len([args for args in calls
                if args[:2] == ("cat-file", "--batch")]) == 1
    assert not [args for args in calls if args[:2] == ("cat-file", "blob")]


def test_version_load_missing_pointer_blob_fails_closed_with_batch_read(
        tmp_path, monkeypatch):
    """The batched reader preserves fail-closed typing for bad/missing objects."""
    _storage_path, _root, _store, saved = _saved_project(tmp_path, monkeypatch)
    git_dir = history._git_dir("p1")
    work_tree = history._project_root("p1")
    with pytest.raises(git_store.GitStoreError):
        version_store._read_pointer_blobs(git_dir, work_tree, ["not-an-object-id"])
    tree_id = manifest_codec._require_tree(git_dir, work_tree, saved["version_id"])
    files = git_store.list_tree_files(git_dir, work_tree, tree_id)
    blob_id = files["media/clip.mp4"]
    loose = git_dir / "objects" / blob_id[:2] / blob_id[2:]
    assert loose.is_file()
    os.chmod(loose, 0o600)
    loose.unlink()
    with pytest.raises(git_store.GitStoreError):
        history.ProjectVersionStore("p1").load_existing(saved["version_id"])


def test_save_streams_large_media_without_buffering_it_in_memory(
        tmp_path, monkeypatch):
    """Large media is streamed into the CAS; the save-phase heap stays sub-media."""
    import tracemalloc

    storage = _storage(tmp_path, monkeypatch)
    media = (b"0123456789abcdef" * 65536) * 4  # 4 MiB, above MEDIA_THRESHOLD_BYTES
    _make_project(
        "p1", storage, media,
        b"<html><head></head><body>scene-v1</body></html>")
    store = history.ProjectVersionStore("p1")

    def forbidden_read_stable(*_args, **_kwargs):
        raise AssertionError("save must stream media instead of _read_stable")

    monkeypatch.setattr(version_store, "_read_stable", forbidden_read_stable)
    streamed: dict[str, int] = {}
    real_stream = version_store._stream_stable_cas_object

    def counting_stream(project_id, path, ref, **kwargs):
        result = real_stream(project_id, path, ref, **kwargs)
        streamed[ref] = result[2]
        return result

    monkeypatch.setattr(
        version_store, "_stream_stable_cas_object", counting_stream)
    real_closure = version_store.compute_dependency_closure

    def closure_then_reset_peak(*args, **kwargs):
        result = real_closure(*args, **kwargs)
        tracemalloc.reset_peak()
        return result

    monkeypatch.setattr(
        version_store, "compute_dependency_closure", closure_then_reset_peak)

    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        saved = store.save(label="streamed")
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert streamed["media/clip.mp4"] == len(media)
    assert "scenes/a.html" in streamed
    assert peak < len(media), f"save-phase peak {peak} buffered the media"
    entry = next(
        item for item in saved["entries"] if item["ref"] == "media/clip.mp4")
    expected_digest = hashlib.sha256(media).hexdigest()
    assert entry["kind"] == "media"
    assert entry["sha256"] == expected_digest
    assert entry["cas"] == expected_digest
    cas_path = history._object_path("p1", entry["kind"], entry["cas"])
    assert cas_path.read_bytes() == media

    # Re-save re-verifies the existing CAS object by streaming too.
    second = store.save(label="streamed-again")
    second_entry = next(
        item for item in second["entries"] if item["ref"] == "media/clip.mp4")
    assert second_entry["cas"] == expected_digest
    assert cas_path.read_bytes() == media
