from __future__ import annotations

from io import BytesIO

import pytest
from PIL import Image

from video_director.film_scopes import FilmScopeError, analyze_png


def _png() -> bytes:
    image = Image.new("RGBA", (5, 2))
    pixels = [
        (255, 0, 0, 255),
        (0, 255, 0, 255),
        (0, 0, 255, 255),
        (0, 0, 0, 0),
        (255, 0, 0, 128),
    ] * 2
    image.putdata(pixels)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def test_all_scopes_are_derived_from_composited_runtime_pixels():
    result = analyze_png(_png())
    count = result["sample_pixels"]
    assert result["source"] == "film-runtime-composited-frame"
    assert result["color_domain"] == "display-referred-srgb-encoded"
    assert result["source_dimensions"] == {"width": 5, "height": 2}
    assert result["sample_dimensions"] == {"width": 5, "height": 2}
    histogram = result["histogram"]
    assert sum(histogram["red"]) == count
    assert sum(histogram["green"]) == count
    assert sum(histogram["blue"]) == count
    assert sum(histogram["luma"]) == count
    waveform = result["waveform"]
    assert waveform["width"] == 192 and waveform["height"] == 96
    assert sum(sum(row) for row in waveform["values"]) == count
    parade = result["rgb_parade"]
    for channel in ("red", "green", "blue"):
        assert sum(sum(row) for row in parade[channel]) == count
    vectorscope = result["vectorscope"]
    assert sum(sum(row) for row in vectorscope["values"]) == count
    assert histogram["red"][9] >= 2
    assert histogram["green"][9] >= 2
    assert histogram["blue"][9] >= 2


def test_scopes_downsample_large_frames_and_report_actual_sample_size():
    image = Image.new("RGB", (2048, 1024), (64, 128, 192))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    result = analyze_png(buffer.getvalue(), max_sample_edge=256)
    assert max(result["sample_dimensions"].values()) == 256
    assert result["sample_pixels"] == (
        result["sample_dimensions"]["width"] * result["sample_dimensions"]["height"]
    )
    assert result["source_dimensions"] == {"width": 2048, "height": 1024}


@pytest.mark.parametrize(
    ("payload", "max_edge"),
    [(b"", 512), (b"not png", 512), (_png(), True), (_png(), 16)],
)
def test_scope_analyzer_rejects_invalid_input(payload: bytes, max_edge: int):
    with pytest.raises(FilmScopeError):
        analyze_png(payload, max_sample_edge=max_edge)
