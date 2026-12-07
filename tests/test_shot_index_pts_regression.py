"""Regression tests for defensive FFmpeg showinfo timestamp parsing."""
from types import SimpleNamespace

from video_director import shot_index


def test_detect_cut_times_ignores_invalid_out_of_range_and_duplicate_pts(monkeypatch, tmp_path):
    media = tmp_path / "source.mp4"
    media.write_bytes(b"video-fixture")
    monkeypatch.setattr(
        shot_index, "_run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0,
            stdout="",
            stderr=(
                "pts_time:-1.000000\\n"
                "pts_time:1.500000\\n"
                "pts_time:1.500000\\n"
                "pts_time:10.000000\\n"
                "pts_time:nan\\n"
                "pts_time:inf\\n"
                "pts_time:2.500000\\n"
            ),
        ),
    )

    assert shot_index._detect_cut_times(media, "ffmpeg", 0.35, 10.0) == [1.5, 2.5]
