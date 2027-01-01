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

import hashlib
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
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


def _is_reparse(metadata: os.stat_result) -> bool:
    return stat.S_ISLNK(metadata.st_mode) or _has_reparse_attribute(metadata)


def _has_reparse_attribute(metadata: os.stat_result) -> bool:
    return bool(
        int(getattr(metadata, "st_file_attributes", 0) or 0)
        & _REPARSE_POINT_ATTRIBUTE)


def _snapshot_tree(root: Path) -> dict[str, bytes | None]:
    """Exact byte-level state of an external directory tree.

    Directories map to ``None`` and regular files to their exact bytes; any
    reparse point or symlink encountered is recorded as a sentinel so a planted
    link cannot hide inside the snapshot.  Junction directories are not
    descended into.
    """
    snapshot: dict[str, bytes | None] = {}
    for current, dirnames, filenames in os.walk(root):
        base = Path(current)
        kept_dirs: list[str] = []
        for name in dirnames:
            path = base / name
            rel = path.relative_to(root).as_posix()
            metadata = path.lstat()
            if _is_reparse(metadata):
                snapshot[rel] = b"<reparse>"
            else:
                snapshot[rel] = None
                kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in filenames:
            path = base / name
            rel = path.relative_to(root).as_posix()
            metadata = path.lstat()
            snapshot[rel] = (
                b"<reparse>" if _is_reparse(metadata) else path.read_bytes())
    return snapshot


def _set_windows_directory_times(path: Path, metadata: os.stat_result) -> None:
    """Copy a directory's creation/access/write times (Windows only).

    ``os.utime`` cannot set the creation time (``st_ctime_ns`` on Windows is
    ``st_birthtime_ns``), so a deleted-and-recreated directory can be given the
    exact recorded timestamp signature only through ``SetFileTime``.  This is
    used to prove that a replacement is still detected by filesystem identity
    rather than by timestamps alone.
    """
    import ctypes
    import ctypes.wintypes as wt

    class FileTime(ctypes.Structure):
        _fields_ = [("low", wt.DWORD), ("high", wt.DWORD)]

    def filetime(ns: int) -> FileTime:
        value = ns // 100 + 116444736000000000
        return FileTime(value & 0xFFFFFFFF, value >> 32)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.CreateFileW(
        str(path), 0x40000000, 0x7, None, 3, 0x02000000, None)
    if handle in (-1, 0xFFFFFFFF):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        ok = kernel32.SetFileTime(
            handle,
            ctypes.byref(filetime(metadata.st_ctime_ns)),
            ctypes.byref(filetime(metadata.st_atime_ns)),
            ctypes.byref(filetime(metadata.st_mtime_ns)),
        )
        assert ok, ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(handle)


def _convert_empty_directory_to_junction_in_place(
        link: Path, target: Path) -> None:
    """Convert an existing empty directory into a junction in place (Windows).

    Unlike ``mklink /J`` this keeps the same directory inode and leaves
    ``st_mode``/``st_size``/``st_mtime_ns``/``st_ctime_ns`` unchanged; only
    the reparse attribute changes.  It proves the cache still rejects a
    directory that became a reparse point while its signature is identical.
    """
    import ctypes
    import ctypes.wintypes as wt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    substitute = ("\\??\\" + str(target)).encode("utf-16-le")
    printable = str(target).encode("utf-16-le")
    body = (
        (0).to_bytes(2, "little")
        + len(substitute).to_bytes(2, "little")
        + (len(substitute) + 2).to_bytes(2, "little")
        + len(printable).to_bytes(2, "little")
        + substitute + b"\0\0" + printable + b"\0\0"
    )
    buffer = (
        (0xA0000003).to_bytes(4, "little")
        + len(body).to_bytes(2, "little")
        + (0).to_bytes(2, "little")
        + body
    )
    raw = ctypes.create_string_buffer(buffer, len(buffer))
    handle = kernel32.CreateFileW(
        str(link), 0x40000000, 0x7, None, 3, 0x02000000, None)
    if handle in (-1, 0xFFFFFFFF):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        returned = wt.DWORD(0)
        ok = kernel32.DeviceIoControl(
            handle, 0x000900A4, raw, len(buffer), None, 0,
            ctypes.byref(returned), None)
        assert ok, ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(handle)


# --------------------------------------------- top-level git-dir junctions


