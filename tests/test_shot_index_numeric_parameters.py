"""Numeric parameter contracts for deterministic FFmpeg shot indexing."""

import pytest

from video_director import shot_index


@pytest.mark.parametrize("value", [True, False, "0.5", None])
def test_invalid_scene_threshold_types_raise_typed_error_before_subprocess(
    tmp_path, monkeypatch, value,
):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    monkeypatch.setattr(
        shot_index.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("invalid input must be rejected before subprocess")
        ),
    )

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index.build_shot_index(
            video, tmp_path / "cache", scene_threshold=value,
        )

    assert exc.value.code == "INVALID_SCENE_THRESHOLD"


@pytest.mark.parametrize("value", [True, False, "1", None, float("nan"), float("inf"), -0.1])
def test_invalid_min_shot_duration_values_raise_typed_error_before_subprocess(
    tmp_path, monkeypatch, value,
):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    monkeypatch.setattr(
        shot_index.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("invalid input must be rejected before subprocess")
        ),
    )

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index.build_shot_index(
            video, tmp_path / "cache", min_shot_duration=value,
        )

    assert exc.value.code == "INVALID_MIN_SHOT_DURATION"
