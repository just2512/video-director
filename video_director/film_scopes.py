"""Real-frame color scope analysis for the authoritative Film Runtime output.

Input PNGs are screenshots of the composited Film Runtime stage, not individual
media elements. Values are display-referred sRGB code values, matching Grade v1.
The source frame is reduced with BOX filtering only when its longest edge
exceeds MAX_SAMPLE_EDGE; all scope planes are calculated from those real pixels.
"""
from __future__ import annotations

from io import BytesIO
from typing import Any

from PIL import Image

MAX_SAMPLE_EDGE = 512
WAVEFORM_WIDTH = 192
WAVEFORM_HEIGHT = 96
PARADE_SIZE = 96
VECTORSCOPE_SIZE = 128


class FilmScopeError(ValueError):
    """Invalid or unsupported frame supplied to the scope analyzer."""


def _matrix(values: list[int], width: int, height: int) -> list[list[int]]:
    return [
        values[row * width:(row + 1) * width]
        for row in range(height)
    ]


def analyze_png(png: bytes, *, max_sample_edge: int = MAX_SAMPLE_EDGE) -> dict[str, Any]:
    """Calculate waveform, RGB parade, histogram and vectorscope from one frame.

    Transparent screenshot pixels are composited against the Film Runtime stage
    background (#090909), so scope values represent the displayed composite.
    The output explicitly reports the sampling dimensions and encoded-value
    domain; it must not be presented as a scene-linear or camera-log scope.
    """
    if not isinstance(png, (bytes, bytearray)) or not png:
        raise FilmScopeError("SCOPE_FRAME_REQUIRED")
    if isinstance(max_sample_edge, bool) or not isinstance(max_sample_edge, int) or not 32 <= max_sample_edge <= 2048:
        raise FilmScopeError("SCOPE_SAMPLE_EDGE_INVALID")
    try:
        with Image.open(BytesIO(bytes(png))) as source:
            source.load()
            original_width, original_height = source.size
            if original_width < 1 or original_height < 1:
                raise FilmScopeError("SCOPE_FRAME_DIMENSIONS_INVALID")
            rgba = source.convert("RGBA")
            background = Image.new("RGBA", rgba.size, (9, 9, 9, 255))
            composite = Image.alpha_composite(background, rgba).convert("RGB")
    except FilmScopeError:
        raise
    except Exception as exc:
        raise FilmScopeError("SCOPE_FRAME_DECODE_FAILED") from exc

    width, height = composite.size
    scale = min(1.0, max_sample_edge / max(width, height))
    if scale < 1.0:
        sample_width = max(1, int(round(width * scale)))
        sample_height = max(1, int(round(height * scale)))
        composite = composite.resize(
            (sample_width, sample_height),
            resample=Image.Resampling.BOX,
        )
    sample_width, sample_height = composite.size
    sample_pixels = sample_width * sample_height

    waveform = [0] * (WAVEFORM_WIDTH * WAVEFORM_HEIGHT)
    parade_r = [0] * (PARADE_SIZE * PARADE_SIZE)
    parade_g = [0] * (PARADE_SIZE * PARADE_SIZE)
    parade_b = [0] * (PARADE_SIZE * PARADE_SIZE)
    vectorscope = [0] * (VECTORSCOPE_SIZE * VECTORSCOPE_SIZE)
    histogram_r = [0] * 256
    histogram_g = [0] * 256
    histogram_b = [0] * 256
    histogram_luma = [0] * 256

    for index, (red8, green8, blue8) in enumerate(composite.getdata()):
        red = red8 / 255.0
        green = green8 / 255.0
        blue = blue8 / 255.0
        luma = 0.2126 * red + 0.7152 * green + 0.0722 * blue
        luma8 = max(0, min(255, int(round(luma * 255.0))))
        histogram_r[red8] += 1
        histogram_g[green8] += 1
        histogram_b[blue8] += 1
        histogram_luma[luma8] += 1

        x = index % sample_width
        wave_x = min(WAVEFORM_WIDTH - 1, x * WAVEFORM_WIDTH // sample_width)
        wave_y = WAVEFORM_HEIGHT - 1 - max(
            0, min(WAVEFORM_HEIGHT - 1, int(round(luma * (WAVEFORM_HEIGHT - 1))))
        )
        waveform[wave_y * WAVEFORM_WIDTH + wave_x] += 1

        parade_x = min(PARADE_SIZE - 1, x * PARADE_SIZE // sample_width)
        red_y = PARADE_SIZE - 1 - int(round(red * (PARADE_SIZE - 1)))
        green_y = PARADE_SIZE - 1 - int(round(green * (PARADE_SIZE - 1)))
        blue_y = PARADE_SIZE - 1 - int(round(blue * (PARADE_SIZE - 1)))
        parade_r[red_y * PARADE_SIZE + parade_x] += 1
        parade_g[green_y * PARADE_SIZE + parade_x] += 1
        parade_b[blue_y * PARADE_SIZE + parade_x] += 1

        cb = (blue - luma) / 1.8556
        cr = (red - luma) / 1.5748
        vector_x = max(0, min(VECTORSCOPE_SIZE - 1,
                              int(round((cb + 0.5) * (VECTORSCOPE_SIZE - 1)))))
        vector_y = max(0, min(VECTORSCOPE_SIZE - 1,
                              int(round((0.5 - cr) * (VECTORSCOPE_SIZE - 1)))))
        vectorscope[vector_y * VECTORSCOPE_SIZE + vector_x] += 1

    return {
        "source": "film-runtime-composited-frame",
        "color_domain": "display-referred-srgb-encoded",
        "luma_coefficients": [0.2126, 0.7152, 0.0722],
        "source_dimensions": {"width": original_width, "height": original_height},
        "sample_dimensions": {"width": sample_width, "height": sample_height},
        "sample_pixels": sample_pixels,
        "waveform": {
            "width": WAVEFORM_WIDTH,
            "height": WAVEFORM_HEIGHT,
            "values": _matrix(waveform, WAVEFORM_WIDTH, WAVEFORM_HEIGHT),
        },
        "rgb_parade": {
            "width": PARADE_SIZE,
            "height": PARADE_SIZE,
            "red": _matrix(parade_r, PARADE_SIZE, PARADE_SIZE),
            "green": _matrix(parade_g, PARADE_SIZE, PARADE_SIZE),
            "blue": _matrix(parade_b, PARADE_SIZE, PARADE_SIZE),
        },
        "histogram": {
            "red": histogram_r,
            "green": histogram_g,
            "blue": histogram_b,
            "luma": histogram_luma,
        },
        "vectorscope": {
            "width": VECTORSCOPE_SIZE,
            "height": VECTORSCOPE_SIZE,
            "values": _matrix(vectorscope, VECTORSCOPE_SIZE, VECTORSCOPE_SIZE),
        },
    }