@pytest.mark.parametrize(
    "entry", ["hooks", "info", "branches", "logs", "objects", "refs", "custom"])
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
        commands = _spy_git_commands(monkeypatch)
        with pytest.raises(git_store.GitStoreError):
            git_store.init_repository(git_dir, root)
        assert commands == [], "a rejected layout must not spawn Git"
        assert _files_state(outside) == outside_before
        assert sorted(item.name for item in outside.iterdir()) == ["keep.txt"]
        _assert_no_git_template_files(outside)
    finally:
        _unlink_directory_link(target)


@pytest.mark.parametrize("entry", ["hooks", "info", "objects", "refs"])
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
        commands = _spy_git_commands(monkeypatch)
        store = history.ProjectVersionStore("p1")
        with pytest.raises(git_store.GitStoreError):
            store.ensure_format()
        with pytest.raises(git_store.GitStoreError):
            store.save()
        assert commands == [], "a rejected layout must not spawn Git"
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


# ------------------------------------------- batched build_tree / layout cache


def _spy_git_commands(monkeypatch) -> list[list[str]]:
    """Record every Git subprocess command issued through history_git_store."""
    commands: list[list[str]] = []
    real_run = git_store.subprocess.run

    def spy(command, *args, **kwargs):
        commands.append(list(command))
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(git_store.subprocess, "run", spy)
    return commands


def _git_subcommands(commands: list[list[str]]) -> list[str]:
    names: list[str] = []
    for command in commands:
        try:
            names.append(command[command.index("--work-tree") + 2])
        except (ValueError, IndexError):
            names.append(command[0])
    return names


def _saved_git_store(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage, b"clip-v1", b"<html>scene-v1</html>")
    store = history.ProjectVersionStore("p1")
    saved = store.save()
    return store, saved, history._git_dir("p1"), history._project_root("p1")


def test_build_tree_batches_all_entries_into_one_update_index(
        tmp_path, monkeypatch):
    """A nested 80-entry tree is built with one update-index, not per path."""
    _store, _saved, git_dir, work_tree = _saved_git_store(tmp_path, monkeypatch)
    entries: dict[str, str] = {}
    for index in range(80):
        rel = f"library/bucket-{index % 7:02d}/nested/part-{index:03d}.bin"
        entries[rel] = git_store.write_blob(
            git_dir, work_tree, f"batched-blob-{index}".encode())

    commands = _spy_git_commands(monkeypatch)
    tree_id = git_store.build_tree(git_dir, work_tree, entries)
    subcommands = _git_subcommands(commands)

    assert subcommands.count("update-index") == 1
    assert subcommands.count("write-tree") == 1
    assert subcommands.count("ls-files") == 1
    assert len(commands) == 3
    assert subcommands.count("update-index") < len(entries)
    assert git_store.list_tree_files(git_dir, work_tree, tree_id) == entries
    assert not list(git_dir.glob(".build-*")), "a stale build index was left behind"


def test_build_tree_fails_closed_when_update_index_ignores_entries(
        tmp_path, monkeypatch):
    """Paths --index-info would silently drop make build_tree raise, not shrink."""
    _store, _saved, git_dir, work_tree = _saved_git_store(tmp_path, monkeypatch)
    blob = git_store.write_blob(git_dir, work_tree, b"batched-conflict")
    cases = [
        {"../escape.txt": blob},
        {"a": blob, "a/b": blob},
        {"a\x00b": blob},
        {"a\x00" + "100644 " + blob + "\t" + "evil": blob},
        {"/absolute.txt": blob},
        {"./dot-segment.txt": blob},
        {"double//slash.txt": blob},
        {".git/config": blob},
        {"bad-id.txt": "not-a-hex-object-id"},
        {"uppercase-id.txt": blob.upper()},
        {"missing-object.txt": "0" * 40},
        {"sha256-on-sha1.txt": "0" * 64},
        {"none-id.txt": None},
        {"int-id.txt": 123},
    ]
    if sys.platform == "win32":
        # Git for Windows rejects ':'/drive prefixes; on POSIX they are plain
        # relative file names and therefore valid tree paths.
        cases.append({"drive:/absolute.txt": blob})
    for bad_entries in cases:
        with pytest.raises(git_store.GitStoreError):
            git_store.build_tree(git_dir, work_tree, bad_entries)
        assert not list(git_dir.glob(".build-*")), "a stale build index was left behind"
    tree_id = git_store.build_tree(git_dir, work_tree, {"ok/entry.txt": blob})
    assert git_store.list_tree_files(git_dir, work_tree, tree_id) == {
        "ok/entry.txt": blob}


