"""Regression for source mutation during P0 shot-index construction."""

from pathlib import Path

import pytest

from video_director import shot_index


def test_source_change_during_keyframe_extraction_is_not_published(
    tmp_path, monkeypatch
):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content-before-index")

    # Keep this regression self-contained. Pytest fixtures declared inside
    # test_shot_index.py are module-scoped by discovery and are not visible here.
    monkeypatch.setattr(shot_index, "_tool_version", lambda _executable, *, tool_name="FFmpeg": f"{tool_name} test")
    monkeypatch.setattr(shot_index, "_probe_duration", lambda *_args: 10.0)
    monkeypatch.setattr(shot_index, "_detect_cut_times", lambda *_args: [5.0])

    def mutate_source(_media, _ffmpeg, _timestamp, _width, destination):
        Path(destination).write_bytes(b"keyframe-fixture")
        video.write_bytes(b"video-content-changed-during-index")

    monkeypatch.setattr(shot_index, "_extract_keyframe", mutate_source)

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index.build_shot_index(
            video, tmp_path / "cache", ffmpeg_path="ffmpeg", ffprobe_path="ffprobe"
        )

    assert exc.value.code == "SOURCE_CHANGED_DURING_INDEX"
    index_files = list((tmp_path / "cache" / "shot-index").glob("*/index.json"))
    assert index_files == []


def test_cache_reader_rejects_float_schema_version(tmp_path):
    """JSON 2.0 must not be accepted as the integer shot-index schema version 2."""
    import json

    index_path = tmp_path / "index.json"
    index_path.write_text(
        json.dumps({"schema_version": float(shot_index.CACHE_SCHEMA_VERSION)}),
        encoding="utf-8",
    )

    assert shot_index._read_cache(
        index_path, tmp_path / "frames", "a" * 64, "b" * 64
    ) is None


def test_source_hash_rejects_descriptor_not_matching_validated_path(
    monkeypatch, tmp_path
):
    import os

    source = tmp_path / "source.mp4"
    source.write_bytes(b"maintainer source")
    external = tmp_path / "external.mp4"
    external.write_bytes(b"other source descriptor")

    real_open = os.open

    def open_external(path, flags, *args, **kwargs):
        if os.fspath(path) == os.fspath(source):
            return real_open(os.fspath(external), flags, *args, **kwargs)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(shot_index.os, "open", open_external)

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index._sha256_file(source)

    assert exc.value.code == "SOURCE_UNREADABLE"
    assert "changed while opening" in str(exc.value)


def test_source_hash_rejects_cache_keyframe_symlink(tmp_path):
    source = tmp_path / "source.jpg"
    source.write_bytes(b"outside keyframe")
    link = tmp_path / "cached-frame.jpg"
    try:
        link.symlink_to(source)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index._sha256_file(
            link, error_code="CACHE_FRAME_UNREADABLE", allow_symlink=False
        )

    assert exc.value.code == "CACHE_FRAME_UNREADABLE"


def test_source_hash_accepts_real_file_written_after_creation(tmp_path):
    """Stable source hashing must not compare Windows path/fd ctime values."""
    import hashlib

    source = tmp_path / "written-after-create.mp4"
    source.write_bytes(b"video bytes written after file creation")

    assert shot_index._sha256_file(source) == hashlib.sha256(source.read_bytes()).hexdigest()


def test_verified_shot_index_read_accepts_real_post_write_file(tmp_path):
    """Reading a real index must tolerate Windows path/fd ctime semantics."""
    index_file = tmp_path / "index.json"
    index_file.write_text('{"schema_version": 1}', encoding="utf-8")

    assert shot_index._read_cache_text_verified(index_file) == '{"schema_version": 1}'

def test_path_fd_identity_excludes_cross_view_ctime(tmp_path):
    """Identity is device/inode/size/mtime; Windows path and fd ctime differ."""
    source = tmp_path / "identity.mp4"
    source.write_bytes(b"stable media")
    metadata = source.stat()

    assert shot_index._file_identity(metadata) == (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
    )
