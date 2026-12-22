"""Real-Chromium acceptance for Grade v3 wheels, curves, HSL and LUT."""
from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import io
import json
import math
import threading
from http.server import ThreadingHTTPServer

import pytest
from PIL import Image

BASIC_DEFAULTS = {
    "exposure_ev": 0.0, "contrast": 1.0, "temperature_shift": 0.0,
    "tint_shift": 0.0, "saturation": 1.0,
}
V2_BASIC_DEFAULTS = {
    **BASIC_DEFAULTS,
    "vibrance": 0.0, "highlights": 0.0, "shadows": 0.0,
    "whites": 0.0, "blacks": 0.0,
}
WHEEL_DEFAULTS = {
    "lift": {"r": 0.0, "g": 0.0, "b": 0.0, "m": 0.0},
    "gamma": {"r": 1.0, "g": 1.0, "b": 1.0, "m": 1.0},
    "gain": {"r": 1.0, "g": 1.0, "b": 1.0, "m": 1.0},
}
CURVE_NAMES = ("master", "red", "green", "blue")
HSL_BANDS = ("red", "orange", "yellow", "green", "cyan", "blue", "purple", "magenta")
HSL_CENTERS = {
    "red": 0.0, "orange": 30.0, "yellow": 60.0, "green": 120.0,
    "cyan": 180.0, "blue": 240.0, "purple": 270.0, "magenta": 300.0,
}
# 4x4 cells of 8x8 pixels in a 32x32 image. The cells cover all HSL bands,
# near-band-boundary colors, achromatic colors and a mixed mid tone.
CELL_COLORS = [
    (220, 30, 30), (200, 60, 30), (200, 120, 30), (200, 180, 30),
    (40, 170, 60), (30, 180, 90), (30, 170, 190), (40, 70, 200),
    (120, 50, 190), (190, 40, 170), (180, 60, 150), (128, 64, 32),
    (128, 128, 128), (255, 255, 255), (0, 0, 0), (20, 20, 20),
]
CELL_POINTS = {
    f"cell{index}": ((index % 4) * 8 + 4, (index // 4) * 8 + 4)
    for index in range(len(CELL_COLORS))
}
ACHROMATIC_CELLS = ("cell12", "cell13", "cell14", "cell15")
MID_CELL = "cell11"
LUT_TEXT = "LUT_1D_SIZE 2\n1 1 1\n0 0 0\n"
LUT_ROWS = [(1.0, 1.0, 1.0), (0.0, 0.0, 0.0)]


def _v3_grade() -> dict:
    return {
        "version": 3,
        "space": "rec709",
        "exposure_domain": "display",
        "basic": dict(V2_BASIC_DEFAULTS),
        "wheels": copy.deepcopy(WHEEL_DEFAULTS),
        "curves": {name: [[0.0, 0.0], [1.0, 1.0]] for name in CURVE_NAMES},
        "hsl": {
            band: {"hue": 0.0, "saturation": 0.0, "lightness": 0.0}
            for band in HSL_BANDS
        },
        "lut": None,
    }


def _with_wheels(grade: dict, lift: dict, gamma: dict, gain: dict) -> dict:
    grade = copy.deepcopy(grade)
    for name, values in (("lift", lift), ("gamma", gamma), ("gain", gain)):
        grade["wheels"][name] = {**WHEEL_DEFAULTS[name], **values}
    return grade


def _with_curve(grade: dict, name: str, points: list[list[float]]) -> dict:
    grade = copy.deepcopy(grade)
    grade["curves"][name] = copy.deepcopy(points)
    return grade


def _with_hsl(grade: dict, band: str, hue: float = 0.0,
              saturation: float = 0.0, lightness: float = 0.0) -> dict:
    grade = copy.deepcopy(grade)
    grade["hsl"][band] = {"hue": hue, "saturation": saturation, "lightness": lightness}
    return grade


def _png_data_uri(color: tuple[int, int, int]) -> str:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _cells_png_data_uri(colors: list[tuple[int, int, int]] = CELL_COLORS) -> str:
    image = Image.new("RGB", (32, 32))
    for index, color in enumerate(colors):
        left, top = (index % 4) * 8, (index // 4) * 8
        for x in range(left, left + 8):
            for y in range(top, top + 8):
                image.putpixel((x, y), color)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _alpha_band_png_data_uri() -> str:
    image = Image.new("RGBA", (32, 32), (128, 0, 0, 255))
    for x in range(11):
        for y in range(32):
            image.putpixel((x, y), (128, 0, 0, 0))
    for x in range(11, 22):
        for y in range(32):
            image.putpixel((x, y), (128, 0, 0, 128))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _grade_payload(media_url: str, grade: dict | None, revision: str,
                   lut_url: str = "", lut_sha: str = "") -> dict:
    attrs = {
        "id": "grade-img",
        "at": "0",
        "style": "left:0px;top:0px;width:32px;height:32px;object-fit:fill",
        "alt": "grade",
    }
    if grade is not None:
        attrs["data-film-grade"] = json.dumps(grade, ensure_ascii=False, separators=(",", ":"))
    return {
        "exists": True,
        "rev": revision,
        "stage": {"width": 32, "height": 32},
        "duration": 1,
        "render_css": "#stage{background:#000000}",
        "tracks": [{
            "id": "grade-track",
            "attrs": {},
            "clips": [{
                "id": "grade-img",
                "tag": "img",
                "at": 0,
                "end": 1,
                "duration": 1,
                "attrs": attrs,
                "src_in": 0,
                "src_out": 1,
                "media_url": media_url,
                "grade_lut_url": lut_url,
                "grade_lut_sha256": lut_sha,
            }],
        }],
    }


def _pixels(screenshot: bytes, points=CELL_POINTS) -> dict[str, tuple[int, int, int]]:
    with Image.open(io.BytesIO(screenshot)) as image:
        frame = image.convert("RGB").resize((32, 32), Image.NEAREST)
    return {name: frame.getpixel(point) for name, point in points.items()}


async def _render_all(page, payloads: list[dict]) -> dict[str, bytes]:
    screenshots: dict[str, bytes] = {}
    for frame_number, payload in enumerate(payloads, start=1):
        revision = payload["rev"]
        await page.evaluate(
            "(args) => window.postMessage({type:'film-runtime:load',data:args.data,rev:args.rev},"
            "window.location.origin)",
            {"data": payload, "rev": revision},
        )
        await page.wait_for_function(
            "(rev) => window.__filmRuntimeMessages.some(m => m.type==='film-runtime:loaded'"
            " && m.rev===rev)",
            arg=revision, timeout=15000,
        )
        await page.evaluate(
            "(frame) => window.postMessage({type:'film-runtime:render-frame',time:0,frame:frame},"
            "window.location.origin)", frame_number,
        )
        await page.wait_for_function(
            "(frame) => window.__filmRuntimeMessages.some(m => m.type==='film-runtime:frame-ready'"
            " && m.frame===frame && !m.error)",
            arg=frame_number, timeout=30000,
        )
        screenshots[revision] = await page.locator("#stage").screenshot()
    return screenshots


def _capture(payloads: list[dict], args: list[str]) -> dict[str, bytes]:
    from playwright.async_api import async_playwright

    import webui.server as web_server

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=args)
            page = await browser.new_page(viewport={"width": 320, "height": 320})
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            try:
                response = await page.goto(
                    f"http://127.0.0.1:{server.server_port}/static/film-runtime.html",
                    wait_until="load",
                )
                assert response and response.status == 200
                await page.evaluate("""() => {
                  window.__filmRuntimeMessages = [];
                  window.addEventListener('message', event => {
                    if (event.origin === window.location.origin) window.__filmRuntimeMessages.push(event.data);
                  });
                }""")
                screenshots = await _render_all(page, payloads)
            finally:
                await browser.close()
            assert not errors, errors
            return screenshots

    try:
        return asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _capture_errors(payloads: list[dict], args: list[str]) -> dict[str, dict]:
    from playwright.async_api import async_playwright

    import webui.server as web_server

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=args)
            page = await browser.new_page(viewport={"width": 320, "height": 320})
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            try:
                response = await page.goto(
                    f"http://127.0.0.1:{server.server_port}/static/film-runtime.html",
                    wait_until="load",
                )
                assert response and response.status == 200
                await page.evaluate("""() => {
                  window.__filmRuntimeMessages = [];
                  window.addEventListener('message', event => {
                    if (event.origin === window.location.origin) window.__filmRuntimeMessages.push(event.data);
                  });
                }""")
                results: dict[str, dict] = {}
                for frame_number, payload in enumerate(payloads, start=1):
                    revision = payload["rev"]
                    await page.evaluate(
                        "(args) => window.postMessage({type:'film-runtime:load',data:args.data,rev:args.rev},"
                        "window.location.origin)",
                        {"data": payload, "rev": revision},
                    )
                    await page.wait_for_function(
                        "(rev) => window.__filmRuntimeMessages.some(m => m.type==='film-runtime:loaded'"
                        " && m.rev===rev)",
                        arg=revision, timeout=15000,
                    )
                    await page.evaluate(
                        "(frame) => window.postMessage({type:'film-runtime:render-frame',time:0,"
                        "frame:frame}, window.location.origin)", frame_number,
                    )
                    await page.wait_for_function(
                        "(frame) => window.__filmRuntimeMessages.some(m => m.type==='film-runtime:frame-ready'"
                        " && m.frame===frame)",
                        arg=frame_number, timeout=30000,
                    )
                    messages = await page.evaluate(
                        "(frame) => window.__filmRuntimeMessages.filter(m => m.type==='film-runtime:frame-ready'"
                        " && m.frame===frame)", frame_number,
                    )
                    results[revision] = {"messages": messages}
            finally:
                await browser.close()
            assert not errors, errors
            return results

    try:
        return asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _capture_alpha(payload: dict, args: list[str]) -> tuple[bytes, dict]:
    from playwright.async_api import async_playwright

    import webui.server as web_server

    grade_text = payload["tracks"][0]["clips"][0]["attrs"]["data-film-grade"]
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=args)
            page = await browser.new_page(viewport={"width": 320, "height": 320})
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            try:
                response = await page.goto(
                    f"http://127.0.0.1:{server.server_port}/static/film-runtime.html",
                    wait_until="load",
                )
                assert response and response.status == 200
                await page.evaluate("""() => {
                  window.__filmRuntimeMessages = [];
                  window.addEventListener('message', event => {
                    if (event.origin === window.location.origin) window.__filmRuntimeMessages.push(event.data);
                  });
                }""")
                screenshots = await _render_all(page, [payload])
                direct = await page.evaluate("""(gradeText) => {
                  const grade = window.FilmGrade.parseGrade(gradeText);
                  const source = document.createElement('canvas');
                  source.width = 32; source.height = 32;
                  const sourceContext = source.getContext('2d');
                  sourceContext.clearRect(0, 0, 32, 32);
                  sourceContext.fillStyle = 'rgba(128,0,0,1)';
                  sourceContext.fillRect(0, 0, 32, 32);
                  sourceContext.clearRect(0, 0, 11, 32);
                  for (let x = 11; x < 22; x += 1) {
                    for (let y = 0; y < 32; y += 1) {
                      sourceContext.clearRect(x, y, 1, 1);
                      sourceContext.fillStyle = 'rgba(128,0,0,0.5019607843137255)';
                      sourceContext.fillRect(x, y, 1, 1);
                    }
                  }
                  const target = document.createElement('canvas');
                  target.width = 32; target.height = 32;
                  const engine = window.FilmGrade.createEngine();
                  engine.apply(source, grade, null, target, 32, 32, '');
                  const data = target.getContext('2d').getImageData(0, 0, 32, 32).data;
                  const alphaAt = (x) => data[(16 * 32 + x) * 4 + 3];
                  return {alpha0: alphaAt(5), alpha128: alphaAt(16), alpha255: alphaAt(27)};
                }""", grade_text)
            finally:
                await browser.close()
            assert not errors, errors
            return screenshots[payload["rev"]], direct

    try:
        return asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _direct_render(cases: dict[str, tuple[dict, list[tuple[int, int, int]]]],
                   args: list[str]) -> dict[str, list[tuple[int, int, int]]]:
    """Apply a grade to exact source pixels through the runtime engine."""
    from playwright.async_api import async_playwright

    import webui.server as web_server

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    request = {
        name: {"grade": grade, "colors": [list(color) for color in colors]}
        for name, (grade, colors) in cases.items()
    }

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=args)
            page = await browser.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            try:
                response = await page.goto(
                    f"http://127.0.0.1:{server.server_port}/static/film-runtime.html",
                    wait_until="load",
                )
                assert response and response.status == 200
                result = await page.evaluate("""(cases) => {
                  const out = {};
                  const engine = window.FilmGrade.createEngine();
                  for (const [name, item] of Object.entries(cases)) {
                    const grade = window.FilmGrade.parseGrade(JSON.stringify(item.grade));
                    const width = item.colors.length;
                    const source = document.createElement('canvas');
                    source.width = width; source.height = 1;
                    const sourceContext = source.getContext('2d');
                    const image = sourceContext.createImageData(width, 1);
                    for (let index = 0; index < width; index += 1) {
                      image.data[index * 4] = item.colors[index][0];
                      image.data[index * 4 + 1] = item.colors[index][1];
                      image.data[index * 4 + 2] = item.colors[index][2];
                      image.data[index * 4 + 3] = 255;
                    }
                    sourceContext.putImageData(image, 0, 0);
                    const target = document.createElement('canvas');
                    target.width = width; target.height = 1;
                    engine.apply(source, grade, null, target, width, 1, '');
                    const data = target.getContext('2d').getImageData(0, 0, width, 1).data;
                    const pixels = [];
                    for (let index = 0; index < width; index += 1) {
                      pixels.push([
                        data[index * 4], data[index * 4 + 1], data[index * 4 + 2],
                      ]);
                    }
                    out[name] = pixels;
                  }
                  return out;
                }""", request)
            finally:
                await browser.close()
            assert not errors, errors
            return result

    try:
        return asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# --- Independent Python reference implementation of the frozen contract ---