def test_build_tree_accepts_unicode_space_and_quote_paths(
        tmp_path, monkeypatch):
    """Valid project file names survive the NUL-delimited batch input."""
    _store, _saved, git_dir, work_tree = _saved_git_store(tmp_path, monkeypatch)
    blob = git_store.write_blob(git_dir, work_tree, b"special-path-blob")
    entries = {
        "fïlé-中文/项目 文件.html": blob,
        "dir with space/quote'file.bin": blob,
        "dollar$brackets[1].txt": blob,
    }
    tree_id = git_store.build_tree(git_dir, work_tree, entries)
    assert git_store.list_tree_files(git_dir, work_tree, tree_id) == entries


def test_build_tree_handles_one_thousand_entries_completely(
        tmp_path, monkeypatch):
    """A 1000-entry tree is built in three subprocesses and matches exactly."""
    _store, _saved, git_dir, work_tree = _saved_git_store(tmp_path, monkeypatch)
    source = tmp_path / "blob-source"
    source.mkdir()
    source_names: list[str] = []
    for index in range(1000):
        name = f"source-{index:04d}.bin"
        (source / name).write_bytes(f"payload-{index}".encode())
        source_names.append(name)
    hashed = git_store.run_git(
        git_dir, source, "hash-object", "-w", "--stdin-paths",
        stdin=("\n".join(source_names) + "\n").encode())
    blob_ids = hashed.stdout.decode().split()
    assert len(blob_ids) == 1000
    assert len(set(blob_ids)) == 1000
    entries = {
        f"bucket-{index % 10:02d}/nested/part-{index:04d}.bin": blob_ids[index]
        for index in range(1000)
    }
    with monkeypatch.context() as spy_context:
        commands = _spy_git_commands(spy_context)
        tree_id = git_store.build_tree(git_dir, work_tree, entries)
    subcommands = _git_subcommands(commands)
    assert subcommands.count("update-index") == 1
    assert subcommands.count("ls-files") == 1
    assert subcommands.count("write-tree") == 1
    assert len(commands) == 3
    listed = git_store.list_tree_files(git_dir, work_tree, tree_id)
    assert len(listed) == 1000
    assert listed == entries
    assert not list(git_dir.glob(".build-*")), "a stale build index was left behind"


@pytest.mark.parametrize("attack_after", ["update-index", "ls-files"])
def test_build_tree_rechecks_layout_before_each_git_subprocess(
        tmp_path, monkeypatch, attack_after):
    """A junction/symlink planted between build_tree's Git commands is rejected.

    The original objects directory is moved intact to an external directory and
    ``git_dir/objects`` is replaced by a junction (Windows) or directory symlink
    (POSIX) pointing at it.  Because the blobs remain reachable through the
    link, an unprotected ``write-tree`` would succeed and write the new tree
    object into the external directory; the test asserts the next Git command
    never starts and the external objects are byte-for-byte unchanged.
    """
    _store, _saved, git_dir, work_tree = _saved_git_store(tmp_path, monkeypatch)
    blob = git_store.write_blob(git_dir, work_tree, b"interprocess-attack-blob")
    entries = {
        "nested/first.bin": blob,
        "nested/second.bin": blob,
    }
    objects = git_dir / "objects"
    objects_before = _snapshot_tree(objects)
    outside_root = tmp_path / f"outside-interprocess-{attack_after}"
    outside_objects = outside_root / "objects"
    commands: list[list[str]] = []
    planted = {"done": False}
    real_run = git_store.subprocess.run

    def plant_junction() -> None:
        if planted["done"]:
            return
        planted["done"] = True
        outside_root.mkdir()
        objects.rename(outside_objects)
        _link_directory(objects, outside_objects)
        _assert_reparse_point(objects)

    def spy(command, *args, **kwargs):
        is_git = bool(command) and str(command[0]) == "git"
        if is_git:
            commands.append(list(command))
        result = real_run(command, *args, **kwargs)
        if is_git and _git_subcommands([list(command)]) == [attack_after]:
            plant_junction()
        return result

    try:
        with monkeypatch.context() as spy_context:
            spy_context.setattr(git_store.subprocess, "run", spy)
            with pytest.raises(git_store.GitStoreError):
                git_store.build_tree(git_dir, work_tree, entries)
        assert planted["done"] is True
        subcommands = _git_subcommands(commands)
        expected = (["update-index"] if attack_after == "update-index"
                    else ["update-index", "ls-files"])
        assert subcommands == expected
        assert "write-tree" not in subcommands
        assert _snapshot_tree(outside_objects) == objects_before
        assert not list(git_dir.glob(".build-*")), (
            "a stale build index was left behind")
    finally:
        try:
            link_metadata = objects.lstat()
        except FileNotFoundError:
            link_metadata = None
        if link_metadata is not None and _is_reparse(link_metadata):
            _unlink_directory_link(objects)
        if outside_objects.exists() and not objects.exists():
            outside_objects.rename(objects)
            try:
                outside_root.rmdir()
            except OSError:
                pass
    tree_id = git_store.build_tree(git_dir, work_tree, entries)
    assert git_store.list_tree_files(git_dir, work_tree, tree_id) == entries


