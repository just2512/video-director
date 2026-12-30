"""Top-level Git layout guards for project version history.

``git init --bare`` copies its template by path into ``<git>/hooks`` and
``<git>/info``.  A pre-planted Windows NTFS junction at one of those top-level
entries redirects the copy outside the project unless the whole existing Git
directory tree is validated before any Git subprocess runs.  These tests use a
real ``cmd /c mklink /J`` junction on Windows and assert the external directory
is never written, both for ``history_git_store.init_repository`` directly and
through the production ``ProjectVersionStore.ensure_format`` / ``save`` path.

Positive tests pin the normal contract: a fresh store initializes its private
Git database, writes objects and nested refs, and saves/restores versions.
"""
from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from video_director import film_document as fd
from video_director import history_git_store as git_store
from video_director import project_history as history

_REPARSE_POINT_ATTRIBUTE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

_FILM = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style></head>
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


def _assert_reparse_point(path: Path) -> None:
    if sys.platform == "win32":
        attributes = int(getattr(path.lstat(), "st_file_attributes", 0))
        assert attributes & _REPARSE_POINT_ATTRIBUTE, (
            "the planted link must be a reparse point")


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


def _outside_with_sentinel(tmp_path: Path, name: str) -> Path:
    outside = tmp_path / name
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"outside-must-survive")
    return outside


def _assert_no_git_template_files(outside: Path) -> None:
    assert not (outside / "exclude").exists()
    assert list(outside.glob("*.sample")) == []


# --------------------------------------------- top-level git-dir junctions


@pytest.mark.parametrize("entry", ["hooks", "info", "branches", "logs", "custom"])
def test_git_top_level_junction_blocks_init(tmp_path, monkeypatch, entry):
    """A junction at any existing top-level git entry rejects git init."""
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html>scene-v1</html>")
    git_dir = root / ".video-director" / "history" / "git"
    git_dir.mkdir(parents=True)
    outside = _outside_with_sentinel(tmp_path, f"outside-{entry}")
    outside_before = _files_state(outside)
    target = git_dir / entry
    _link_directory(target, outside)
    try:
        _assert_reparse_point(target)
        with pytest.raises(git_store.GitStoreError):
            git_store.init_repository(git_dir, root)
        assert _files_state(outside) == outside_before
        assert sorted(item.name for item in outside.iterdir()) == ["keep.txt"]
        _assert_no_git_template_files(outside)
    finally:
        _unlink_directory_link(target)


@pytest.mark.parametrize("entry", ["hooks", "info"])
def test_git_top_level_junction_blocks_production_save(
        tmp_path, monkeypatch, entry):
    """ProjectVersionStore.ensure_format/save fail closed on the junction."""
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html>scene-v1</html>")
    git_dir = root / ".video-director" / "history" / "git"
    git_dir.mkdir(parents=True)
    outside = _outside_with_sentinel(tmp_path, f"outside-prod-{entry}")
    outside_before = _files_state(outside)
    title_before = (root / "film.html").read_bytes()
    scene_before = (root / "scenes" / "a.html").read_bytes()
    target = git_dir / entry
    _link_directory(target, outside)
    try:
        _assert_reparse_point(target)
        store = history.ProjectVersionStore("p1")
        with pytest.raises(git_store.GitStoreError):
            store.ensure_format()
        with pytest.raises(git_store.GitStoreError):
            store.save()
        assert _files_state(outside) == outside_before
        assert sorted(item.name for item in outside.iterdir()) == ["keep.txt"]
        _assert_no_git_template_files(outside)
        assert (root / "film.html").read_bytes() == title_before
        assert (root / "scenes" / "a.html").read_bytes() == scene_before
    finally:
        _unlink_directory_link(target)


@pytest.mark.parametrize("entry", ["hooks", "info"])
def test_git_top_level_file_where_directory_expected_fails_closed(
        tmp_path, monkeypatch, entry):
    """A regular file where Git needs a directory rejects every git command."""
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html>scene-v1</html>")
    git_dir = root / ".video-director" / "history" / "git"
    git_dir.mkdir(parents=True)
    target = git_dir / entry
    target.write_bytes(b"not-a-directory")
    try:
        with pytest.raises(git_store.GitStoreError):
            git_store.init_repository(git_dir, root)
        with pytest.raises(git_store.GitStoreError):
            git_store.write_blob(git_dir, root, b"escape-nondir")
        assert target.read_bytes() == b"not-a-directory"
    finally:
        target.unlink()


# ------------------------------------------------------ normal Git behavior


def test_fresh_store_save_restore_and_verify_with_real_git(
        tmp_path, monkeypatch):
    """Without a planted link the private Git database works end to end."""
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, b"clip-v1", b"<html>scene-v1</html>")
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    git_dir = root / ".video-director" / "history" / "git"

    assert saved["version_id"]
    assert (git_dir / "HEAD").is_file()
    assert (git_dir / "objects").is_dir()
    assert (git_dir / "refs").is_dir()
    assert store.head() == saved["version_id"]
    assert [row["version_id"] for row in store.versions()] == [saved["version_id"]]
    verified = store.verify()
    assert verified["checked_objects"] >= 1
    assert verified["problems"] == []
    assert verified["git_problems"] == []

    (root / "scenes" / "a.html").write_bytes(b"<html>changed</html>")
    report = store.restore(saved["version_id"])
    assert report.get("restore_status") == "COMPLETE"
    assert (root / "scenes" / "a.html").read_bytes() == b"<html>scene-v1</html>"


def test_git_object_and_nested_ref_writes_still_work(tmp_path, monkeypatch):
    """Real blob writes and nested ref updates remain allowed after the guard."""
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage, b"clip-v1", b"<html>scene-v1</html>")
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    git_dir = history._git_dir("p1")
    work_tree = history._project_root("p1")

    data = b"positive-top-level-object"
    blob_id = git_store.write_blob(git_dir, work_tree, data)
    assert git_store.read_blob(git_dir, work_tree, blob_id) == data

    ref = "refs/heads/positive/nested"
    git_store.update_ref(git_dir, work_tree, ref, saved["version_id"])
    assert git_store.read_ref(git_dir, work_tree, ref) == saved["version_id"]
    ref_file = git_dir / "refs" / "heads" / "positive" / "nested"
    assert ref_file.is_file()