def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _srgb_to_linear(value: float) -> float:
    c = _clamp01(value)
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _linear_to_srgb(value: float) -> float:
    c = _clamp01(value)
    return 12.92 * c if c <= 0.0031308 else 1.055 * (c ** (1 / 2.4)) - 0.055


def _tone_offset(luma: float, basic: dict) -> float:
    blacks = max(0.0, 1.0 - luma / 0.25)
    shadows = max(0.0, 1.0 - abs(luma - 0.25) / 0.25)
    highlights = max(0.0, 1.0 - abs(luma - 0.75) / 0.25)
    whites = max(0.0, 1.0 - (1.0 - luma) / 0.25)
    return (
        (basic["blacks"] / 100.0) * 0.30 * blacks
        + (basic["shadows"] / 100.0) * 0.25 * shadows
        + (basic["highlights"] / 100.0) * 0.25 * highlights
        + (basic["whites"] / 100.0) * 0.30 * whites
    )


def _apply_basic(r: float, g: float, b: float, grade: dict) -> list[float]:
    version = grade.get("version", 1)
    defaults = BASIC_DEFAULTS if version == 1 else V2_BASIC_DEFAULTS
    raw_basic = grade.get("basic") or {}
    basic = {key: float(raw_basic.get(key, defaults[key])) for key in defaults}
    v2 = version in (2, 3)
    linear = v2 and grade.get("exposure_domain", "display") == "linear"
    exposure = 2.0 ** basic["exposure_ev"]
    if linear:
        rr, gg, bb = (
            _linear_to_srgb(_srgb_to_linear(channel) * exposure)
            for channel in (r, g, b)
        )
    else:
        rr, gg, bb = r * exposure, g * exposure, b * exposure
    temp, tint = basic["temperature_shift"] / 100.0, basic["tint_shift"] / 100.0
    rr *= 1 + 0.2 * temp
    bb *= 1 - 0.2 * temp
    gg *= 1 + 0.1 * tint
    rr *= 1 - 0.05 * tint
    bb *= 1 - 0.05 * tint
    rr = (rr - 0.5) * basic["contrast"] + 0.5
    gg = (gg - 0.5) * basic["contrast"] + 0.5
    bb = (bb - 0.5) * basic["contrast"] + 0.5
    if v2:
        luma = 0.2126 * rr + 0.7152 * gg + 0.0722 * bb
        offset = _tone_offset(luma, basic)
        rr += offset
        gg += offset
        bb += offset
        luma = 0.2126 * rr + 0.7152 * gg + 0.0722 * bb
        rr = luma + (rr - luma) * basic["saturation"]
        gg = luma + (gg - luma) * basic["saturation"]
        bb = luma + (bb - luma) * basic["saturation"]
        chroma = max(rr, gg, bb) - min(rr, gg, bb)
        scale = max(0.0, min(2.0, 1 + (basic["vibrance"] / 100.0) * 0.75 * (1 - _clamp01(chroma))))
        luma = 0.2126 * rr + 0.7152 * gg + 0.0722 * bb
        rr = luma + (rr - luma) * scale
        gg = luma + (gg - luma) * scale
        bb = luma + (bb - luma) * scale
        return [rr, gg, bb]
    luma = 0.2126 * rr + 0.7152 * gg + 0.0722 * bb
    return [
        luma + (rr - luma) * basic["saturation"],
        luma + (gg - luma) * basic["saturation"],
        luma + (bb - luma) * basic["saturation"],
    ]


def _apply_wheels(r: float, g: float, b: float, wheels: dict) -> list[float]:
    result = []
    for channel, value in zip(("r", "g", "b"), (r, g, b)):
        c = value + wheels["lift"][channel] + wheels["lift"]["m"]
        gexp = max(0.01, min(16.0, wheels["gamma"][channel] * wheels["gamma"]["m"]))
        c = max(c, 0.0) ** (1.0 / gexp)
        c = c * (wheels["gain"][channel] * wheels["gain"]["m"])
        result.append(_clamp01(c))
    return result


def _eval_curve(points: list[list[float]], x: float) -> float:
    value = _clamp01(x)
    if value <= points[0][0]:
        return _clamp01(points[0][1])
    for index in range(1, len(points)):
        if value <= points[index][0]:
            x0, y0 = points[index - 1]
            x1, y1 = points[index]
            span = x1 - x0
            t = (value - x0) / span if span > 0 else 0.0
            return _clamp01(y0 + (y1 - y0) * t)
    return _clamp01(points[-1][1])


def _apply_curves(r: float, g: float, b: float, curves: dict) -> list[float]:
    result = []
    for name, value in zip(("red", "green", "blue"), (r, g, b)):
        y = _eval_curve(curves[name], _clamp01(value))
        y = _eval_curve(curves["master"], y)
        result.append(_clamp01(y))
    return result


def _rgb_to_hsl(r: float, g: float, b: float) -> tuple[float, float, float]:
    mx, mn = max(r, g, b), min(r, g, b)
    delta = mx - mn
    lightness = (mx + mn) / 2.0
    hue = 0.0
    saturation = 0.0
    if delta > 0:
        saturation = (
            delta / max(mx + mn, 1e-10)
            if lightness <= 0.5
            else delta / max(2.0 - mx - mn, 1e-10)
        )
        if mx == r:
            hue = ((g - b) / delta) % 6.0
        elif mx == g:
            hue = (b - r) / delta + 2.0
        else:
            hue = (r - g) / delta + 4.0
        hue *= 60.0
        if hue < 0:
            hue += 360.0
    return hue, saturation, lightness


