"""FFmpeg showinfo timestamp parser accepts finite numeric formats."""
from types import SimpleNamespace

from video_director import shot_index


def test_detect_cut_times_accepts_integer_decimal_and_exponent_timestamps(monkeypatch, tmp_path):
    media = tmp_path / "source.mp4"
    media.write_bytes(b"video-fixture")
    monkeypatch.setattr(
        shot_index, "_run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0,
            stdout="",
            stderr=(
                "pts_time:1\\n"
                "pts_time:.5\\n"
                "pts_time:2.\\n"
                "pts_time:3e0\\n"
                "pts_time:+4.25E-1\\n"
                "pts_time:-1e0\\n"
                "pts_time:nan\\n"
                "pts_time:inf\\n"
            ),
        ),
    )

    assert shot_index._detect_cut_times(media, "ffmpeg", 0.35, 10.0) == [0.425, 0.5, 1.0, 2.0, 3.0]
