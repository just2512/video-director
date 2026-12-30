"""Source-snapshot validation: Film CLI migration archives and render snapshots."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from video_director import config
from video_director import film_document as fd
from video_director.__main__ import _validate_migration_source_snapshot


def _write_archive(project_id: str, snapshot: dict) -> tuple[object, str]:
    root = config.project_dir(project_id)
    root.mkdir(parents=True, exist_ok=True)
    archive = root / "migration" / "source-composition.json"
    archive.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    # write_bytes 保持 LF：Windows write_text 转 CRLF 会让文件哈希 ≠ text 哈希
    archive.write_bytes(text.encode("utf-8"))
    manifest = {
        "format": "video-director-film-migration/1",
        "source_snapshot_path": "migration/source-composition.json",
        "source_snapshot_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }
    (root / fd.MIGRATION_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    return archive, text


def test_film_validate_accepts_intact_source_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(tmp_path / "composer"))
    project_id = "snapshot-cli-valid"
    snapshot = {"project": {"width": 320, "height": 180}, "variants": [{"id": "alt"}]}
    _write_archive(project_id, snapshot)

    checked, issues = _validate_migration_source_snapshot(project_id)
    assert checked is True
    assert issues == []


def test_film_validate_reports_modified_source_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(tmp_path / "composer"))
    project_id = "snapshot-cli-tampered"
    archive, _ = _write_archive(project_id, {"project": {"width": 320, "height": 180}})
    archive.write_text('{"project":{"width":1,"height":1}}', encoding="utf-8")

    checked, issues = _validate_migration_source_snapshot(project_id)
    assert checked is False
    assert issues[0]["code"] == "SOURCE_SNAPSHOT_DIGEST_MISMATCH"


def test_film_validate_rejects_source_snapshot_path_traversal(tmp_path, monkeypatch):
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(tmp_path / "composer"))
    project_id = "snapshot-cli-path"
    root = config.project_dir(project_id)
    root.mkdir(parents=True, exist_ok=True)
    (root / fd.MIGRATION_NAME).write_text(json.dumps({
        "source_snapshot_path": "../outside.json",
        "source_snapshot_sha256": "0" * 64,
    }), encoding="utf-8")

    checked, issues = _validate_migration_source_snapshot(project_id)
    assert checked is False
    assert issues[0]["code"] == "INVALID_SOURCE_SNAPSHOT_PATH"


# ---------------------------------------------------------------------------
# SceneResourceSnapshot: root-resolution reuse and per-resource path security
# ---------------------------------------------------------------------------


def _write_project_file(root: Path, rel: str, data: bytes) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _make_directory_link(link: Path, target: Path) -> str | None:
    """Create a real Windows junction (or POSIX directory symlink)."""
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True, check=False,
        )
        if result.returncode == 0:
            return "junction"
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        return None
    return "symlink"


def _remove_directory_link(link: Path) -> None:
    if link.is_symlink():
        try:
            os.unlink(link)
        except OSError:
            pass
        return
    try:
        os.rmdir(link)
    except OSError:
        pass


def _directory_links_available(tmp_path: Path) -> bool:
    target = tmp_path / "link-probe-target"
    target.mkdir()
    link = tmp_path / "link-probe"
    mechanism = _make_directory_link(link, target)
    if mechanism is not None:
        _remove_directory_link(link)
    shutil.rmtree(target, ignore_errors=True)
    return mechanism is not None


def test_resource_snapshot_resolves_roots_once_and_validates_every_resource(
        tmp_path, monkeypatch):
    from video_director.film_resource_snapshot import SceneResourceSnapshot

    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "snapshot-root-reuse"
    root = storage / project_id
    images = [f"img/i{index:02d}.png" for index in range(6)]
    for index, rel in enumerate(images):
        _write_project_file(root, rel, f"image-{index}".encode() * 16)
    _write_project_file(root, "film.html", (
        "<html><body>" + "".join(f'<img src="{rel}">' for rel in images)
        + "</body></html>").encode())
    shared = _write_project_file(storage / "assets" / "local", "shared.png", b"shared-library")
    audio = _write_project_file(storage / "audio_library" / "bgm", "music.bin", b"audio-library")

    calls: dict[str, int] = {}

    def count_calls(target, name):
        original = getattr(target, name)

        def wrapper(*args, **kwargs):
            calls[name] = calls.get(name, 0) + 1
            return original(*args, **kwargs)

        monkeypatch.setattr(target, name, wrapper)

    for target, name in (
        (fd, "media_path_for_src"),
        (fd, "_allowed_media_roots"),
        (Path, "resolve"),
        (Path, "is_symlink"),
        (Path, "is_file"),
        (os, "fstat"),
    ):
        count_calls(target, name)

    sources = [root / "film.html", *(root / rel for rel in images), shared, audio]
    before_stats = {path: (path.stat().st_size, path.stat().st_mtime_ns) for path in sources}
    before_hashes = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in sources}

    snapshot = SceneResourceSnapshot(project_id, tmp_path / "snapshot").build(
        ["film.html", "../assets/local/shared.png", "../audio_library/bgm/music.bin"])

    expected_keys = {
        "film.html", *images, "../assets/local/shared.png", "../audio_library/bgm/music.bin",
    }
    assert set(snapshot.entries) == expected_keys
    # Root resolution is reused for the whole snapshot; the full per-resource
    # media_path_for_src resolution is never repeated.
    assert calls.get("media_path_for_src", 0) == 0
    assert calls["_allowed_media_roots"] == 1
    # 5 root resolutions inside _allowed_media_roots + 1 candidate resolution per resource.
    assert calls["resolve"] == 5 + len(expected_keys)
    # Every resource still runs the regular-file/reparse and before/after identity checks.
    assert calls["is_symlink"] == len(expected_keys)
    assert calls["is_file"] == 2 * len(expected_keys)
    assert calls["fstat"] == 2 * len(expected_keys)

    for key in expected_keys:
        source_path = fd.media_path_for_src(project_id, key)
        payload = source_path.read_bytes()
        copied = snapshot.path_for(key)
        record = snapshot.sources[key]
        assert record["path"] == str(source_path)
        assert copied is not None and copied.read_bytes() == payload
        assert record["size_bytes"] == len(payload)
        assert record["sha256"] == hashlib.sha256(payload).hexdigest()

    report = snapshot.report()
    assert report["resource_count"] == len(expected_keys)
    assert report["bytes_copied"] == sum(path.stat().st_size for path in sources)
    snapshot.validate_sources()

    # Read-only source contract: sources keep their content and metadata.
    assert {path: (path.stat().st_size, path.stat().st_mtime_ns) for path in sources} == before_stats
    assert {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in sources} == before_hashes


def test_resource_snapshot_media_resolution_matches_media_path_for_src_and_fails_closed(
        tmp_path, monkeypatch):
    from video_director.film_resource_references import source_key
    from video_director.film_resource_snapshot import (
        ResourceSnapshotError,
        SceneResourceSnapshot,
    )

    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "snapshot-path-parity"
    root = storage / project_id
    _write_project_file(root, "img/ok.png", b"ok-image")
    _write_project_file(root, "img/my photo.png", b"space-image")
    _write_project_file(root, "img/folder/nested.png", b"nested-image")
    _write_project_file(storage / "assets" / "local", "shared.png", b"shared-library")
    _write_project_file(storage / "audio_library" / "bgm", "music.bin", b"audio-library")
    _write_project_file(storage / "other-project", "secret.txt", b"other-project-secret")
    _write_project_file(storage, "outside-composer.png", b"outside-composer")

    snapshot = SceneResourceSnapshot(project_id, tmp_path / "snapshot")
    cases = [
        "img/ok.png",
        "img/my%20photo.png",
        "img/folder/nested.png",
        "../assets/local/shared.png",
        "../audio_library/bgm/music.bin",
        "img/missing.png",
        "img/folder",
        "../other-project/secret.txt",
        "../outside-composer.png",
        r"img\ok.png",
        "/absolute/ok.png",
        "C:/Windows/win.ini",
        "file:///etc/passwd",
        "//server/share/ok.png",
        "%2e%2e/other-project/secret.txt",
    ]
    codes: dict[str, str] = {}
    rejected: list[str] = []
    for raw in cases:
        key = source_key(raw)
        assert key
        try:
            expected_path, expected_error = fd.media_path_for_src(project_id, key), None
        except fd.FilmError as exc:
            expected_path, expected_error = None, (exc.code, exc.status, str(exc))
        try:
            resolved_path, resolved_error = snapshot._resolve_media_source(key), None
        except fd.FilmError as exc:
            resolved_path, resolved_error = None, (exc.code, exc.status, str(exc))
        assert resolved_error == expected_error, raw
        assert resolved_path == expected_path, raw
        codes[raw] = expected_error[0] if expected_error else "OK"
        if expected_error is not None:
            rejected.append(key)

    assert codes["img/ok.png"] == "OK"
    assert codes["img/my%20photo.png"] == "OK"
    assert codes["img/folder/nested.png"] == "OK"
    assert codes["../assets/local/shared.png"] == "OK"
    assert codes["../audio_library/bgm/music.bin"] == "OK"
    assert codes["img/missing.png"] == "MEDIA_NOT_FOUND"
    assert codes["img/folder"] == "MEDIA_NOT_FOUND"
    assert codes["../other-project/secret.txt"] == "MEDIA_PATH_OUTSIDE_ALLOWED_ROOTS"
    assert codes["../outside-composer.png"] == "MEDIA_PATH_OUTSIDE_ALLOWED_ROOTS"
    assert codes[r"img\ok.png"] == "INVALID_MEDIA_PATH"
    assert codes["/absolute/ok.png"] == "INVALID_MEDIA_PATH"
    assert codes["C:/Windows/win.ini"] == "INVALID_MEDIA_PATH"
    assert codes["file:///etc/passwd"] == "INVALID_MEDIA_PATH"
    assert codes["//server/share/ok.png"] == "INVALID_MEDIA_PATH"
    assert codes["%2e%2e/other-project/secret.txt"] != "OK"

    for index, key in enumerate(rejected):
        with pytest.raises(ResourceSnapshotError) as info:
            SceneResourceSnapshot(project_id, tmp_path / f"rejected-{index}").build([key])
        assert str(info.value).startswith("resource unavailable: ")


def test_resource_snapshot_rejects_junction_escaping_allowed_roots(tmp_path, monkeypatch):
    from video_director.film_resource_snapshot import (
        ResourceSnapshotError,
        SceneResourceSnapshot,
    )

    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "snapshot-junction-escape"
    root = storage / project_id
    _write_project_file(root, "film.html", (
        b"<html><body><img src='img/linked/secret.png'></body></html>"))
    (root / "img").mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    _write_project_file(outside, "secret.png", b"outside-secret")
    link = root / "img" / "linked"
    mechanism = _make_directory_link(link, outside)
    if mechanism is None:
        pytest.skip("directory junction/symlink creation is unavailable on this host")
    if os.name == "nt":
        assert mechanism == "junction"
    try:
        with pytest.raises(fd.FilmError) as baseline:
            fd.media_path_for_src(project_id, "img/linked/secret.png")
        assert baseline.value.code == "MEDIA_PATH_OUTSIDE_ALLOWED_ROOTS"
        snapshot = SceneResourceSnapshot(project_id, tmp_path / "snapshot")
        with pytest.raises(ResourceSnapshotError) as info:
            snapshot.build(["film.html"])
        assert str(info.value) == "resource unavailable: img/linked/secret.png"
        assert set(snapshot.entries) == {"film.html"}
        assert "img/linked/secret.png" not in snapshot.sources
    finally:
        _remove_directory_link(link)
    assert mechanism in {"junction", "symlink"}


def test_resource_snapshot_revalidates_later_resource_paths_after_root_reuse(
        tmp_path, monkeypatch):
    from video_director.film_resource_snapshot import (
        ResourceSnapshotError,
        SceneResourceSnapshot,
    )

    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "snapshot-late-swap"
    root = storage / project_id
    _write_project_file(root, "img/first.png", b"first-image")
    second_dir = root / "frames" / "second"
    _write_project_file(second_dir, "x.png", b"second-image")
    outside = tmp_path / "outside"
    _write_project_file(outside, "x.png", b"outside-x")
    if not _directory_links_available(tmp_path):
        pytest.skip("directory junction/symlink creation is unavailable on this host")

    original_fsync = os.fsync
    swapped = {"done": False}

    def swap_second_after_first_copy(fd_number):
        original_fsync(fd_number)
        if swapped["done"]:
            return
        swapped["done"] = True
        shutil.rmtree(second_dir)
        assert _make_directory_link(second_dir, outside) is not None

    monkeypatch.setattr(os, "fsync", swap_second_after_first_copy)
    snapshot = SceneResourceSnapshot(project_id, tmp_path / "snapshot")
    try:
        with pytest.raises(ResourceSnapshotError) as info:
            snapshot.build(["img/first.png", "frames/second/x.png"])
    finally:
        _remove_directory_link(second_dir)
    assert swapped["done"] is True
    assert str(info.value) == "resource unavailable: frames/second/x.png"
    assert set(snapshot.entries) == {"img/first.png"}
    assert "frames/second/x.png" not in snapshot.sources


def test_resource_snapshot_detects_source_replaced_during_copy_after_root_reuse(
        tmp_path, monkeypatch):
    from video_director.film_resource_snapshot import (
        ResourceSnapshotError,
        SceneResourceSnapshot,
    )

    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "snapshot-replace-mid-copy"
    root = storage / project_id
    source = _write_project_file(root, "img/a.png", b"A" * 4096)
    original_fsync = os.fsync
    replaced = {"done": False}

    def replace_after_read(fd_number):
        original_fsync(fd_number)
        if replaced["done"]:
            return
        replaced["done"] = True
        with source.open("r+b") as handle:
            handle.seek(0)
            handle.write(b"C" * 8192)
            handle.flush()

    monkeypatch.setattr(os, "fsync", replace_after_read)
    snapshot_root = tmp_path / "snapshot"
    snapshot = SceneResourceSnapshot(project_id, snapshot_root)
    with pytest.raises(ResourceSnapshotError) as info:
        snapshot.build(["img/a.png"])
    assert replaced["done"] is True
    assert str(info.value) == "resource changed while snapshotting: img/a.png"
    assert snapshot.entries == {}
    assert snapshot.sources == {}
    assert list(snapshot_root.iterdir()) == []


def test_resource_snapshot_rejects_symlink_escaping_allowed_roots(tmp_path, monkeypatch):
    from video_director.film_resource_snapshot import (
        ResourceSnapshotError,
        SceneResourceSnapshot,
    )

    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "snapshot-symlink-escape"
    root = storage / project_id
    (root / "img").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside_file = _write_project_file(outside, "secret.png", b"outside-secret")
    link = root / "img" / "linked.png"
    try:
        os.symlink(outside_file, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"file symlink creation is unavailable on this host: {exc}")
    snapshot = SceneResourceSnapshot(project_id, tmp_path / "snapshot")
    with pytest.raises(ResourceSnapshotError) as info:
        snapshot.build(["img/linked.png"])
    assert str(info.value) == "resource unavailable: img/linked.png"
    assert snapshot.entries == {}


def test_resource_snapshot_rejects_project_junction_outside_storage(tmp_path, monkeypatch):
    from video_director.film_resource_snapshot import (
        ResourceSnapshotError,
        SceneResourceSnapshot,
    )

    storage = tmp_path / "composer"
    storage.mkdir(parents=True)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "snapshot-project-junction"
    outside = tmp_path / "outside-project"
    _write_project_file(outside, "film.html", b"<html><body></body></html>")
    project_link = storage / project_id
    mechanism = _make_directory_link(project_link, outside)
    if mechanism is None:
        pytest.skip("directory junction/symlink creation is unavailable on this host")
    if os.name == "nt":
        assert mechanism == "junction"
    try:
        with pytest.raises(fd.FilmError) as baseline:
            fd.media_path_for_src(project_id, "film.html")
        assert baseline.value.code == "PROJECT_PATH_OUTSIDE_STORAGE"
        snapshot = SceneResourceSnapshot(project_id, tmp_path / "snapshot")
        with pytest.raises(ResourceSnapshotError) as info:
            snapshot.build(["film.html"])
        assert str(info.value) == "resource unavailable: film.html"
        assert snapshot.entries == {}
    finally:
        _remove_directory_link(project_link)