def _hsl_to_rgb(h: float, s: float, l: float) -> list[float]:
    hue = h % 360.0
    c = (1.0 - abs(2.0 * l - 1.0)) * s
    hp = hue / 60.0
    x = c * (1.0 - abs((hp % 2.0) - 1.0))
    if hp < 1.0:
        r, g, b = c, x, 0.0
    elif hp < 2.0:
        r, g, b = x, c, 0.0
    elif hp < 3.0:
        r, g, b = 0.0, c, x
    elif hp < 4.0:
        r, g, b = 0.0, x, c
    elif hp < 5.0:
        r, g, b = x, 0.0, c
    else:
        r, g, b = c, 0.0, x
    m = l - c / 2.0
    return [_clamp01(r + m), _clamp01(g + m), _clamp01(b + m)]


def _hsl_prep_curve_data(points: list[list[float]]) -> list[list[float]]:
    """Wrap periodic control points into one period and add the wrap copies."""
    out = []
    for x, y in points:
        if x < 0:
            out.append([x + 1.0, y])
        elif x >= 1:
            out.append([x - 1.0, y])
        else:
            out.append([x, y])
    out.sort(key=lambda point: point[0])
    tol = 2e-3
    x_span = out[-1][0] - out[0][0]
    for index in range(1, len(out)):
        if out[index][0] - out[index - 1][0] < x_span * tol:
            out[index][0] = out[index - 1][0] + x_span * tol
    last = out[-1]
    out.insert(0, [last[0] - 1.0, last[1]])
    first = out[1]
    out.append([first[0] + 1.0, first[1]])
    return out


def _hsl_estimate_slopes(points: list[list[float]]) -> list[float]:
    """Horizontal periodic hue-curve slopes (OpenColorIO EstimateHueSlopes)."""
    count = len(points)
    secants = []
    for index in range(count - 1):
        dx = points[index + 1][0] - points[index][0]
        dy = points[index + 1][1] - points[index][1]
        secants.append(dy / dx)
    if count == 2:
        return [secants[0], secants[0]]
    slopes = [0.0]
    for index in range(1, count - 1):
        denom = secants[index] + secants[index - 1]
        if abs(denom) < 1e-3:
            divisor = -1e-3 if denom < 0 else 1e-3
        else:
            divisor = denom
        slope = (2.0 * secants[index] * secants[index - 1]) / divisor
        if secants[index] * secants[index - 1] <= 0:
            slope = 0.0
        slopes.append(slope)
    slopes.append(0.5 * (3.0 * secants[count - 2] - slopes[count - 2]))
    slopes[0] = 0.5 * (3.0 * secants[0] - slopes[1])
    for index in range(count - 1):
        k = 0.2
        if abs(slopes[index]) > abs(slopes[index + 1]):
            k = 1.0 - k
        near_min = slopes[index] + k * (slopes[index + 1] - slopes[index])
        scale = 1.0
        if near_min != 0:
            scale = (0.75 * 2.0 * secants[index]) / near_min
        if scale < 1.0:
            slopes[index] *= scale
            slopes[index + 1] *= scale
    slopes[0] = slopes[count - 2]
    slopes[count - 1] = slopes[1]
    return slopes


def _hsl_calc_ksi(index: int, points: list[list[float]], slopes: list[float]) -> float:
    x0, y0 = points[index]
    x1, y1 = points[index + 1]
    k = 0.2
    dx = x1 - x0
    secant = (y1 - y0) / dx
    m0, m1 = slopes[index], slopes[index + 1]
    if secant < 0:
        m0, m1 = -slopes[index], -slopes[index + 1]
        secant = -secant
    x_mid = x0 + 0.5 * dx
    left_bnd = x0 + dx * k
    right_bnd = x1 - dx * k
    top_bnd, bottom_bnd = left_bnd, right_bnd
    m_min, m_max = m0, m1
    if m0 > m1:
        m_max, m_min = m0, m1
        top_bnd, bottom_bnd = right_bnd, left_bnd
    dm = m_max - m_min
    b = 1.0 - 0.5 * k
    b_high = m_min + b * dm
    b_low = m_min + (1.0 - b) * dm
    bbb = m_max * 4.0
    bb = m_max * 1.1
    rel_diff = dm / max(0.01, m_max)
    alpha = max(0.0, min((rel_diff - 0.05) / (0.75 - 0.05), 1.0))
    top_bnd = x_mid + alpha * (top_bnd - x_mid)
    bottom_bnd = x_mid + alpha * (bottom_bnd - x_mid)
    if secant >= bbb:
        return x_mid
    if secant > bb:
        return top_bnd + ((secant - bb) / (bbb - bb)) * (x_mid - top_bnd)
    if secant >= b_high:
        return top_bnd
    if secant > b_low and b_high != b_low:
        return bottom_bnd + ((secant - b_low) / (b_high - b_low)) * (top_bnd - bottom_bnd)
    return bottom_bnd


def _hsl_fit_periodic(points: list[list[float]], identity: float) -> dict | None:
    """Fit the periodic piecewise-quadratic curve through the band anchors."""
    if len(points) < 2 or all(y == identity for _, y in points):
        return None
    wrapped = _hsl_prep_curve_data(points)
    slopes = _hsl_estimate_slopes(wrapped)
    fit = {"knots": [wrapped[0][0]], "A": [], "B": [], "C": []}
    for index in range(len(wrapped) - 1):
        x0, y0 = wrapped[index]
        x1, y1 = wrapped[index + 1]
        dx = x1 - x0
        secant = (y1 - y0) / dx
        if abs((slopes[index] + slopes[index + 1]) - 2.0 * secant) <= 1e-5:
            fit["C"].append(y0)
            fit["B"].append(slopes[index])
            fit["A"].append(0.5 * (slopes[index + 1] - slopes[index]) / dx)
        else:
            ksi = _hsl_calc_ksi(index, wrapped, slopes)
            m_bar = (2.0 * secant - slopes[index + 1]
                     + ((slopes[index + 1] - slopes[index]) * (ksi - x0)) / (x1 - x0))
            eta = (m_bar - slopes[index]) / (ksi - x0)
            fit["C"].append(y0)
            fit["B"].append(slopes[index])
            fit["A"].append(0.5 * eta)
            fit["C"].append(y0 + slopes[index] * (ksi - x0)
                            + 0.5 * eta * (ksi - x0) * (ksi - x0))
            fit["B"].append(m_bar)
            fit["A"].append(0.5 * (slopes[index + 1] - m_bar) / (x1 - ksi))
            fit["knots"].append(ksi)
        fit["knots"].append(x1)
    return fit


def _hsl_eval_curve(fit: dict | None, x: float, identity: float) -> float:
    if fit is None:
        return identity
    knots, coefficients_a = fit["knots"], fit["A"]
    coefficients_b, coefficients_c = fit["B"], fit["C"]
    last = len(knots) - 1
    if x <= knots[0]:
        return (x - knots[0]) * coefficients_b[0] + coefficients_c[0]
    if x >= knots[last]:
        t = knots[last] - knots[last - 1]
        slope = 2.0 * coefficients_a[-1] * t + coefficients_b[-1]
        offs = (coefficients_a[-1] * t + coefficients_b[-1]) * t + coefficients_c[-1]
        return (x - knots[last]) * slope + offs
    index = 0
    while index < last - 1 and not x < knots[index + 1]:
        index += 1
    t = x - knots[index]
    return (coefficients_a[index] * t + coefficients_b[index]) * t + coefficients_c[index]


def _hsl_apply(r: float, g: float, b: float, hsl: dict) -> list[float]:
    if max(r, g, b) - min(r, g, b) <= 1e-10:
        return [r, g, b]
    h, s, l = _rgb_to_hsl(r, g, b)
    x = h / 360.0
    anchors = [HSL_CENTERS[band] / 360.0 for band in HSL_BANDS]
    hue_fit = _hsl_fit_periodic(
        [[anchor, hsl[band]["hue"] / 360.0] for band, anchor in zip(HSL_BANDS, anchors)], 0.0)
    sat_fit = _hsl_fit_periodic(
        [[anchor, 1.0 + hsl[band]["saturation"] / 100.0]
         for band, anchor in zip(HSL_BANDS, anchors)], 1.0)
    light_fit = _hsl_fit_periodic(
        [[anchor, hsl[band]["lightness"] / 100.0]
         for band, anchor in zip(HSL_BANDS, anchors)], 0.0)
    hue_delta = _hsl_eval_curve(hue_fit, x, 0.0)
    sat_gain = max(0.0, _hsl_eval_curve(sat_fit, x, 1.0))
    light_delta = _hsl_eval_curve(light_fit, x, 0.0)
    h = (h + hue_delta * 360.0) % 360.0
    s = _clamp01(s * sat_gain)
    l = _clamp01(l + light_delta)
    return _hsl_to_rgb(h, s, l)


def _apply_hsl(r: float, g: float, b: float, hsl: dict) -> list[float]:
    return _hsl_apply(r, g, b, hsl)


def _hsl_band_endpoint_pixel(color: tuple[int, int, int], grade: dict,
                             band: str) -> tuple[int, int, int]:
    """Apply only one band's anchor adjustment (the old hard-switch endpoint)."""
    r, g, b = (channel / 255.0 for channel in color)
    r, g, b = _apply_basic(r, g, b, grade)
    r, g, b = _apply_wheels(r, g, b, grade["wheels"])
    r, g, b = _apply_curves(r, g, b, grade["curves"])
    if max(r, g, b) - min(r, g, b) <= 1e-10:
        return tuple(_to_byte(channel) for channel in (r, g, b))
    h, s, l = _rgb_to_hsl(r, g, b)
    adjustment = grade["hsl"][band]
    h = (h + adjustment["hue"]) % 360.0
    s = _clamp01(s * (1.0 + adjustment["saturation"] / 100.0))
    l = _clamp01(l + adjustment["lightness"] / 100.0)
    return tuple(_to_byte(channel) for channel in _hsl_to_rgb(h, s, l))


