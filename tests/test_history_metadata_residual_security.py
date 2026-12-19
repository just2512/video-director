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
