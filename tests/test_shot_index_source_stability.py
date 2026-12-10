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
    monkeypatch.setattr(shot_index, "_tool_version", lambda _ffmpeg: "ffmpeg test")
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