def test_warm_layout_cache_skips_rescan_until_a_directory_changes(
        tmp_path, monkeypatch):
    """Unchanged commands reuse the validated layout; changes rescan only them."""
    _store, _saved, git_dir, work_tree = _saved_git_store(tmp_path, monkeypatch)
    git_store.list_refs(git_dir, work_tree)

    scans = {"count": 0}
    original_scan = git_store._validate_git_subtree

    def counting_scan(*args, **kwargs):
        scans["count"] += 1
        return original_scan(*args, **kwargs)

    monkeypatch.setattr(git_store, "_validate_git_subtree", counting_scan)

    # Directories created or changed by save() may need one rescan after
    # their timestamp tick closes; once settled, an unchanged store rescans
    # nothing at all.
    settled = False
    for _ in range(8):
        time.sleep(0.02)
        previous_scans = scans["count"]
        git_store.list_refs(git_dir, work_tree)
        if scans["count"] == previous_scans:
            settled = True
            break
    assert settled, "the warm layout cache never became reusable"
    assert scans["count"] == previous_scans
    git_store.list_refs(git_dir, work_tree)
    assert scans["count"] == previous_scans

    git_store.write_blob(git_dir, work_tree, b"layout-cache-warm-write")
    before = scans["count"]
    git_store.list_refs(git_dir, work_tree)
    changed_scans = scans["count"] - before
    assert 1 <= changed_scans <= 4
    # A directory created by the write can still be inside the timestamp tick
    # of its first validation; the racy-snapshot rule may rescan it once more
    # until a full clock tick has passed and its signature is trusted.
    for _ in range(4):
        time.sleep(0.02)
        previous_scans = scans["count"]
        git_store.list_refs(git_dir, work_tree)
        if scans["count"] == previous_scans:
            break
    warmed = scans["count"]
    git_store.list_refs(git_dir, work_tree)
    assert scans["count"] == warmed

    data, blob_id = b"layout-cache-fresh-fanout", None
    objects = git_dir / "objects"
    for index in range(1000):
        candidate = f"layout-cache-fresh-{index}".encode()
        candidate_id = hashlib.sha1(
            b"blob " + str(len(candidate)).encode("ascii") + b"\0" + candidate
        ).hexdigest()
        if not (objects / candidate_id[:2]).exists():
            data, blob_id = candidate, candidate_id
            break
    assert blob_id is not None
    fanout = objects / blob_id[:2]
    outside = _outside_with_sentinel(tmp_path, "outside-layout-cache-fanout")
    outside_before = _files_state(outside)
    _link_directory(fanout, outside)
    try:
        _assert_reparse_point(fanout)
        with pytest.raises(git_store.GitStoreError):
            git_store.write_blob(git_dir, work_tree, data)
        assert _files_state(outside) == outside_before
    finally:
        _unlink_directory_link(fanout)
    # A rejected validation drops the cache entry and recovers afterwards.
    assert git_store.write_blob(git_dir, work_tree, data) == blob_id