def _hsl_hard_switch_pixel(color: tuple[int, int, int], grade: dict) -> tuple[int, int, int]:
    """The old nearest-band hard switch, kept only to measure the discontinuity."""
    r, g, b = (channel / 255.0 for channel in color)
    r, g, b = _apply_basic(r, g, b, grade)
    r, g, b = _apply_wheels(r, g, b, grade["wheels"])
    r, g, b = _apply_curves(r, g, b, grade["curves"])
    if max(r, g, b) - min(r, g, b) <= 1e-10:
        return tuple(_to_byte(channel) for channel in (r, g, b))
    h, s, l = _rgb_to_hsl(r, g, b)
    nearest = min(
        HSL_BANDS,
        key=lambda band: min(
            abs(h - HSL_CENTERS[band]), 360.0 - abs(h - HSL_CENTERS[band])),
    )
    return _hsl_band_endpoint_pixel(color, grade, nearest)


def _hue_color(hue: float, saturation: float = 0.85,
               lightness: float = 0.5) -> tuple[int, int, int]:
    return tuple(_to_byte(channel) for channel in
                 _hsl_to_rgb(hue % 360.0, saturation, lightness))


def _apply_lut_1d(r: float, g: float, b: float, rows: list[tuple[float, float, float]],
                  strength: float) -> list[float]:
    size = len(rows)
    result = []
    for channel, value in enumerate((r, g, b)):
        normalized = max(0.0, min(1.0, value))
        position = normalized * (size - 1)
        low = int(math.floor(position))
        high = min(size - 1, low + 1)
        t = position - low
        mapped = rows[low][channel] + (rows[high][channel] - rows[low][channel]) * t
        result.append(value + (mapped - value) * strength)
    return result


def _to_byte(value: float) -> int:
    return max(0, min(255, int(math.floor(value * 255.0 + 0.5))))


def _reference_pixel(rgb: tuple[int, int, int], grade: dict,
                     lut_rows: list[tuple[float, float, float]] | None = None,
                     lut_strength: float = 1.0) -> tuple[int, int, int]:
    r, g, b = (channel / 255.0 for channel in rgb)
    r, g, b = _apply_basic(r, g, b, grade)
    if grade.get("version") == 3:
        r, g, b = _apply_wheels(r, g, b, grade["wheels"])
        r, g, b = _apply_curves(r, g, b, grade["curves"])
        r, g, b = _apply_hsl(r, g, b, grade["hsl"])
    if lut_rows is not None:
        r, g, b = _apply_lut_1d(r, g, b, lut_rows, lut_strength)
    return tuple(_to_byte(channel) for channel in (r, g, b))


def _v2_basic(**overrides: float) -> dict[str, float]:
    basic = dict(V2_BASIC_DEFAULTS)
    basic.update(overrides)
    return basic


