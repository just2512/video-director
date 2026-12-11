"""Atomic publication failure contracts for the local shot-index cache."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from video_director import shot_index

def _symlink_or_skip(link: Path, target: Path, **kwargs) -> None:
    """Create a test symlink or skip when the Windows account lacks privilege."""
    try:
        link.symlink_to(target, **kwargs)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")



@pytest.mark.parametrize("existing_cache", [False, True])
def test_cache_publish_failure_preserves_previous_entry_and_cleans_temp(
    monkeypatch, tmp_path, existing_cache,
):
    index_path = tmp_path / "shot-index" / "index.json"
    index_path.parent.mkdir(parents=True)
    previous_bytes = b'{"previous": true}\n'
    if existing_cache:
        index_path.write_bytes(previous_bytes)

    observed = {}

    def fail_replace(source, destination):
        source_path = Path(source)
        destination_path = Path(destination)
        observed["source"] = source_path
        observed["destination"] = destination_path
        assert source_path.parent == destination_path.parent
        assert source_path.is_file()
        assert source_path.read_text(encoding="utf-8")
        raise PermissionError("simulated atomic publish failure")

    monkeypatch.setattr(shot_index.os, "replace", fail_replace)

    with pytest.raises(PermissionError, match="simulated atomic publish failure"):
        shot_index._write_cache(index_path, {"schema_version": 2, "value": "new"})

    assert observed["destination"] == index_path
    assert observed["source"].parent == index_path.parent
    assert not observed["source"].exists()
    assert list(index_path.parent.glob(f".{index_path.stem}-*.tmp")) == []
    if existing_cache:
        assert index_path.read_bytes() == previous_bytes
    else:
        assert not index_path.exists()


def test_cache_publisher_rejects_redirected_parent_before_writing(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    redirected = tmp_path / "cache"
    try:
        redirected.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"directory symlink creation is unavailable: {exc}")

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index._write_cache(
            redirected / "index.json", {"schema_version": 2, "value": "new"}
        )

    assert exc.value.code == "CACHE_PATH_UNSAFE"
    assert list(outside.iterdir()) == []


def test_cache_publisher_rechecks_leaf_before_atomic_replace(monkeypatch, tmp_path):
    index_path = tmp_path / "shot-index" / "index.json"
    index_path.parent.mkdir(parents=True)
    external = tmp_path / "external.json"
    external.write_bytes(b'{"external": true}\\n')
    original = external.read_bytes()
    real_fsync = shot_index.os.fsync

    def redirect_leaf_during_temp_write(fd):
        _symlink_or_skip(index_path, external)
        return real_fsync(fd)

    monkeypatch.setattr(shot_index.os, "fsync", redirect_leaf_during_temp_write)

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index._write_cache(
            index_path, {"schema_version": 2, "value": "new"}
        )

    assert exc.value.code == "CACHE_PATH_UNSAFE"
    assert external.read_bytes() == original
    assert index_path.is_symlink()
    assert list(index_path.parent.glob(f".{index_path.stem}-*.tmp")) == []


def test_keyframe_publisher_rejects_redirected_parent_before_ffmpeg(
    monkeypatch, tmp_path
):
    outside = tmp_path / "outside"
    outside.mkdir()
    redirected = tmp_path / "frames"
    try:
        redirected.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"directory symlink creation is unavailable: {exc}")

    called = []
    monkeypatch.setattr(
        shot_index,
        "_run",
        lambda command, **_kwargs: called.append(command),
    )

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index._extract_keyframe(
            tmp_path / "source.mp4", "ffmpeg", 1.0, 640,
            redirected / "shot-00000.jpg",
        )

    assert exc.value.code == "CACHE_PATH_UNSAFE"
    assert called == []
    assert list(outside.iterdir()) == []


def test_keyframe_publisher_rechecks_destination_before_replace(
    monkeypatch, tmp_path
):
    frame_dir = tmp_path / "frames"
    frame_dir.mkdir()
    destination = frame_dir / "shot-00000.jpg"
    external = tmp_path / "external.jpg"
    external.write_bytes(b"external-original")
    original = external.read_bytes()

    def return_pipe_then_redirect(command, **kwargs):
        assert command[-1] == "pipe:1"
        assert kwargs.get("text") is False
        _symlink_or_skip(destination, external)
        return type(
            "Completed", (), {
                "returncode": 0, "stderr": b"", "stdout": b"generated-frame"
            }
        )()

    monkeypatch.setattr(shot_index, "_run", return_pipe_then_redirect)

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index._extract_keyframe(
            tmp_path / "source.mp4", "ffmpeg", 1.0, 640, destination
        )

    assert exc.value.code == "CACHE_PATH_UNSAFE"
    assert destination.is_symlink()
    assert external.read_bytes() == original
    assert list(frame_dir.glob("*.tmp.jpg")) == []



def test_keyframe_publisher_rejects_parent_redirect_during_ffmpeg(
    monkeypatch, tmp_path
):
    frame_dir = tmp_path / "frames"
    frame_dir.mkdir()
    moved_frame_dir = tmp_path / "moved-frames"
    outside = tmp_path / "outside"
    outside.mkdir()
    destination = frame_dir / "shot-00000.jpg"

    def redirect_parent_during_extraction(command, **kwargs):
        assert command[-1] == "pipe:1"
        assert kwargs.get("text") is False
        frame_dir.rename(moved_frame_dir)
        try:
            frame_dir.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"directory symlink creation is unavailable: {exc}")
        return type(
            "Completed", (), {
                "returncode": 0, "stderr": b"", "stdout": b"generated-frame"
            }
        )()

    monkeypatch.setattr(shot_index, "_run", redirect_parent_during_extraction)

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index._extract_keyframe(
            tmp_path / "source.mp4", "ffmpeg", 1.0, 640, destination
        )

    assert exc.value.code == "CACHE_PATH_UNSAFE"
    assert list(outside.iterdir()) == []
    assert not (outside / destination.name).exists()


def test_read_cache_rejects_descriptor_not_matching_validated_index(
    monkeypatch, tmp_path
):
    index_path = tmp_path / "index.json"
    index_path.write_text('{"schema_version": 2}', encoding="utf-8")
    external_path = tmp_path / "external.json"
    external_path.write_text('{"schema_version": 2}', encoding="utf-8")

    real_open = shot_index.os.open

    def open_external(_path, flags, *args, **kwargs):
        return real_open(str(external_path), flags, *args, **kwargs)

    monkeypatch.setattr(shot_index.os, "open", open_external)

    assert shot_index._read_cache(
        index_path, tmp_path, "a" * 64, "b" * 64
    ) is None


def test_read_cache_rejects_descriptor_not_matching_validated_keyframe(
    monkeypatch, tmp_path
):
    import hashlib
    import json
    import os

    frame_dir = tmp_path / "frames"
    frame_dir.mkdir()
    frame_path = frame_dir / "shot-00000.jpg"
    frame_path.write_bytes(b"validated frame bytes")
    external_path = tmp_path / "external-frame.jpg"
    external_path.write_bytes(b"external frame bytes")

    asset_sha256 = "a" * 64
    cache_key = "b" * 64
    index_path = tmp_path / "index.json"
    index_path.write_text(json.dumps({
        "schema_version": shot_index.CACHE_SCHEMA_VERSION,
        "algorithm_version": shot_index.ALGORITHM_VERSION,
        "asset_sha256": asset_sha256,
        "cache_key": cache_key,
        "duration": 1.0,
        "shots": [{
            "index": 0,
            "start": 0.0,
            "end": 1.0,
            "keyframe_timestamp": 0.5,
            "keyframe_file": frame_path.name,
            "keyframe_sha256": hashlib.sha256(frame_path.read_bytes()).hexdigest(),
        }],
    }), encoding="utf-8")

    real_open = os.open
    def open_external_for_frame(path, flags, *args, **kwargs):
        if os.fspath(path) == os.fspath(frame_path):
            return real_open(os.fspath(external_path), flags, *args, **kwargs)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(shot_index.os, "open", open_external_for_frame)

    assert shot_index._read_cache(
        index_path, frame_dir, asset_sha256, cache_key
    ) is None




def test_cache_publisher_rejects_regular_temp_replacement_during_write(
    monkeypatch, tmp_path,
):
    index_path = tmp_path / "shot-index" / "index.json"
    index_path.parent.mkdir(parents=True)
    previous_bytes = b'{"previous": true}\\n'
    index_path.write_bytes(previous_bytes)
    real_fsync = shot_index.os.fsync
    real_lstat = Path.lstat
    replacement = tmp_path / "regular-replacement.json"
    temporary_path = None
    replacement_is_current = False

    def report_replacement_for_temp(path):
        if replacement_is_current and path == temporary_path:
            # Model the namespace path resolving to a different ordinary file.
            # This is deterministic on both POSIX and Windows while the original
            # descriptor remains open.
            return real_lstat(replacement)
        return real_lstat(path)

    def replace_temp_path(descriptor):
        nonlocal temporary_path, replacement_is_current
        temporary_files = list(index_path.parent.glob(f".{index_path.stem}-*.tmp"))
        assert len(temporary_files) == 1
        temporary_path = temporary_files[0]
        replacement.write_text('{"replaced": true}', encoding="utf-8")
        replacement_is_current = True
        return real_fsync(descriptor)

    monkeypatch.setattr(Path, "lstat", report_replacement_for_temp)
    monkeypatch.setattr(shot_index.os, "fsync", replace_temp_path)

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index._write_cache(index_path, {"schema_version": 3, "value": "new"})

    assert exc.value.code == "CACHE_PATH_UNSAFE"
    assert index_path.read_bytes() == previous_bytes
    assert temporary_path is not None and not temporary_path.exists()
    assert replacement.is_file()
    assert list(index_path.parent.glob(f".{index_path.stem}-*.tmp")) == []
    replacement.unlink()


def test_keyframe_publisher_rejects_regular_temp_replacement_during_write(
    monkeypatch, tmp_path,
):
    frame_dir = tmp_path / "frames"
    frame_dir.mkdir()
    destination = frame_dir / "shot-00000.jpg"
    real_fsync = shot_index.os.fsync
    real_lstat = Path.lstat
    replacement = tmp_path / "replacement-frame.bin"
    temporary_path = None
    replacement_is_current = False

    def return_encoded_frame(*_args, **_kwargs):
        return SimpleNamespace(
            returncode=0, stderr=b"", stdout=b"generated-frame",
        )

    def report_replacement_for_temp(path):
        if replacement_is_current and path == temporary_path:
            # Keep the original open fd, but report the path as another regular
            # file. The publisher must compare both identities before os.replace.
            return real_lstat(replacement)
        return real_lstat(path)

    def replace_temp_path(descriptor):
        nonlocal temporary_path, replacement_is_current
        temporary_files = list(frame_dir.glob("*.tmp.jpg"))
        assert len(temporary_files) == 1
        temporary_path = temporary_files[0]
        replacement.write_bytes(b"replacement-frame")
        replacement_is_current = True
        return real_fsync(descriptor)

    monkeypatch.setattr(shot_index, "_run", return_encoded_frame)
    monkeypatch.setattr(Path, "lstat", report_replacement_for_temp)
    monkeypatch.setattr(shot_index.os, "fsync", replace_temp_path)

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index._extract_keyframe(
            tmp_path / "source.mp4", "ffmpeg", 1.0, 640, destination,
        )

    assert exc.value.code == "CACHE_PATH_UNSAFE"
    assert not destination.exists()
    assert temporary_path is not None and not temporary_path.exists()
    assert replacement.is_file()
    assert list(frame_dir.glob("*.tmp.jpg")) == []
    replacement.unlink()