def test_layout_cache_rejects_junction_planted_at_a_cached_nested_namespace(
        tmp_path, monkeypatch):
    """A nested namespace cached earlier is revalidated after replacement."""
    _store, saved, git_dir, work_tree = _saved_git_store(tmp_path, monkeypatch)
    ref = "refs/heads/cache/namespace"
    git_store.update_ref(git_dir, work_tree, ref, saved["version_id"])
    assert git_store.read_ref(git_dir, work_tree, ref) == saved["version_id"]

    namespace = git_dir / "refs" / "heads" / "cache"
    real = namespace.with_name("cache-real")
    namespace.rename(real)
    outside = _outside_with_sentinel(tmp_path, "outside-layout-cache-refs")
    outside_before = _files_state(outside)
    _link_directory(namespace, outside)
    try:
        _assert_reparse_point(namespace)
        with pytest.raises(git_store.GitStoreError):
            git_store.read_ref(git_dir, work_tree, ref)
        with pytest.raises(git_store.GitStoreError):
            git_store.update_ref(
                git_dir, work_tree, "refs/heads/cache/other", saved["version_id"])
        assert _files_state(outside) == outside_before
        assert not (outside / "other").exists()
    finally:
        _unlink_directory_link(namespace)
        real.rename(namespace)
    assert git_store.read_ref(git_dir, work_tree, ref) == saved["version_id"]


def test_layout_cache_missing_recorded_directory_falls_back_to_full_scan(
        tmp_path, monkeypatch):
    """A vanished recorded directory forces a rescan that still catches links."""
    _store, _saved, git_dir, work_tree = _saved_git_store(tmp_path, monkeypatch)
    vanished = git_dir / "aaa-recorded-empty"
    vanished.mkdir()
    git_store.list_refs(git_dir, work_tree)
    vanished.rmdir()

    pack = git_dir / "objects" / "pack"
    real = pack.with_name("pack-real")
    pack.rename(real)
    outside = _outside_with_sentinel(tmp_path, "outside-layout-cache-fallback")
    outside_before = _files_state(outside)
    _link_directory(pack, outside)
    try:
        _assert_reparse_point(pack)
        with pytest.raises(git_store.GitStoreError):
            git_store.list_refs(git_dir, work_tree)
        assert _files_state(outside) == outside_before
        assert sorted(item.name for item in outside.iterdir()) == ["keep.txt"]
    finally:
        _unlink_directory_link(pack)
        real.rename(pack)
    assert git_store.list_refs(git_dir, work_tree) is not None


# ------------------------------------------- cache + NTFS replacement attacks


@pytest.mark.parametrize(
    ("relative", "write_call"),
    [
        ("refs/heads", "ref"),
        ("refs/tags", "ref"),
        ("refs", "ref"),
        ("objects/pack", "blob"),
        ("objects/info", "blob"),
        ("objects", "blob"),
        ("hooks", "blob"),
    ],
)
def test_cached_git_directory_replaced_by_junction_rejected_before_git(
        tmp_path, monkeypatch, relative, write_call):
    """A cached directory swapped for a junction fails closed before Git runs."""
    _store, saved, git_dir, work_tree = _saved_git_store(tmp_path, monkeypatch)
    git_store.list_refs(git_dir, work_tree)
    target = git_dir.joinpath(*relative.split("/"))
    real = target.with_name(target.name + "-real")
    assert target.is_dir() and not real.exists()
    outside = _outside_with_sentinel(
        tmp_path, "outside-replaced-" + relative.replace("/", "-"))
    outside_before = _snapshot_tree(outside)
    target.rename(real)
    _link_directory(target, outside)
    try:
        _assert_reparse_point(target)
        with monkeypatch.context() as spy_context:
            commands = _spy_git_commands(spy_context)
            with pytest.raises(git_store.GitStoreError):
                git_store.list_refs(git_dir, work_tree)
            if write_call == "ref":
                with pytest.raises(git_store.GitStoreError):
                    git_store.update_ref(
                        git_dir, work_tree, "refs/heads/escape",
                        saved["version_id"])
            else:
                with pytest.raises(git_store.GitStoreError):
                    git_store.write_blob(git_dir, work_tree, b"escape-replaced")
            assert commands == [], "a rejected layout must not spawn Git"
        assert _snapshot_tree(outside) == outside_before
    finally:
        _unlink_directory_link(target)
        real.rename(target)
    assert git_store.list_refs(git_dir, work_tree) is not None