def _compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def test_v3_parse_acceptance_canonical_and_rejection():
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    import webui.server as web_server

    default_grade = _v3_grade()
    minimal = {key: default_grade[key] for key in ("version", "basic", "wheels", "curves", "hsl")}
    full = _with_wheels(
        _with_curve(
            _with_curve(
                _with_curve(
                    _with_curve(
                        _with_hsl(
                            _with_hsl(default_grade, "red", 20.0, -30.0, 5.0),
                            "blue", -15.0, 25.0, -10.0),
                        "master", [[0.0, 0.0], [0.4, 0.55], [1.0, 1.0]]),
                    "red", [[0.0, 0.1], [1.0, 0.9]]),
                "green", [[0.0, 0.0], [0.5, 0.25], [1.0, 1.0]]),
            "blue", [[0.0, 0.25], [0.5, 0.25], [1.0, 0.75]]),
        {"r": 0.05, "g": -0.02, "b": 0.01, "m": 0.03},
        {"r": 1.5, "g": 0.8, "b": 1.2, "m": 1.1},
        {"r": 1.1, "g": 0.9, "b": 1.05, "m": 0.95},
    )
    full["exposure_domain"] = "linear"
    full["basic"]["exposure_ev"] = 0.5
    full["lut"] = {"asset_id": "lut-1", "strength": 0.5}
    lut_default_strength = _v3_grade()
    lut_default_strength["lut"] = {"asset_id": "lut-2"}
    curves_32 = _v3_grade()
    curves_32["curves"]["master"] = [[index / 31.0, index / 31.0] for index in range(32)]
    accepted = {
        "minimal": minimal,
        "full": full,
        "lut_default_strength": lut_default_strength,
        "curves_32": curves_32,
        "v1_default": {"version": 1},
        "v1_basic": {"version": 1, "basic": {"exposure_ev": 1.0}},
        "v2_display": {"version": 2, "basic": _v2_basic(blacks=10)},
        "v2_linear": {"version": 2, "exposure_domain": "linear", "basic": _v2_basic(highlights=-20)},
    }

    rejected: dict[str, str] = {}

    def add_invalid(name: str, mutate) -> None:
        grade = _v3_grade()
        mutate(grade)
        rejected[name] = _compact(grade)

    def set_top(key: str, value) -> None:
        def mutate(grade):
            grade[key] = value
        return mutate

    def set_basic(key: str, value) -> None:
        def mutate(grade):
            grade["basic"][key] = value
        return mutate

    def set_wheel(wheel: str, channel: str, value) -> None:
        def mutate(grade):
            grade["wheels"][wheel][channel] = value
        return mutate

    def set_curve(name: str, value) -> None:
        def mutate(grade):
            grade["curves"][name] = value
        return mutate

    def set_band(band: str, field: str, value) -> None:
        def mutate(grade):
            grade["hsl"][band][field] = value
        return mutate

    # Version, top-level keys, space, exposure domain.
    for name, value in (
        ("version_true", True), ("version_string", "3"), ("version_float", 3.5),
        ("version_four", 4), ("version_zero", 0), ("version_negative", -3),
    ):
        add_invalid(name, set_top("version", value))
    add_invalid("unknown_top", set_top("extra", 1))
    add_invalid("unknown_top_nested_object", set_top("second_render", {}))
    for name, value in (
        ("space_srgb", "sRGB"), ("space_null", None), ("space_empty", ""),
        ("space_number", 0), ("space_false", False),
    ):
        add_invalid(name, set_top("space", value))
    for name, value in (
        ("domain_aces", "aces"), ("domain_null", None), ("domain_empty", ""),
        ("domain_number", 1), ("domain_false", False), ("domain_upper", "Linear"),
    ):
        add_invalid(name, set_top("exposure_domain", value))
    for section in ("basic", "wheels", "curves", "hsl"):
        add_invalid("missing_" + section, lambda grade, key=section: grade.pop(key))

    # Basic section.
    add_invalid("basic_list", set_top("basic", []))
    add_invalid("basic_null", set_top("basic", None))
    add_invalid("basic_string", set_top("basic", "basic"))
    add_invalid("basic_missing_blacks", lambda grade: grade["basic"].pop("blacks"))
    add_invalid("basic_unknown", set_basic("midtones", 1))
    add_invalid("basic_bool", set_basic("exposure_ev", True))
    add_invalid("basic_numeric_string", set_basic("contrast", "1.0"))
    add_invalid("basic_nan", set_basic("exposure_ev", float("nan")))
    add_invalid("basic_infinity", set_basic("contrast", float("inf")))
    for key, value in (
        ("exposure_ev", 5.01), ("exposure_ev", -5.01), ("contrast", -0.01),
        ("contrast", 4.01), ("temperature_shift", 100.1), ("temperature_shift", -100.1),
        ("tint_shift", 100.1), ("saturation", 4.01), ("saturation", -0.01),
        ("vibrance", 100.1), ("highlights", -100.1), ("shadows", 101),
        ("whites", -101), ("blacks", 101),
    ):
        add_invalid(f"basic_range_{key}_{value}", set_basic(key, value))

    # Wheels section.
    add_invalid("wheels_list", set_top("wheels", []))
    add_invalid("wheels_missing_lift", lambda grade: grade["wheels"].pop("lift"))
    add_invalid("wheels_missing_gamma", lambda grade: grade["wheels"].pop("gamma"))
    add_invalid("wheels_missing_gain", lambda grade: grade["wheels"].pop("gain"))
    add_invalid("wheels_unknown", lambda grade: grade["wheels"].update({"offset": {}}))
    add_invalid("wheels_lift_list", lambda grade: grade["wheels"].update({"lift": []}))
    add_invalid("wheels_lift_missing_m", lambda grade: grade["wheels"]["lift"].pop("m"))
    add_invalid("wheels_lift_unknown", lambda grade: grade["wheels"]["lift"].update({"a": 0}))
    add_invalid("wheels_lift_bool", set_wheel("lift", "r", True))
    add_invalid("wheels_lift_string", set_wheel("lift", "g", "0.1"))
    add_invalid("wheels_lift_high", set_wheel("lift", "b", 1.01))
    add_invalid("wheels_lift_low", set_wheel("lift", "m", -1.01))
    add_invalid("wheels_lift_nan", set_wheel("lift", "r", float("nan")))
    add_invalid("wheels_gamma_low", set_wheel("gamma", "r", 0.009))
    add_invalid("wheels_gamma_high", set_wheel("gamma", "g", 4.01))
    add_invalid("wheels_gamma_bool", set_wheel("gamma", "b", False))
    add_invalid("wheels_gain_low", set_wheel("gain", "r", -0.01))
    add_invalid("wheels_gain_high", set_wheel("gain", "m", 4.01))
    add_invalid("wheels_gain_inf", set_wheel("gain", "g", float("inf")))

    # Curves section.
    add_invalid("curves_list", set_top("curves", []))
    add_invalid("curves_missing_master", lambda grade: grade["curves"].pop("master"))
    add_invalid("curves_missing_blue", lambda grade: grade["curves"].pop("blue"))
    add_invalid("curves_unknown", lambda grade: grade["curves"].update({"luma": []}))
    add_invalid("curve_not_array", set_curve("master", {}))
    add_invalid("curve_one_point", set_curve("master", [[0.0, 0.0]]))
    add_invalid("curve_33_points", set_curve(
        "master", [[index / 32.0, index / 32.0] for index in range(33)]))
    add_invalid("curve_point_length_3", set_curve("master", [[0.0, 0.0, 0.0], [1.0, 1.0]]))
    add_invalid("curve_point_length_1", set_curve("master", [[0.0], [1.0, 1.0]]))
    add_invalid("curve_point_object", set_curve("master", [{"x": 0.0, "y": 0.0}, [1.0, 1.0]]))
    add_invalid("curve_point_bool", set_curve("master", [[False, 0.0], [1.0, 1.0]]))
    add_invalid("curve_point_string", set_curve("master", [["0", 0.0], [1.0, 1.0]]))
    add_invalid("curve_point_nan", set_curve("master", [[0.0, float("nan")], [1.0, 1.0]]))
    add_invalid("curve_point_inf", set_curve("master", [[0.0, 0.0], [1.0, float("inf")]]))
    add_invalid("curve_x_high", set_curve("master", [[0.0, 0.0], [1.1, 1.0]]))
    add_invalid("curve_y_low", set_curve("master", [[0.0, 0.0], [1.0, -0.1]]))
    add_invalid("curve_x_not_start_zero", set_curve("master", [[0.1, 0.0], [1.0, 1.0]]))
    add_invalid("curve_x_not_end_one", set_curve("master", [[0.0, 0.0], [0.9, 1.0]]))
    add_invalid("curve_x_duplicate", set_curve(
        "master", [[0.0, 0.0], [0.5, 0.5], [0.5, 0.6], [1.0, 1.0]]))
    add_invalid("curve_x_decreasing", set_curve(
        "master", [[0.0, 0.0], [0.6, 0.6], [0.4, 0.7], [1.0, 1.0]]))
    add_invalid("curve_y_decreasing", set_curve(
        "master", [[0.0, 0.0], [0.5, 0.6], [0.7, 0.5], [1.0, 1.0]]))
    add_invalid("red_curve_y_decreasing", set_curve(
        "red", [[0.0, 0.0], [0.5, 0.8], [1.0, 0.7]]))
    add_invalid("curve_nested_wrong_shape", set_curve("green", [[0.0, 0.0], [1.0]]))

    # HSL section.
    add_invalid("hsl_list", set_top("hsl", []))
    add_invalid("hsl_missing_red", lambda grade: grade["hsl"].pop("red"))
    add_invalid("hsl_missing_magenta", lambda grade: grade["hsl"].pop("magenta"))
    add_invalid("hsl_unknown_band", lambda grade: grade["hsl"].update({"pink": {"hue": 0}}))
    add_invalid("hsl_band_not_object", lambda grade: grade["hsl"].update({"red": []}))
    add_invalid("hsl_band_missing_lightness", lambda grade: grade["hsl"]["red"].pop("lightness"))
    add_invalid("hsl_band_unknown", lambda grade: grade["hsl"]["red"].update({"alpha": 1}))
    add_invalid("hsl_hue_bool", set_band("red", "hue", True))
    add_invalid("hsl_hue_string", set_band("red", "hue", "10"))
    add_invalid("hsl_hue_high", set_band("red", "hue", 180.1))
    add_invalid("hsl_hue_low", set_band("red", "hue", -180.1))
    add_invalid("hsl_saturation_high", set_band("green", "saturation", 100.1))
    add_invalid("hsl_saturation_low", set_band("green", "saturation", -100.1))
    add_invalid("hsl_lightness_high", set_band("blue", "lightness", 100.1))
    add_invalid("hsl_lightness_low", set_band("blue", "lightness", -100.1))
    add_invalid("hsl_hue_nan", set_band("cyan", "hue", float("nan")))
    add_invalid("hsl_saturation_inf", set_band("cyan", "saturation", float("inf")))

    # LUT.
    for name, value in (
        ("lut_string", "lut"), ("lut_number", 1), ("lut_list", []),
        ("lut_unknown_key", {"asset_id": "a", "extra": 1}),
        ("lut_missing_asset", {"strength": 0.5}),
        ("lut_asset_empty", {"asset_id": ""}),
        ("lut_asset_leading_dash", {"asset_id": "-abc"}),
        ("lut_asset_leading_dot", {"asset_id": ".abc"}),
        ("lut_asset_space", {"asset_id": "a b"}),
        ("lut_asset_long", {"asset_id": "a" * 129}),
        ("lut_strength_bool", {"asset_id": "a", "strength": True}),
        ("lut_strength_string", {"asset_id": "a", "strength": "0.5"}),
        ("lut_strength_low", {"asset_id": "a", "strength": -0.1}),
        ("lut_strength_high", {"asset_id": "a", "strength": 1.1}),
        ("lut_strength_nan", {"asset_id": "a", "strength": float("nan")}),
    ):
        add_invalid(name, set_top("lut", value))

    # Non-standard JSON literals and malformed JSON.
    rejected["raw_nan_literal"] = _compact(_v3_grade()).replace("0.0", "NaN", 1)
    rejected["raw_infinity_literal"] = _compact(_v3_grade()).replace("0.0", "Infinity", 1)
    rejected["malformed_json"] = '{"version":3'

    # v1/v2 acceptance/rejection unchanged.
    rejected["v1_with_v2_key"] = _compact({"version": 1, "basic": {"vibrance": 10}})
    rejected["v1_with_domain"] = _compact({"version": 1, "exposure_domain": "linear"})
    rejected["v1_with_v3_section"] = _compact({"version": 1, "wheels": WHEEL_DEFAULTS})
    rejected["v2_with_wheels"] = _compact({
        "version": 2, "basic": _v2_basic(), "wheels": WHEEL_DEFAULTS})
    rejected["v2_missing_basic"] = '{"version":2}'
    rejected["v2_partial_basic"] = _compact({
        "version": 2, "basic": {key: value for key, value in _v2_basic().items()
                                 if key != "blacks"}})
    rejected["v2_bool_control"] = _compact({"version": 2, "basic": _v2_basic(blacks=True)})
    # Existing v2 runtime test expects a v3 header without v3 sections rejected.
    rejected["v3_only_basic"] = _compact({"version": 3, "basic": _v2_basic()})

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page()
            try:
                await page.goto(
                    f"http://127.0.0.1:{server.server_port}/static/film-runtime.html",
                    wait_until="load",
                )
                return await page.evaluate("""(cases) => {
                  const result = {accepted: {}, rejected: {}};
                  for (const [name, value] of Object.entries(cases.accepted)) {
                    try {
                      result.accepted[name] = window.FilmGrade.parseGrade(JSON.stringify(value));
                    } catch (error) {
                      result.accepted[name] = {__error: error.code || String(error)};
                    }
                  }
                  for (const [name, text] of Object.entries(cases.rejected)) {
                    try {
                      window.FilmGrade.parseGrade(text);
                      result.rejected[name] = 'accepted';
                    } catch (error) {
                      result.rejected[name] = error.code || String(error);
                    }
                  }
                  return result;
                }""", {"accepted": accepted, "rejected": rejected})
            finally:
                await browser.close()

    try:
        result = asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    for name in accepted:
        assert "__error" not in result["accepted"][name], (
            name, result["accepted"][name])
    parsed = result["accepted"]
    expected_minimal = _v3_grade()
    expected_minimal.pop("space")
    expected_minimal.pop("exposure_domain")
    expected_minimal.pop("lut")
    expected_minimal.update({
        "space": "rec709", "exposure_domain": "display", "lut": None,
    })
    assert parsed["minimal"] == expected_minimal
    assert parsed["full"] == full
    assert parsed["lut_default_strength"]["lut"] == {"asset_id": "lut-2", "strength": 1}
    assert len(parsed["curves_32"]["curves"]["master"]) == 32
    assert parsed["v1_default"]["version"] == 1
    assert parsed["v1_default"]["basic"] == BASIC_DEFAULTS
    assert parsed["v1_default"]["lut"] is None
    assert parsed["v1_basic"]["basic"]["exposure_ev"] == 1
    assert parsed["v2_display"]["version"] == 2
    assert parsed["v2_display"]["exposure_domain"] == "display"
    assert sorted(parsed["v2_display"]["basic"]) == sorted(V2_BASIC_DEFAULTS)
    assert parsed["v2_linear"]["exposure_domain"] == "linear"
    for name in rejected:
        assert result["rejected"][name] == "INVALID_GRADE", (
            name, result["rejected"][name])


