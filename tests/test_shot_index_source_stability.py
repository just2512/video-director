"""Regression for source mutation during P0 shot-index construction."""

from pathlib import Path

import pytest

from video_director import shot_index


def test_source_change_during_keyframe_extraction_is_not_published(
    tmp_path, fake_ffmpeg, monkeypatch
):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content-before-index")

    def mutate_source(_media, _ffmpeg, _timestamp, _width, destination):
        Path(destination).write_bytes(b"keyframe-fixture")
        video.write_bytes(b"video-content-changed-during-index")

    monkeypatch.setattr(shot_index, "_extract_keyframe", mutate_source)

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index.build_shot_index(video, tmp_path / "cache")

    assert exc.value.code == "SOURCE_CHANGED_DURING_INDEX"
    index_files = list((tmp_path / "cache" / "shot-index").glob("*/index.json"))
    assert index_files == []