def test_cached_fanout_new_junction_is_detected_before_git(
        tmp_path, monkeypatch):
    """A new junction planted inside a cached fan-out dir rejects the next write."""
    _store, _saved, git_dir, work_tree = _saved_git_store(tmp_path, monkeypatch)
    blob_id = git_store.write_blob(git_dir, work_tree, b"cached-fanout-child")
    fanout = git_dir / "objects" / blob_id[:2]
    assert fanout.is_dir()
    git_store.list_refs(git_dir, work_tree)
    outside = _outside_with_sentinel(tmp_path, "outside-fanout-child")
    outside_before = _snapshot_tree(outside)
    injected = fanout / "injected"
    _link_directory(injected, outside)
    try:
        _assert_reparse_point(injected)
        with monkeypatch.context() as spy_context:
            commands = _spy_git_commands(spy_context)
            with pytest.raises(git_store.GitStoreError):
                git_store.write_blob(git_dir, work_tree, b"after-junction")
            assert commands == [], "a rejected layout must not spawn Git"
        assert _snapshot_tree(outside) == outside_before
    finally:
        _unlink_directory_link(injected)
    recovered = git_store.write_blob(git_dir, work_tree, b"after-removal")
    assert git_store.read_blob(git_dir, work_tree, recovered) == b"after-removal"


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="NTFS in-place reparse conversion is Windows-only")
def test_cached_directory_converted_in_place_to_junction_is_rejected(
        tmp_path, monkeypatch):
    """A directory turned into a junction in place keeps its signature but is rejected."""
    _store, saved, git_dir, work_tree = _saved_git_store(tmp_path, monkeypatch)
    tags = git_dir / "refs" / "tags"
    tags.mkdir(exist_ok=True)
    assert not any(tags.iterdir())
    git_store.list_refs(git_dir, work_tree)
    before = tags.lstat()
    outside = _outside_with_sentinel(tmp_path, "outside-inplace")
    outside_before = _snapshot_tree(outside)
    _convert_empty_directory_to_junction_in_place(tags, outside)
    try:
        after = tags.lstat()
        _assert_reparse_point(tags)
        assert (after.st_mode, after.st_size, after.st_mtime_ns,
                after.st_ctime_ns, after.st_ino) == (
            before.st_mode, before.st_size, before.st_mtime_ns,
            before.st_ctime_ns, before.st_ino)
        with monkeypatch.context() as spy_context:
            commands = _spy_git_commands(spy_context)
            with pytest.raises(git_store.GitStoreError):
                git_store.update_ref(
                    git_dir, work_tree, "refs/tags/v1", saved["version_id"])
            assert commands == [], "a rejected layout must not spawn Git"
        assert _snapshot_tree(outside) == outside_before
    finally:
        os.rmdir(tags)
    tags.mkdir()
    git_store.update_ref(git_dir, work_tree, "refs/tags/v1", saved["version_id"])
    assert git_store.read_ref(git_dir, work_tree, "refs/tags/v1") == saved["version_id"]


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="NTFS timestamp and junction semantics are Windows-only")
def test_layout_cache_rejects_replaced_cached_directory_with_copied_timestamps(
        tmp_path, monkeypatch):
    """Replacing a cached directory and copying its timestamps must still fail closed."""
    _store, saved, git_dir, work_tree = _saved_git_store(tmp_path, monkeypatch)
    git_store.list_refs(git_dir, work_tree)
    tags = git_dir / "refs" / "tags"
    original = tags.lstat()
    outside = _outside_with_sentinel(tmp_path, "outside-copied-times")
    outside_before = _snapshot_tree(outside)
    backup = tmp_path / "tags-original"
    tags.rename(backup)
    assert not any(backup.iterdir())
    tags.mkdir()
    injected = tags / "injected"
    _link_directory(injected, outside)
    _set_windows_directory_times(tags, original)
    forged = tags.lstat()
    assert (forged.st_mode, forged.st_size, forged.st_mtime_ns,
            forged.st_ctime_ns) == (
        original.st_mode, original.st_size, original.st_mtime_ns,
        original.st_ctime_ns)
    assert forged.st_ino != original.st_ino
    try:
        _assert_reparse_point(injected)
        with monkeypatch.context() as spy_context:
            commands = _spy_git_commands(spy_context)
            with pytest.raises(git_store.GitStoreError):
                git_store.update_ref(
                    git_dir, work_tree, "refs/tags/injected/pwn",
                    saved["version_id"])
            assert commands == [], "a rejected layout must not spawn Git"
        assert _snapshot_tree(outside) == outside_before
        assert not (outside / "pwn").exists()
    finally:
        _unlink_directory_link(injected)
        shutil.rmtree(tags)
        backup.rename(tags)
    assert git_store.list_refs(git_dir, work_tree) is not None


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="NTFS directory timestamp semantics are Windows-only")
def test_layout_cache_rescans_directory_modified_within_same_timestamp_tick(
        tmp_path, monkeypatch):
    """A modification that lands in the scan's timestamp tick must still be caught."""
    _store, saved, git_dir, work_tree = _saved_git_store(tmp_path, monkeypatch)
    heads = git_dir / "refs" / "heads"
    recorded = heads.lstat()
    frozen_ns = recorded.st_mtime_ns + 1_000_000
    monkeypatch.setattr(git_store, "_now_ns", lambda: frozen_ns, raising=False)
    git_store.list_refs(git_dir, work_tree)
    outside = _outside_with_sentinel(tmp_path, "outside-same-tick")
    outside_before = _snapshot_tree(outside)
    injected = heads / "racy"
    _link_directory(injected, outside)
    # Recreating the junction moves the directory mtime; restoring it simulates
    # a child added while the clock was still in the recorded tick.
    os.utime(heads, ns=(recorded.st_atime_ns, recorded.st_mtime_ns))
    current = heads.lstat()
    assert (current.st_mode, current.st_size, current.st_mtime_ns,
            current.st_ctime_ns, current.st_ino) == (
        recorded.st_mode, recorded.st_size, recorded.st_mtime_ns,
        recorded.st_ctime_ns, recorded.st_ino)
    monkeypatch.setattr(
        git_store, "_now_ns", lambda: frozen_ns + 100_000_000, raising=False)
    try:
        _assert_reparse_point(injected)
        with monkeypatch.context() as spy_context:
            commands = _spy_git_commands(spy_context)
            with pytest.raises(git_store.GitStoreError):
                git_store.update_ref(
                    git_dir, work_tree, "refs/heads/racy/pwn",
                    saved["version_id"])
            assert commands == [], "a rejected layout must not spawn Git"
        assert _snapshot_tree(outside) == outside_before
    finally:
        _unlink_directory_link(injected)
    assert git_store.list_refs(git_dir, work_tree) is not None