def test_v3_is_neutral_and_v1_v2_neutrality_unchanged():
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    import webui.server as web_server

    cases: dict[str, dict] = {"v3_display": _v3_grade()}
    linear_neutral = _v3_grade()
    linear_neutral["exposure_domain"] = "linear"
    cases["v3_linear_zero"] = linear_neutral
    linear_exposed = copy.deepcopy(linear_neutral)
    linear_exposed["basic"]["exposure_ev"] = 0.5
    cases["v3_linear_exposed"] = linear_exposed
    with_lut = _v3_grade()
    with_lut["lut"] = {"asset_id": "lut-a", "strength": 1.0}
    cases["v3_lut"] = with_lut
    cases["v3_curves_identity_multipoint"] = _with_curve(
        _v3_grade(), "master", [[0.0, 0.0], [0.25, 0.25], [1.0, 1.0]])
    cases["v3_curve_non_identity"] = _with_curve(
        _v3_grade(), "master", [[0.0, 0.0], [0.5, 0.51], [1.0, 1.0]])
    cases["v3_lift"] = _with_wheels(
        _v3_grade(), {"r": 0.01}, {}, {})
    cases["v3_gamma"] = _with_wheels(
        _v3_grade(), {}, {"g": 1.01}, {})
    cases["v3_gain"] = _with_wheels(
        _v3_grade(), {}, {}, {"b": 0.99})
    cases["v3_hsl_hue"] = _with_hsl(_v3_grade(), "red", hue=1.0)
    cases["v3_hsl_sat"] = _with_hsl(_v3_grade(), "green", saturation=1.0)
    cases["v3_hsl_light"] = _with_hsl(_v3_grade(), "blue", lightness=1.0)
    cases["v3_basic_vibrance"] = copy.deepcopy(_v3_grade())
    cases["v3_basic_vibrance"]["basic"]["vibrance"] = 1.0
    cases["v3_basic_saturation"] = copy.deepcopy(_v3_grade())
    cases["v3_basic_saturation"]["basic"]["saturation"] = 1.01
    cases["v3_basic_exposure"] = copy.deepcopy(_v3_grade())
    cases["v3_basic_exposure"]["basic"]["exposure_ev"] = 0.1
    cases["v1_default"] = {"version": 1}
    cases["v1_exposed"] = {"version": 1, "basic": {"exposure_ev": 1.0}}
    cases["v2_default_display"] = {"version": 2, "basic": _v2_basic()}
    v2_linear = {"version": 2, "exposure_domain": "linear", "basic": _v2_basic()}
    cases["v2_linear_zero"] = v2_linear
    cases["v2_vibrance"] = {"version": 2, "basic": _v2_basic(vibrance=5)}
    expected = {
        "v3_display": True,
        "v3_linear_zero": True,
        "v3_linear_exposed": False,
        "v3_lut": False,
        "v3_curves_identity_multipoint": True,
        "v3_curve_non_identity": False,
        "v3_lift": False,
        "v3_gamma": False,
        "v3_gain": False,
        "v3_hsl_hue": False,
        "v3_hsl_sat": False,
        "v3_hsl_light": False,
        "v3_basic_vibrance": False,
        "v3_basic_saturation": False,
        "v3_basic_exposure": False,
        "v1_default": True,
        "v1_exposed": False,
        "v2_default_display": True,
        # Existing v2 runtime behavior: any non-display exposure_domain is
        # non-neutral even with exposure_ev 0.
        "v2_linear_zero": False,
        "v2_vibrance": False,
    }

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page()
            try:
                await page.goto(
                    f"http://127.0.0.1:{server.server_port}/static/film-runtime.html",
                    wait_until="load",
                )
                return await page.evaluate("""(cases) => {
                  const result = {};
                  for (const [name, value] of Object.entries(cases)) {
                    try {
                      const grade = window.FilmGrade.parseGrade(JSON.stringify(value));
                      result[name] = window.FilmGrade.isNeutral(grade);
                    } catch (error) {
                      result[name] = 'ERROR:' + (error.code || String(error));
                    }
                  }
                  return result;
                }""", cases)
            finally:
                await browser.close()

    try:
        result = asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert result == expected, result


def test_v3_neutral_pixels_and_v1_v2_regression_unchanged():
    pytest.importorskip("playwright.async_api")

    media = _cells_png_data_uri()
    v3_neutral = _v3_grade()
    v3_linear_neutral = _v3_grade()
    v3_linear_neutral["exposure_domain"] = "linear"
    v3_identity_curve = _with_curve(
        _v3_grade(), "master",
        [[0.0, 0.0], [0.25, 0.25], [0.5, 0.5], [1.0, 1.0]])
    v1_grade = {"version": 1, "basic": {"exposure_ev": 1.0}}
    v2_display = {"version": 2, "exposure_domain": "display",
                  "basic": _v2_basic(exposure_ev=1.0)}
    v2_linear = {"version": 2, "exposure_domain": "linear",
                 "basic": _v2_basic(exposure_ev=1.0)}
    fixtures = {
        "v3r-neutral-raw": _grade_payload(media, None, "v3r-neutral-raw"),
        "v3r-neutral-display": _grade_payload(media, v3_neutral, "v3r-neutral-display"),
        "v3r-neutral-linear": _grade_payload(media, v3_linear_neutral, "v3r-neutral-linear"),
        "v3r-neutral-curve": _grade_payload(media, v3_identity_curve, "v3r-neutral-curve"),
        "v3r-v1-exp": _grade_payload(media, v1_grade, "v3r-v1-exp"),
        "v3r-v2-display": _grade_payload(media, v2_display, "v3r-v2-display"),
        "v3r-v2-linear": _grade_payload(media, v2_linear, "v3r-v2-linear"),
    }
    payloads = list(fixtures.values())
    webgl = _capture(payloads, ["--no-sandbox"])
    cpu = _capture(payloads, ["--no-sandbox", "--disable-webgl", "--disable-gpu"])

    expected_v1 = {
        point: _reference_pixel(color, v1_grade)
        for point, color in zip(CELL_POINTS, CELL_COLORS)
    }
    expected_v2_display = {
        point: _reference_pixel(color, v2_display)
        for point, color in zip(CELL_POINTS, CELL_COLORS)
    }
    expected_v2_linear = {
        point: _reference_pixel(color, v2_linear)
        for point, color in zip(CELL_POINTS, CELL_COLORS)
    }
    for layer_name, layer in (("webgl", webgl), ("cpu", cpu)):
        baseline = _pixels(layer["v3r-neutral-raw"])
        for revision in ("v3r-neutral-display", "v3r-neutral-linear", "v3r-neutral-curve"):
            neutral_pixels = _pixels(layer[revision])
            assert neutral_pixels == baseline, (layer_name, revision, neutral_pixels, baseline)
        v1_pixels = _pixels(layer["v3r-v1-exp"])
        v2_display_pixels = _pixels(layer["v3r-v2-display"])
        v2_linear_pixels = _pixels(layer["v3r-v2-linear"])
        for point in CELL_POINTS:
            assert v1_pixels[point] == pytest.approx(expected_v1[point], abs=2), (
                layer_name, point, v1_pixels[point], expected_v1[point])
            assert v2_display_pixels[point] == pytest.approx(
                expected_v2_display[point], abs=2), (
                layer_name, point, v2_display_pixels[point], expected_v2_display[point])
            assert v2_linear_pixels[point] == pytest.approx(
                expected_v2_linear[point], abs=3), (
                layer_name, point, v2_linear_pixels[point], expected_v2_linear[point])
            assert v2_display_pixels[point] == pytest.approx(v1_pixels[point], abs=1), (
                layer_name, point, v1_pixels[point], v2_display_pixels[point])
        assert any(
            abs(a - b) > 2
            for a, b in zip(v2_linear_pixels[MID_CELL], v2_display_pixels[MID_CELL])
        ), (layer_name, v2_linear_pixels[MID_CELL], v2_display_pixels[MID_CELL])
    max_diff = 0
    for revision in fixtures:
        gl_pixels, cpu_pixels = _pixels(webgl[revision]), _pixels(cpu[revision])
        for point in CELL_POINTS:
            for channel in range(3):
                max_diff = max(max_diff, abs(gl_pixels[point][channel] - cpu_pixels[point][channel]))
    assert max_diff <= 1, max_diff


