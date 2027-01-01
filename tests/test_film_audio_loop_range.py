"""Regression tests for legacy BGM/ambience implicit looping in FilmDocument.

Migrated CompositionIR BGM tracks keep a timeline-spanning source range even
when the audio file is shorter (the old renderer looped them).  Validation,
FilmRender audio specs/muxing and Runtime must preserve that loop instead of
rejecting the real project or cutting audio at the media duration.
"""
from __future__ import annotations

import math
import struct
import subprocess
import wave
from pathlib import Path

from video_director import config, film_render, prober, renderer
from video_director import film_document as fd
from video_director import film_source_range_validation as range_validation


def _sine_wav(path: Path, seconds: float = 1.0, rate: int = 16000) -> None:
    samples = bytearray()
    for index in range(int(seconds * rate)):
        value = int(12000 * math.sin(2 * math.pi * 440 * index / rate))
        samples.extend(struct.pack("<h", value))
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(samples))


def _project(tmp_path: Path, monkeypatch, project_id: str, audio_clips: str, extra_sections: str = "") -> Path:
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(tmp_path / "storage"))
    root = config.project_dir(project_id)
    (root / "assets").mkdir(parents=True, exist_ok=True)
    _sine_wav(root / "assets" / "music.wav", 1.0)
    html = (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=64,height=64\">"
        "<meta name=\"film-fps\" content=\"10\"></head><body>"
        f"<section id=\"audio-main\" data-label=\"Audio\">{audio_clips}</section>"
        f"{extra_sections}</body></html>"
    )
    (root / fd.FILM_NAME).write_text(html, encoding="utf-8")
    return root


def _clip(clip_id: str, role: str, src_out: float = 2.5) -> str:
    return (
        f'<audio id="{clip_id}" src="assets/music.wav#t=0,{src_out}" at="0" '
        f'volume="0.8" data-role="{role}"></audio>'
    )


def _fake_probe(duration: float = 1.0) -> prober.ProbeResult:
    return prober.ProbeResult(
        duration=duration, width=None, height=None, fps=None,
        has_video_stream=False, has_audio_stream=True, engine="test",
    )


def test_validator_accepts_loopable_audio_span_beyond_media_duration(tmp_path, monkeypatch):
    extra = (
        "<section id=\"audio-sfx\" data-label=\"SFX\">" + _clip("sfx", "sfx") + "</section>"
        "<section id=\"audio-bad\" data-label=\"Bad\">"
        + _clip("bad-start", "bgm").replace("#t=0,2.5", "#t=1.5,2.5") + "</section>"
    )
    _project(tmp_path, monkeypatch, "audio-loop-validate", _clip("bgm", "bgm"), extra)
    monkeypatch.setattr(prober, "probe_media", lambda _path: _fake_probe(1.0))
    state = fd.read_project_film("audio-loop-validate")
    issues, probed = range_validation.collect_source_range_issues(
        "audio-loop-validate", state["doc"]
    )
    assert probed == 1
    assert [(issue["clip"], issue["code"]) for issue in issues] == [
        ("sfx", "SOURCE_RANGE_OUT_OF_BOUNDS"),
        ("bad-start", "SOURCE_RANGE_OUT_OF_BOUNDS"),
    ]


def test_audio_specs_marks_legacy_bgm_loop_and_muxes_full_timeline(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, "audio-loop-render", _clip("bgm", "bgm"))
    doc = fd.read_project_film("audio-loop-render")["doc"]
    monkeypatch.setattr(prober, "probe_media", lambda _path: _fake_probe(1.0))

    film_render._validate_source_ranges("audio-loop-render", doc)
    specs = film_render._audio_specs("audio-loop-render", doc, 2.5)
    assert len(specs) == 1
    assert specs[0]["loop"] is True

    ffmpeg = renderer._ffmpeg()
    silent_video = tmp_path / "silent.mp4"
    made = subprocess.run(
        [ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i",
         "color=c=black:s=64x64:r=10:d=2.5", "-an", "-c:v", "libx264",
         "-pix_fmt", "yuv420p", str(silent_video)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert made.returncode == 0, made.stderr
    output = tmp_path / "looped.mp4"
    film_render._mux_audio(ffmpeg, silent_video, output, specs, 2.5, tmp_path)

    # Audio must still be present after the 1s physical media duration.
    decoded = subprocess.run(
        [ffmpeg, "-v", "error", "-ss", "1.5", "-t", "0.3", "-i", str(output),
         "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
        capture_output=True, timeout=60, check=False,
    )
    assert decoded.returncode == 0, decoded.stderr.decode("utf-8", "replace")
    samples = struct.unpack(f"<{len(decoded.stdout) // 2}h", decoded.stdout)
    assert samples and max(abs(value) for value in samples) > 500


def test_audio_specs_still_rejects_non_loopable_out_of_bounds(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, "audio-sfx-out", _clip("sfx", "sfx"))
    doc = fd.read_project_film("audio-sfx-out")["doc"]
    monkeypatch.setattr(prober, "probe_media", lambda _path: _fake_probe(1.0))
    try:
        film_render._audio_specs("audio-sfx-out", doc, 2.5)
    except film_render.FilmRenderError as exc:
        assert exc.code == "SOURCE_RANGE_OUT_OF_BOUNDS"
    else:
        raise AssertionError("non-loopable SFX out-of-bounds source range must still fail")