def test_concurrent_history_git_calls_and_junction_rejection(
        tmp_path, monkeypatch):
    """Threads share the layout cache safely and all reject a planted junction."""
    _store, saved, git_dir, work_tree = _saved_git_store(tmp_path, monkeypatch)
    git_store.list_refs(git_dir, work_tree)
    errors: list[BaseException] = []
    written: list[tuple[bytes, str]] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        try:
            for step in range(3):
                refs = git_store.list_refs(git_dir, work_tree)
                assert saved["version_id"] in refs.values()
                data = f"concurrent-{index}-{step}".encode()
                blob_id = git_store.write_blob(git_dir, work_tree, data)
                with lock:
                    written.append((data, blob_id))
        except BaseException as exc:  # noqa: BLE001 - collected for assertion
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(written) == 18
    assert len({blob_id for _, blob_id in written}) == 18
    for data, blob_id in written:
        assert git_store.read_blob(git_dir, work_tree, blob_id) == data

    heads = git_dir / "refs" / "heads"
    backup = tmp_path / "heads-concurrent-real"
    heads.rename(backup)
    outside = _outside_with_sentinel(tmp_path, "outside-concurrent")
    outside_before = _snapshot_tree(outside)
    _link_directory(heads, outside)
    rejected: list[BaseException] = []
    barrier = threading.Barrier(6)
    try:
        _assert_reparse_point(heads)
        with monkeypatch.context() as spy_context:
            commands = _spy_git_commands(spy_context)

            def reject_worker(index: int) -> None:
                barrier.wait()
                try:
                    git_store.list_refs(git_dir, work_tree)
                except git_store.GitStoreError as exc:
                    with lock:
                        rejected.append(exc)
                try:
                    git_store.update_ref(
                        git_dir, work_tree, f"refs/heads/escape-{index}",
                        saved["version_id"])
                except git_store.GitStoreError as exc:
                    with lock:
                        rejected.append(exc)

            blockers = [
                threading.Thread(target=reject_worker, args=(i,))
                for i in range(6)
            ]
            for thread in blockers:
                thread.start()
            for thread in blockers:
                thread.join()
            assert commands == [], "a rejected layout must not spawn Git"
        assert len(rejected) == 12
        assert _snapshot_tree(outside) == outside_before
    finally:
        _unlink_directory_link(heads)
        backup.rename(heads)
    assert git_store.list_refs(git_dir, work_tree) is not None