def _fixture_grades() -> dict[str, tuple[dict, list | None, float]]:
    hsl_all = _v3_grade()
    adjustments = {
        "red": (20.0, -30.0, 5.0),
        "orange": (-15.0, 40.0, -5.0),
        "yellow": (10.0, 20.0, 8.0),
        "green": (-25.0, -20.0, 10.0),
        "cyan": (30.0, 60.0, -10.0),
        "blue": (-35.0, -50.0, 12.0),
        "purple": (15.0, 25.0, -8.0),
        "magenta": (-20.0, -40.0, 6.0),
    }
    for band, values in adjustments.items():
        hsl_all = _with_hsl(hsl_all, band, *values)
    hsl_nearest = _with_hsl(
        _with_hsl(_v3_grade(), "orange", 70.0, 20.0, 5.0),
        "magenta", -70.0, -40.0, -5.0)
    hsl_saturation_lightness = _with_hsl(
        _with_hsl(
            _with_hsl(
                _with_hsl(
                    _with_hsl(_v3_grade(), "red", lightness=-60.0),
                    "yellow", lightness=60.0),
                "blue", saturation=-100.0),
            "green", saturation=100.0),
        "cyan", hue=120.0)

    curves_master = _with_curve(
        _v3_grade(), "master",
        [[0.0, 0.0], [0.2, 0.15], [0.5, 0.6], [0.8, 0.9], [1.0, 1.0]])
    curves_channels = _with_curve(
        _with_curve(
            _with_curve(
                _v3_grade(), "red", [[0.0, 0.1], [1.0, 0.9]]),
            "green", [[0.0, 0.0], [0.5, 0.25], [1.0, 1.0]]),
        "blue", [[0.0, 0.25], [0.5, 0.25], [1.0, 0.75]])
    curves_analytic = _with_curve(
        _v3_grade(), "master", [[0.0, 0.0], [0.5, 0.7], [1.0, 1.0]])
    wheels_lift = _with_wheels(
        _v3_grade(), {"r": 0.15, "g": -0.05, "b": 0.08, "m": 0.04}, {}, {})
    wheels_gamma = _with_wheels(
        _v3_grade(), {}, {"r": 2.0, "g": 0.5, "b": 1.5, "m": 1.2}, {})
    wheels_gain = _with_wheels(
        _v3_grade(), {}, {}, {"r": 1.4, "g": 0.7, "b": 0.9, "m": 0.8})
    wheels_combined = _with_wheels(
        _v3_grade(),
        {"r": 0.08, "g": -0.04, "b": 0.03, "m": 0.02},
        {"r": 1.6, "g": 0.7, "b": 1.2, "m": 1.1},
        {"r": 1.25, "g": 0.8, "b": 1.1, "m": 0.95},
    )
    combined_plain = copy.deepcopy(wheels_combined)
    combined_plain["curves"] = copy.deepcopy(curves_master["curves"])
    combined_plain["curves"]["red"] = copy.deepcopy(curves_channels["curves"]["red"])
    combined_plain["curves"]["green"] = copy.deepcopy(curves_channels["curves"]["green"])
    combined_plain["curves"]["blue"] = copy.deepcopy(curves_channels["curves"]["blue"])
    combined_plain["hsl"] = copy.deepcopy(hsl_all["hsl"])
    combined_lut = copy.deepcopy(combined_plain)
    combined_lut["lut"] = {"asset_id": "lut-invert", "strength": 0.5}
    basic_display = _v3_grade()
    basic_display["basic"].update({
        "exposure_ev": 0.5, "contrast": 1.2, "temperature_shift": 20.0,
        "tint_shift": -10.0, "saturation": 1.3, "vibrance": 40.0,
        "highlights": 20.0, "shadows": -20.0, "whites": 10.0, "blacks": -10.0,
    })
    basic_linear = copy.deepcopy(basic_display)
    basic_linear["exposure_domain"] = "linear"
    basic_linear["basic"]["exposure_ev"] = 0.75
    wheels_gamma_clamp = _with_wheels(
        _v3_grade(), {}, {"r": 0.01, "g": 4.0, "b": 1.5, "m": 0.01}, {})
    curves_32 = _with_curve(
        _v3_grade(), "master",
        [[index / 31.0, (index / 31.0) ** 2] for index in range(32)])
    return {
        "basic_display": (basic_display, None, 1.0),
        "basic_linear": (basic_linear, None, 1.0),
        "wheels_lift": (wheels_lift, None, 1.0),
        "wheels_gamma": (wheels_gamma, None, 1.0),
        "wheels_gamma_clamp": (wheels_gamma_clamp, None, 1.0),
        "wheels_gain": (wheels_gain, None, 1.0),
        "wheels_combined": (wheels_combined, None, 1.0),
        "curves_master": (curves_master, None, 1.0),
        "curves_channels": (curves_channels, None, 1.0),
        "curves_analytic": (curves_analytic, None, 1.0),
        "curves_32": (curves_32, None, 1.0),
        "hsl_all": (hsl_all, None, 1.0),
        "hsl_nearest": (hsl_nearest, None, 1.0),
        "hsl_saturation_lightness": (hsl_saturation_lightness, None, 1.0),
        "combined_plain": (combined_plain, None, 1.0),
        "combined_lut": (combined_lut, LUT_ROWS, 0.5),
    }


def test_v3_wheels_curves_hsl_combined_reference_and_parity():
    pytest.importorskip("playwright.async_api")

    media = _cells_png_data_uri()
    lut_url = "data:text/plain," + LUT_TEXT.replace("\n", "%0A").replace(" ", "%20")
    lut_sha = hashlib.sha256(LUT_TEXT.encode("utf-8")).hexdigest()
    fixture_grades = _fixture_grades()
    payloads = [_grade_payload(media, None, "v3r-baseline")]
    for name, (grade, lut_rows, strength) in fixture_grades.items():
        lut = grade.get("lut")
        payloads.append(_grade_payload(
            media, grade, "v3r-" + name,
            lut_url=lut_url if lut else "",
            lut_sha=lut_sha if lut else "",
        ))
    webgl = _capture(payloads, ["--no-sandbox"])
    cpu = _capture(payloads, ["--no-sandbox", "--disable-webgl", "--disable-gpu"])

    max_diff = 0
    for layer in (webgl, cpu):
        baseline = _pixels(layer["v3r-baseline"])
        for point, color in zip(CELL_POINTS, CELL_COLORS):
            assert baseline[point] == pytest.approx(color, abs=2), (
                point, baseline[point], color)
        for name, (grade, lut_rows, strength) in fixture_grades.items():
            actual = _pixels(layer["v3r-" + name])
            expected = {
                point: _reference_pixel(color, grade, lut_rows, strength)
                for point, color in zip(CELL_POINTS, CELL_COLORS)
            }
            for point in CELL_POINTS:
                assert actual[point] == pytest.approx(expected[point], abs=3), (
                    name, point, actual[point], expected[point])
            assert any(actual[point] != baseline[point] for point in CELL_POINTS), (
                name, "fixture did not change any pixel")
            if name in ("hsl_all", "hsl_nearest", "hsl_saturation_lightness"):
                for point in ACHROMATIC_CELLS:
                    assert actual[point] == pytest.approx(baseline[point], abs=1), (
                        name, point, actual[point], baseline[point])

    for name in fixture_grades:
        gl_pixels = _pixels(webgl["v3r-" + name])
        cpu_pixels = _pixels(cpu["v3r-" + name])
        for point in CELL_POINTS:
            for channel in range(3):
                max_diff = max(
                    max_diff,
                    abs(gl_pixels[point][channel] - cpu_pixels[point][channel]),
                )
    assert max_diff <= 1, max_diff

    # Independent analytic check for the piecewise-linear curve contract:
    # master [[0,0],[0.5,0.7],[1,1]] applied to (128,64,32) gives (179,90,45).
    analytic_gl = _pixels(webgl["v3r-curves_analytic"])[MID_CELL]
    analytic_cpu = _pixels(cpu["v3r-curves_analytic"])[MID_CELL]
    assert analytic_gl == pytest.approx((179, 90, 45), abs=2), analytic_gl
    assert analytic_cpu == pytest.approx((179, 90, 45), abs=2), analytic_cpu

    # Continuous periodic curves: orange/magenta adjustments reach neighboring
    # hues smoothly, while an exact anchor (cell8 is hue 270, purple) keeps the
    # contract anchor value and is untouched by magenta.
    nearest_gl = _pixels(webgl["v3r-hsl_nearest"])
    nearest_cpu = _pixels(cpu["v3r-hsl_nearest"])
    for pixels in (nearest_gl, nearest_cpu):
        assert pixels["cell2"] != pytest.approx(CELL_COLORS[2], abs=2)  # orange changes
        assert pixels["cell1"] != pytest.approx(CELL_COLORS[1], abs=2)  # cross-band from orange
        assert pixels["cell9"] != pytest.approx(CELL_COLORS[9], abs=2)  # magenta changes
        assert pixels["cell8"] == pytest.approx(CELL_COLORS[8], abs=2)  # purple anchor unchanged


def _hsl_grade(values: dict[str, tuple[float, float, float]]) -> dict:
    grade = _v3_grade()
    for band in HSL_BANDS:
        hue, saturation, lightness = values.get(band, (0.0, 0.0, 0.0))
        grade["hsl"][band] = {
            "hue": float(hue), "saturation": float(saturation), "lightness": float(lightness),
        }
    return grade


def test_v3_hsl_periodic_curves_continuous_wrap_and_anchors():
    pytest.importorskip("playwright.async_api")

    magnitudes = (25.0, 35.0, 12.0)
    alternating_bands = {}
    for index, band in enumerate(HSL_BANDS):
        sign = 1.0 if index % 2 == 0 else -1.0
        alternating_bands[band] = tuple(sign * value for value in magnitudes)
    alternating_grade = _hsl_grade(alternating_bands)

    # Old nearest-band switches sit halfway between anchors; anchors themselves
    # must also be smooth because the new influence curves are C1 there.
    switch_midpoints = [15.0, 45.0, 90.0, 150.0, 210.0, 255.0, 285.0, 330.0]
    boundary_pairs = [
        (_hue_color(midpoint - 1.0), _hue_color(midpoint + 1.0))
        for midpoint in switch_midpoints
    ]
    anchor_centers = [HSL_CENTERS[band] for band in HSL_BANDS]
    anchor_neighbor_pairs = [
        (_hue_color((center - 1.0) % 360.0), _hue_color((center + 1.0) % 360.0))
        for center in anchor_centers
    ]

    mid_grade = _hsl_grade({
        "red": (50.0, 60.0, 15.0), "orange": (-50.0, -60.0, -15.0),
        "yellow": (40.0, 50.0, 10.0), "green": (-40.0, -50.0, -10.0),
        "cyan": (30.0, 40.0, 8.0), "blue": (-30.0, -40.0, -8.0),
        "purple": (20.0, 30.0, 6.0), "magenta": (-20.0, -30.0, -6.0),
    })
    gap_pairs = [
        ("red", "orange", 15.0), ("orange", "yellow", 45.0),
        ("yellow", "green", 90.0), ("green", "cyan", 150.0),
        ("cyan", "blue", 210.0), ("blue", "purple", 255.0),
        ("purple", "magenta", 285.0), ("magenta", "red", 330.0),
    ]
    midgap_colors = [_hue_color(midpoint) for _, _, midpoint in gap_pairs]

    wrap_grade = _hsl_grade({
        "red": (40.0, 60.0, 20.0), "orange": (10.0, 10.0, 5.0),
        "magenta": (-40.0, -60.0, -20.0),
    })
    wrap_colors = [_hue_color(359.0), _hue_color(1.0)]

    anchor_bands = {
        "red": (17.0, 30.0, 8.0), "orange": (-13.0, 45.0, -7.0),
        "yellow": (23.0, -25.0, 12.0), "green": (-31.0, 15.0, -9.0),
        "cyan": (29.0, -35.0, 11.0), "blue": (-19.0, 55.0, -5.0),
        "purple": (11.0, -15.0, 7.0), "magenta": (-27.0, 35.0, -13.0),
    }
    anchor_grade = _hsl_grade(anchor_bands)
    anchor_colors = {
        "red": (254, 0, 0), "orange": (254, 127, 0), "yellow": (254, 254, 0),
        "green": (0, 254, 0), "cyan": (0, 254, 254), "blue": (0, 0, 254),
        "purple": (127, 0, 254), "magenta": (254, 0, 254),
    }

    cases = {
        "boundary": (alternating_grade,
                     [color for pair in boundary_pairs for color in pair]),
        "anchor_neighbor": (alternating_grade,
                            [color for pair in anchor_neighbor_pairs for color in pair]),
        "midgap": (mid_grade, midgap_colors),
        "wrap": (wrap_grade, wrap_colors),
        "anchor": (anchor_grade, [anchor_colors[band] for band in HSL_BANDS]),
    }
    webgl = _direct_render(cases, ["--no-sandbox"])
    cpu = _direct_render(cases, ["--no-sandbox", "--disable-webgl", "--disable-gpu"])

    for layer_name, rendered in (("webgl", webgl), ("cpu", cpu)):
        boundary_pixels = rendered["boundary"]
        for index, (midpoint, pair) in enumerate(zip(switch_midpoints, boundary_pairs)):
            left, right = boundary_pixels[index * 2], boundary_pixels[index * 2 + 1]
            assert left == pytest.approx(_reference_pixel(pair[0], alternating_grade), abs=3), (
                layer_name, "boundary", midpoint, pair[0], left)
            assert right == pytest.approx(_reference_pixel(pair[1], alternating_grade), abs=3), (
                layer_name, "boundary", midpoint, pair[1], right)
            smooth_diff = max(abs(a - b) for a, b in zip(left, right))
            hard_diff = max(abs(a - b) for a, b in zip(
                _hsl_hard_switch_pixel(pair[0], alternating_grade),
                _hsl_hard_switch_pixel(pair[1], alternating_grade)))
            assert hard_diff >= 60, (layer_name, "boundary", midpoint, hard_diff)
            assert smooth_diff <= hard_diff // 2, (
                layer_name, "boundary", midpoint, smooth_diff, hard_diff, left, right)

        anchor_neighbor_pixels = rendered["anchor_neighbor"]
        for index, (center, pair) in enumerate(zip(anchor_centers, anchor_neighbor_pairs)):
            left = anchor_neighbor_pixels[index * 2]
            right = anchor_neighbor_pixels[index * 2 + 1]
            assert left == pytest.approx(_reference_pixel(pair[0], alternating_grade), abs=3), (
                layer_name, "anchor_neighbor", center, pair[0], left)
            assert right == pytest.approx(_reference_pixel(pair[1], alternating_grade), abs=3), (
                layer_name, "anchor_neighbor", center, pair[1], right)
            assert max(abs(a - b) for a, b in zip(left, right)) <= 12, (
                layer_name, "anchor_neighbor", center, left, right)

        midgap_pixels = rendered["midgap"]
        for index, (band_a, band_b, midpoint) in enumerate(gap_pairs):
            color = midgap_colors[index]
            actual = midgap_pixels[index]
            assert actual == pytest.approx(_reference_pixel(color, mid_grade), abs=3), (
                layer_name, "midgap", midpoint, actual)
            endpoint_a = _hsl_band_endpoint_pixel(color, mid_grade, band_a)
            endpoint_b = _hsl_band_endpoint_pixel(color, mid_grade, band_b)
            assert max(abs(a - b) for a, b in zip(actual, endpoint_a)) >= 20, (
                layer_name, "midgap", midpoint, band_a, actual, endpoint_a)
            assert max(abs(a - b) for a, b in zip(actual, endpoint_b)) >= 20, (
                layer_name, "midgap", midpoint, band_b, actual, endpoint_b)

        wrap_pixels = rendered["wrap"]
        for index, color in enumerate(wrap_colors):
            assert wrap_pixels[index] == pytest.approx(_reference_pixel(color, wrap_grade), abs=3), (
                layer_name, "wrap", color, wrap_pixels[index])
        assert max(abs(a - b) for a, b in zip(wrap_pixels[0], wrap_pixels[1])) <= 10, (
            layer_name, "wrap", wrap_pixels[0], wrap_pixels[1])

        anchor_pixels = rendered["anchor"]
        for index, band in enumerate(HSL_BANDS):
            color = anchor_colors[band]
            h, s, l = _rgb_to_hsl(*(channel / 255.0 for channel in color))
            assert abs(h - HSL_CENTERS[band]) <= 1e-9, (band, h)
            adjustment = anchor_bands[band]
            contract = tuple(_to_byte(channel) for channel in _hsl_to_rgb(
                (h + adjustment[0]) % 360.0,
                _clamp01(s * (1.0 + adjustment[1] / 100.0)),
                _clamp01(l + adjustment[2] / 100.0),
            ))
            assert _reference_pixel(color, anchor_grade) == contract, (band, color, contract)
            assert anchor_pixels[index] == pytest.approx(contract, abs=3), (
                layer_name, "anchor", band, color, anchor_pixels[index], contract)

    max_diff = 0
    for name in cases:
        for gl_pixel, cpu_pixel in zip(webgl[name], cpu[name]):
            for channel in range(3):
                max_diff = max(max_diff, abs(gl_pixel[channel] - cpu_pixel[channel]))
    assert max_diff <= 1, max_diff


def test_v3_alpha_preserved_on_webgl_and_cpu():
    pytest.importorskip("playwright.async_api")

    grade = _with_wheels(
        _with_curve(
            _with_curve(
                _with_hsl(_v3_grade(), "red", 10.0, -20.0, 5.0),
                "red", [[0.0, 0.1], [1.0, 0.9]]),
            "master", [[0.0, 0.0], [0.5, 0.6], [1.0, 1.0]]),
        {"r": 0.1, "g": -0.02, "b": 0.03, "m": 0.02},
        {"r": 1.4, "g": 0.8, "b": 1.2, "m": 1.1},
        {"r": 1.1, "g": 0.9, "b": 1.05, "m": 1.0},
    )
    payload = _grade_payload(_alpha_band_png_data_uri(), grade, "v3r-alpha-rev")
    expected = _reference_pixel((128, 0, 0), grade)
    points = {"alpha0": (5, 16), "alpha128": (16, 16), "alpha255": (27, 16)}
    webgl_screenshot, webgl_direct = _capture_alpha(payload, ["--no-sandbox"])
    cpu_screenshot, cpu_direct = _capture_alpha(
        payload, ["--no-sandbox", "--disable-webgl", "--disable-gpu"])
    webgl = _pixels(webgl_screenshot, points)
    cpu = _pixels(cpu_screenshot, points)
    for layer in (webgl, cpu):
        assert layer["alpha0"] == pytest.approx((0, 0, 0), abs=8), layer
        assert layer["alpha255"] == pytest.approx(expected, abs=8), (layer, expected)
        assert layer["alpha128"] == pytest.approx(
            tuple(channel / 2 for channel in expected), abs=10), (layer, expected)
    for band in points:
        assert webgl[band] == pytest.approx(cpu[band], abs=6), (band, webgl, cpu)
    for direct in (webgl_direct, cpu_direct):
        assert direct["alpha0"] == pytest.approx(0, abs=1), direct
        assert direct["alpha128"] == pytest.approx(128, abs=1), direct
        assert direct["alpha255"] == pytest.approx(255, abs=1), direct


def test_v3_lut_missing_or_corrupt_fails_closed():
    pytest.importorskip("playwright.async_api")

    media = _png_data_uri((128, 64, 32))
    missing_grade = _with_wheels(
        _v3_grade(), {"r": 0.1, "g": 0.0, "b": 0.0, "m": 0.0}, {}, {})
    missing_grade["lut"] = {"asset_id": "lut-missing", "strength": 1.0}
    corrupt_text = "LUT_1D_SIZE 2\n0 0 0\nnot a number\n"
    corrupt_grade = copy.deepcopy(missing_grade)
    corrupt_grade["lut"] = {"asset_id": "lut-corrupt", "strength": 1.0}
    corrupt_url = "data:text/plain," + corrupt_text.replace("\n", "%0A").replace(" ", "%20")
    corrupt_sha = hashlib.sha256(corrupt_text.encode("utf-8")).hexdigest()
    mismatch_grade = copy.deepcopy(missing_grade)
    mismatch_grade["lut"] = {"asset_id": "lut-invert", "strength": 1.0}
    mismatch_url = "data:text/plain," + LUT_TEXT.replace("\n", "%0A").replace(" ", "%20")
    payloads = [
        _grade_payload(media, missing_grade, "v3r-lut-missing"),
        _grade_payload(media, corrupt_grade, "v3r-lut-corrupt",
                       lut_url=corrupt_url, lut_sha=corrupt_sha),
        _grade_payload(media, mismatch_grade, "v3r-lut-sha-mismatch",
                       lut_url=mismatch_url, lut_sha="0" * 64),
    ]
    results = _capture_errors(payloads, ["--no-sandbox"])
    for payload in payloads:
        revision = payload["rev"]
        messages = results[revision]["messages"]
        assert len(messages) == 1, (revision, messages)
        message = messages[0]
        assert message.get("error"), (revision, message)
        assert "LUT" in message["error"], (revision, message)
