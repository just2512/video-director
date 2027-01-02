"""Real-Chromium acceptance for Grade v4 parser and ordered LUT chain execution."""
from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import io
import json
import math
import threading
import urllib.parse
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
ALPHA_POINTS = {"alpha0": (5, 16), "alpha128": (16, 16), "alpha255": (27, 16)}

INVERT_TEXT = "LUT_1D_SIZE 2\n1 1 1\n0 0 0\n"
INVERT_ROWS = [(1.0, 1.0, 1.0), (0.0, 0.0, 0.0)]
GAIN_TEXT = "LUT_1D_SIZE 3\n0.05 0.10 0.15\n0.45 0.50 0.55\n0.90 0.95 0.85\n"
GAIN_ROWS = [(0.05, 0.10, 0.15), (0.45, 0.50, 0.55), (0.90, 0.95, 0.85)]
CURVE_TEXT = "LUT_1D_SIZE 2\n0.02 0.00 0.08\n0.98 1.00 0.92\n"
CURVE_ROWS = [(0.02, 0.0, 0.08), (0.98, 1.0, 0.92)]


def _cube3d_text(rows: list[tuple[float, float, float]]) -> str:
    body = "".join(f"{r:.6f} {g:.6f} {b:.6f}\n" for r, g, b in rows)
    return f"LUT_3D_SIZE 2\n{body}"


# Channel swap r <-> b (size-2 grid, rows ordered r fastest then g then b).
BGR_ROWS = [
    (0.0, 0.0, 0.0), (0.0, 0.0, 1.0), (0.0, 1.0, 0.0), (0.0, 1.0, 1.0),
    (1.0, 0.0, 0.0), (1.0, 0.0, 1.0), (1.0, 1.0, 0.0), (1.0, 1.0, 1.0),
]
BGR_TEXT = _cube3d_text(BGR_ROWS)

LUT_TEXT = {
    "lut-invert": INVERT_TEXT,
    "lut-bgr3d": BGR_TEXT,
    "lut-gain": GAIN_TEXT,
    "lut-curve": CURVE_TEXT,
}
LUT_SHA = {
    name: hashlib.sha256(text.encode("utf-8")).hexdigest()
    for name, text in LUT_TEXT.items()
}


def _v4_base(**overrides) -> dict:
    grade = {
        "version": 4,
        "space": "rec709",
        "exposure_domain": "display",
        "basic": dict(V2_BASIC_DEFAULTS),
        "wheels": copy.deepcopy(WHEEL_DEFAULTS),
        "curves": {name: [[0.0, 0.0], [1.0, 1.0]] for name in CURVE_NAMES},
        "hsl": {
            band: {"hue": 0.0, "saturation": 0.0, "lightness": 0.0}
            for band in HSL_BANDS
        },
        "luts": [],
    }
    grade.update(overrides)
    return grade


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


def _non_neutral_base() -> dict:
    return {
        "exposure_ev": 0.25, "contrast": 1.08, "temperature_shift": 12.0,
        "tint_shift": -6.0, "saturation": 1.12, "vibrance": 18.0,
        "highlights": -12.0, "shadows": 14.0, "whites": 4.0, "blacks": 6.0,
    }


def _non_neutral_wheels() -> dict:
    return {
        "lift": {"r": 0.05, "g": -0.03, "b": 0.02, "m": 0.01},
        "gamma": {"r": 1.25, "g": 0.88, "b": 1.12, "m": 1.04},
        "gain": {"r": 1.12, "g": 0.92, "b": 1.06, "m": 0.96},
    }


def _non_neutral_curves() -> dict:
    return {
        "master": [[0.0, 0.0], [0.3, 0.26], [0.75, 0.82], [1.0, 1.0]],
        "red": [[0.0, 0.04], [1.0, 0.96]],
        "green": [[0.0, 0.0], [0.5, 0.44], [1.0, 1.0]],
        "blue": [[0.0, 0.06], [0.5, 0.4], [1.0, 0.92]],
    }


def _chain_entries(chain: list[tuple[str, float]],
                   inline: set[str] | None = None) -> list[dict]:
    inline = inline or set()
    entries = []
    for asset_id, strength in chain:
        text = LUT_TEXT[asset_id]
        sha = LUT_SHA[asset_id]
        if asset_id in inline:
            entries.append({
                "asset_id": asset_id, "strength": strength,
                "url": "", "sha256": sha, "data": text,
            })
        else:
            url = "data:text/plain," + urllib.parse.quote(text, safe="")
            entries.append({
                "asset_id": asset_id, "strength": strength,
                "url": url, "sha256": sha, "data": None,
            })
    return entries


def _v4_grade(chain: list[tuple[str, float]], *, hsl_non_neutral: bool = False) -> dict:
    hsl = {band: {"hue": 0.0, "saturation": 0.0, "lightness": 0.0} for band in HSL_BANDS}
    if hsl_non_neutral:
        hsl["red"] = {"hue": 25.0, "saturation": -35.0, "lightness": 10.0}
        hsl["orange"] = {"hue": -15.0, "saturation": 35.0, "lightness": -8.0}
        hsl["blue"] = {"hue": -30.0, "saturation": 40.0, "lightness": 12.0}
    return _v4_base(
        basic=_non_neutral_base(),
        wheels=_non_neutral_wheels(),
        curves=_non_neutral_curves(),
        hsl=hsl,
        luts=[{"asset_id": asset_id, "strength": strength} for asset_id, strength in chain],
    )


def _v3_single_lut_grade() -> dict:
    grade = _v3_grade()
    grade["basic"] = _non_neutral_base()
    grade["wheels"] = _non_neutral_wheels()
    grade["curves"] = _non_neutral_curves()
    grade["lut"] = {"asset_id": "lut-invert", "strength": 0.5}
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


def _grade_payload(media_url: str, grade: dict | None, revision: str, *,
                   grade_luts: list[dict] | None = None,
                   lut_url: str = "", lut_sha: str = "") -> dict:
    attrs = {
        "id": "grade-img",
        "at": "0",
        "style": "left:0px;top:0px;width:32px;height:32px;object-fit:fill",
        "alt": "grade",
    }
    if grade is not None:
        attrs["data-film-grade"] = json.dumps(grade, ensure_ascii=False, separators=(",", ":"))
    clip = {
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
    }
    if grade_luts is not None:
        clip["grade_luts"] = grade_luts
    return {
        "exists": True,
        "rev": revision,
        "stage": {"width": 32, "height": 32},
        "duration": 1,
        "render_css": "#stage{background:#000000}",
        "tracks": [{
            "id": "grade-track",
            "attrs": {},
            "clips": [clip],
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


# --- Independent Python reference (v4 base stages + sequential LUT chain) ---

def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _apply_basic(r: float, g: float, b: float, grade: dict) -> list[float]:
    version = grade.get("version", 1)
    defaults = BASIC_DEFAULTS if version == 1 else V2_BASIC_DEFAULTS
    raw_basic = grade.get("basic") or {}
    basic = {key: float(raw_basic.get(key, defaults[key])) for key in defaults}
    v2 = version in (2, 3, 4)
    exposure = 2.0 ** basic["exposure_ev"]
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
    if not v2:
        luma = 0.2126 * rr + 0.7152 * gg + 0.0722 * bb
        return [
            luma + (rr - luma) * basic["saturation"],
            luma + (gg - luma) * basic["saturation"],
            luma + (bb - luma) * basic["saturation"],
        ]
    luma = 0.2126 * rr + 0.7152 * gg + 0.0722 * bb
    blacks = max(0.0, 1.0 - luma / 0.25)
    shadows = max(0.0, 1.0 - abs(luma - 0.25) / 0.25)
    highlights = max(0.0, 1.0 - abs(luma - 0.75) / 0.25)
    whites = max(0.0, 1.0 - (1.0 - luma) / 0.25)
    offset = (
        (basic["blacks"] / 100.0) * 0.30 * blacks
        + (basic["shadows"] / 100.0) * 0.25 * shadows
        + (basic["highlights"] / 100.0) * 0.25 * highlights
        + (basic["whites"] / 100.0) * 0.30 * whites
    )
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
    return [
        luma + (rr - luma) * scale,
        luma + (gg - luma) * scale,
        luma + (bb - luma) * scale,
    ]


def _apply_wheels(r: float, g: float, b: float, wheels: dict) -> list[float]:
    result = []
    for channel, value in zip(("r", "g", "b"), (r, g, b)):
        c = value + wheels["lift"][channel] + wheels["lift"]["m"]
        gexp = max(0.01, min(16.0, wheels["gamma"][channel] * wheels["gamma"]["m"]))
        c = max(c, 0.0) ** (1.0 / gexp)
        result.append(_clamp01(c * (wheels["gain"][channel] * wheels["gain"]["m"])))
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
        result.append(_clamp01(_eval_curve(curves["master"], y)))
    return result


def _sample_1d(rows: list[tuple[float, float, float]], r: float, g: float, b: float) -> list[float]:
    size = len(rows)
    out = []
    for channel, value in enumerate((r, g, b)):
        normalized = max(0.0, min(1.0, value))
        position = normalized * (size - 1)
        low = int(math.floor(position))
        high = min(size - 1, low + 1)
        t = position - low
        out.append(rows[low][channel] + (rows[high][channel] - rows[low][channel]) * t)
    return out


def _sample_3d(rows: list[tuple[float, float, float]], r: float, g: float, b: float) -> list[float]:
    size = 2
    tr = max(0.0, min(1.0, r))
    tg = max(0.0, min(1.0, g))
    tb = max(0.0, min(1.0, b))
    pr, pg, pb = tr * (size - 1), tg * (size - 1), tb * (size - 1)
    r0, g0, b0 = int(math.floor(pr)), int(math.floor(pg)), int(math.floor(pb))
    r1, g1, b1 = min(size - 1, r0 + 1), min(size - 1, g0 + 1), min(size - 1, b0 + 1)
    fr, fg, fb = pr - r0, pg - g0, pb - b0
    out = []
    for channel in range(3):
        def at(bi: int, gi: int, ri: int) -> float:
            return rows[(bi * size + gi) * size + ri][channel]

        def mix(a: float, b_: float, t: float) -> float:
            return a + (b_ - a) * t

        c00 = mix(at(b0, g0, r0), at(b0, g0, r1), fr)
        c10 = mix(at(b0, g1, r0), at(b0, g1, r1), fr)
        c01 = mix(at(b1, g0, r0), at(b1, g0, r1), fr)
        c11 = mix(at(b1, g1, r0), at(b1, g1, r1), fr)
        out.append(mix(mix(c00, c10, fg), mix(c01, c11, fg), fb))
    return out


def _apply_lut(name: str, r: float, g: float, b: float, strength: float) -> list[float]:
    if name == "lut-bgr3d":
        mapped = _sample_3d(BGR_ROWS, r, g, b)
    else:
        rows = {
            "lut-invert": INVERT_ROWS,
            "lut-gain": GAIN_ROWS,
            "lut-curve": CURVE_ROWS,
        }[name]
        mapped = _sample_1d(rows, r, g, b)
    return [value + (target - value) * strength
            for value, target in zip((r, g, b), mapped)]


def _reference_chain_pixel(rgb: tuple[int, int, int], grade: dict) -> tuple[int, int, int]:
    r, g, b = (channel / 255.0 for channel in rgb)
    r, g, b = _apply_basic(r, g, b, grade)
    if grade.get("version") in (3, 4):
        r, g, b = _apply_wheels(r, g, b, grade["wheels"])
        r, g, b = _apply_curves(r, g, b, grade["curves"])
        # Reference chain cases use neutral HSL; the non-neutral HSL case is
        # checked for WebGL/CPU parity and stage effect separately.
    for entry in grade.get("luts") or []:
        r, g, b = _apply_lut(entry["asset_id"], r, g, b, entry["strength"])
    if grade.get("version") == 3 and grade.get("lut"):
        r, g, b = _apply_lut(grade["lut"]["asset_id"], r, g, b, grade["lut"]["strength"])
    return tuple(
        max(0, min(255, int(math.floor(_clamp01(channel) * 255.0 + 0.5))))
        for channel in (r, g, b)
    )


# --- Browser tests ---


def test_v4_parse_acceptance_canonical_and_rejection():
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    import webui.server as web_server

    base = _v4_base()
    minimal = {
        "version": 4,
        "basic": copy.deepcopy(base["basic"]),
        "wheels": copy.deepcopy(base["wheels"]),
        "curves": copy.deepcopy(base["curves"]),
        "hsl": copy.deepcopy(base["hsl"]),
        "luts": [],
    }
    full = _v4_grade([("lut-invert", 0.5), ("lut-bgr3d", 1.0), ("lut-gain", 0.25)])
    full["exposure_domain"] = "linear"
    full["basic"]["exposure_ev"] = 0.5
    rounded = _v4_base(luts=[{"asset_id": "lut-a", "strength": 0.1234567}])
    rounded["basic"]["exposure_ev"] = 0.1234567
    zero_dropped = _v4_base(luts=[
        {"asset_id": "lut-a", "strength": 0.0},
        {"asset_id": "lut-b", "strength": 0.5},
        {"asset_id": "lut-a", "strength": 0.25},
    ])
    neutral_effective = _v4_base(luts=[{"asset_id": "lut-a", "strength": 0.0}])
    accepted = {
        "minimal": minimal,
        "full": full,
        "rounded": rounded,
        "zero_dropped": zero_dropped,
        "neutral_effective": neutral_effective,
        "v1_default": {"version": 1},
        "v2_display": {"version": 2, "basic": dict(V2_BASIC_DEFAULTS)},
        "v3_minimal": {
            "version": 3,
            "basic": copy.deepcopy(base["basic"]),
            "wheels": copy.deepcopy(base["wheels"]),
            "curves": copy.deepcopy(base["curves"]),
            "hsl": copy.deepcopy(base["hsl"]),
        },
    }
    rejected: dict[str, str] = {}

    def add_invalid(name: str, mutate) -> None:
        grade = _v4_grade([("lut-invert", 0.5)])
        mutate(grade)
        rejected[name] = json.dumps(grade, ensure_ascii=False, separators=(",", ":"))

    def set_top(key: str, value):
        def mutate(grade):
            grade[key] = value
        return mutate

    def set_basic(key: str, value):
        def mutate(grade):
            grade["basic"][key] = value
        return mutate

    def set_wheel(wheel: str, channel: str, value):
        def mutate(grade):
            grade["wheels"][wheel][channel] = value
        return mutate

    def set_lut(index: int, key: str, value):
        def mutate(grade):
            grade["luts"][index][key] = value
        return mutate

    def pop_lut(index: int, key: str):
        def mutate(grade):
            grade["luts"][index].pop(key)
        return mutate

    for name, value in (
        ("version_true", True), ("version_string", "4"), ("version_float", 4.5),
        ("version_three", 3), ("version_zero", 0),
    ):
        add_invalid(name, set_top("version", value))
    add_invalid("version_literal_float", lambda grade: grade.update({"version": 4.0}))
    add_invalid("unknown_top", set_top("extra", 1))
    add_invalid("legacy_lut_key", lambda grade: grade.update({"lut": {"asset_id": "lut-a"}}))
    for name, value in (("space_srgb", "sRGB"), ("space_null", None), ("space_number", 0)):
        add_invalid(name, set_top("space", value))
    for name, value in (("domain_aces", "aces"), ("domain_null", None), ("domain_upper", "Linear")):
        add_invalid(name, set_top("exposure_domain", value))
    for section in ("basic", "wheels", "curves", "hsl", "luts"):
        add_invalid("missing_" + section, lambda grade, key=section: grade.pop(key))
    add_invalid("luts_not_array", set_top("luts", {}))
    add_invalid("luts_null", set_top("luts", None))
    add_invalid("luts_five", set_top("luts", [{"asset_id": "lut-a"}] * 5))
    add_invalid("lut_not_object", set_top("luts", ["lut-a"]))
    add_invalid("lut_missing_asset", pop_lut(0, "asset_id"))
    add_invalid("lut_unknown_key", set_lut(0, "extra", 1))
    for name, value in (
        ("bad_empty", ""), ("bad_slash", "bad/id"), ("bad_space", "bad id"),
        ("bad_leading_dot", ".hidden"), ("bad_newline", "lut-a\n"),
        ("bad_too_long", "a" * 129), ("bad_number", 5),
    ):
        add_invalid("lut_asset_" + name, set_lut(0, "asset_id", value))
    for name, value in (
        ("strength_bool", True), ("strength_string", "0.5"), ("strength_low", -0.01),
        ("strength_high", 1.01), ("strength_null", None),
    ):
        add_invalid("lut_" + name, set_lut(0, "strength", value))
    add_invalid("basic_unknown", lambda grade: grade["basic"].update({"midtones": 1}))
    add_invalid("basic_missing", lambda grade: grade["basic"].pop("blacks"))
    add_invalid("basic_bool", set_basic("exposure_ev", True))
    add_invalid("basic_range", set_basic("contrast", 4.01))
    add_invalid("wheels_missing", lambda grade: grade["wheels"].pop("lift"))
    add_invalid("wheels_unknown", lambda grade: grade["wheels"].update({"offset": {}}))
    add_invalid("wheels_range", set_wheel("gamma", "r", 0.009))
    add_invalid("curve_one_point", lambda grade: grade["curves"].update({"master": [[0.0, 0.0]]}))
    add_invalid("curve_decreasing", lambda grade: grade["curves"].update(
        {"master": [[0.0, 0.0], [0.5, 0.6], [0.7, 0.5], [1.0, 1.0]]}))
    add_invalid("curve_rounded_dup", lambda grade: grade["curves"].update(
        {"master": [[0.0, 0.0], [0.1234561, 0.5], [0.1234564, 0.6], [1.0, 1.0]]}))
    add_invalid("curve_endpoint", lambda grade: grade["curves"].update(
        {"master": [[0.1, 0.0], [1.0, 1.0]]}))
    add_invalid("hsl_unknown", lambda grade: grade["hsl"]["red"].update({"alpha": 1}))
    add_invalid("hsl_missing_band", lambda grade: grade["hsl"].pop("red"))
    add_invalid("hsl_range", lambda grade: grade["hsl"]["red"].update({"hue": 181}))

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            try:
                response = await page.goto(
                    f"http://127.0.0.1:{server.server_port}/static/film-runtime.html",
                    wait_until="load",
                )
                assert response and response.status == 200
                result = await page.evaluate("""(input) => {
                  const accepted = {};
                  for (const [name, value] of Object.entries(input.accepted)) {
                    const parsed = window.FilmGrade.parseGrade(JSON.stringify(value));
                    accepted[name] = {
                      parsed,
                      neutral: window.FilmGrade.isNeutral(parsed),
                    };
                  }
                  const rejected = {};
                  for (const [name, text] of Object.entries(input.rejected)) {
                    try {
                      window.FilmGrade.parseGrade(text);
                      rejected[name] = 'accepted';
                    } catch (error) {
                      rejected[name] = error && error.code || String(error);
                    }
                  }
                  // A JSON string with a non-integer version literal must fail
                  // even though JSON.parse would coerce 4.0 to the number 4.
                  let floatLiteral = 'accepted';
                  try {
                    window.FilmGrade.parseGrade(input.floatLiteral);
                    floatLiteral = 'accepted';
                  } catch (error) {
                    floatLiteral = error && error.code || String(error);
                  }
                  let v3Neutral = null;
                  try {
                    const v3 = window.FilmGrade.parseGrade(input.v3Minimal);
                    v3Neutral = window.FilmGrade.isNeutral(v3);
                  } catch (error) {
                    v3Neutral = 'error:' + (error && error.code || error);
                  }
                  return {
                    accepted,
                    rejected,
                    floatLiteral,
                    v3Neutral,
                    legacyLut: window.FilmGrade.parseGrade(input.v3Minimal).lut,
                  };
                }""", {
                    "accepted": accepted,
                    "rejected": rejected,
                    "floatLiteral": json.dumps(_v4_grade([("lut-invert", 0.5)]))
                        .replace('"version": 4', '"version": 4.0', 1),
                    "v3Minimal": json.dumps(accepted["v3_minimal"], separators=(",", ":")),
                })
            finally:
                await browser.close()
            assert not errors, errors
            return result

    try:
        result = asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    parsed = result["accepted"]
    assert parsed["minimal"]["parsed"]["version"] == 4
    assert parsed["minimal"]["parsed"]["luts"] == []
    assert parsed["minimal"]["neutral"] is True
    assert parsed["full"]["parsed"]["exposure_domain"] == "linear"
    assert parsed["full"]["parsed"]["luts"] == [
        {"asset_id": "lut-invert", "strength": 0.5},
        {"asset_id": "lut-bgr3d", "strength": 1.0},
        {"asset_id": "lut-gain", "strength": 0.25},
    ]
    assert parsed["full"]["neutral"] is False
    assert parsed["rounded"]["parsed"]["basic"]["exposure_ev"] == 0.123457
    assert parsed["rounded"]["parsed"]["luts"] == [{"asset_id": "lut-a", "strength": 0.123457}]
    assert parsed["zero_dropped"]["parsed"]["luts"] == [
        {"asset_id": "lut-b", "strength": 0.5},
        {"asset_id": "lut-a", "strength": 0.25},
    ]
    assert parsed["zero_dropped"]["neutral"] is False
    assert parsed["neutral_effective"]["parsed"]["luts"] == []
    assert parsed["neutral_effective"]["neutral"] is True
    assert parsed["v1_default"]["parsed"]["version"] == 1
    assert parsed["v2_display"]["parsed"]["version"] == 2
    assert parsed["v3_minimal"]["parsed"]["version"] == 3
    assert parsed["v3_minimal"]["parsed"]["lut"] is None
    assert result["legacyLut"] is None
    assert result["v3Neutral"] is True
    assert result["floatLiteral"] == "INVALID_GRADE", result["floatLiteral"]
    for name, outcome in result["rejected"].items():
        assert outcome == "INVALID_GRADE", (name, outcome)


def test_v4_chain_webgl_cpu_reference_order_and_alpha():
    pytest.importorskip("playwright.async_api")

    chain4 = [
        ("lut-invert", 0.5),
        ("lut-bgr3d", 1.0),
        ("lut-gain", 0.75),
        ("lut-curve", 0.5),
    ]
    order_ab = [("lut-invert", 1.0), ("lut-gain", 0.8)]
    order_ba = [("lut-gain", 0.8), ("lut-invert", 1.0)]
    order_cd = [("lut-bgr3d", 1.0), ("lut-gain", 0.8)]
    order_dc = [("lut-gain", 0.8), ("lut-bgr3d", 1.0)]
    grade_chain4 = _v4_grade(chain4)
    grade_base_only = _v4_grade([])
    grade_order_ab = _v4_grade(order_ab)
    grade_order_ba = _v4_grade(order_ba)
    grade_order_cd = _v4_grade(order_cd)
    grade_order_dc = _v4_grade(order_dc)
    grade_hsl_chain = _v4_grade([("lut-bgr3d", 1.0)], hsl_non_neutral=True)
    grade_bgr_neutral = _v4_grade([("lut-bgr3d", 1.0)])
    grade_v3_single = _v3_single_lut_grade()

    media = _cells_png_data_uri()
    invert_url = "data:text/plain," + urllib.parse.quote(INVERT_TEXT, safe="")
    invert_sha = LUT_SHA["lut-invert"]
    payloads = [
        _grade_payload(media, None, "v4r-baseline"),
        _grade_payload(media, grade_base_only, "v4r-base-only", grade_luts=[]),
        _grade_payload(media, grade_chain4, "v4r-chain4",
                       grade_luts=_chain_entries(chain4, inline={"lut-invert", "lut-gain"})),
        _grade_payload(media, grade_order_ab, "v4r-order-ab",
                       grade_luts=_chain_entries(order_ab, inline={"lut-invert", "lut-gain"})),
        _grade_payload(media, grade_order_ba, "v4r-order-ba",
                       grade_luts=_chain_entries(order_ba, inline={"lut-invert", "lut-gain"})),
        _grade_payload(media, grade_order_cd, "v4r-order-cd",
                       grade_luts=_chain_entries(order_cd, inline={"lut-bgr3d", "lut-gain"})),
        _grade_payload(media, grade_order_dc, "v4r-order-dc",
                       grade_luts=_chain_entries(order_dc, inline={"lut-bgr3d", "lut-gain"})),
        _grade_payload(media, grade_bgr_neutral, "v4r-bgr-neutral",
                       grade_luts=_chain_entries([("lut-bgr3d", 1.0)], inline={"lut-bgr3d"})),
        _grade_payload(media, grade_hsl_chain, "v4r-hsl-chain",
                       grade_luts=_chain_entries([("lut-bgr3d", 1.0)], inline={"lut-bgr3d"})),
        _grade_payload(media, grade_v3_single, "v4r-v3-single",
                       lut_url=invert_url, lut_sha=invert_sha),
        _grade_payload(_alpha_band_png_data_uri(), _v4_grade(order_ab), "v4r-alpha",
                       grade_luts=_chain_entries(order_ab, inline={"lut-invert", "lut-gain"})),
    ]
    webgl = _capture(payloads, ["--no-sandbox"])
    cpu = _capture(payloads, ["--no-sandbox", "--disable-webgl", "--disable-gpu"])

    chain_cases = {
        "v4r-base-only": grade_base_only,
        "v4r-chain4": grade_chain4,
        "v4r-order-ab": grade_order_ab,
        "v4r-order-ba": grade_order_ba,
        "v4r-order-cd": grade_order_cd,
        "v4r-order-dc": grade_order_dc,
        "v4r-bgr-neutral": grade_bgr_neutral,
        "v4r-hsl-chain": grade_hsl_chain,
        "v4r-v3-single": grade_v3_single,
    }
    for layer in (webgl, cpu):
        baseline = _pixels(layer["v4r-baseline"])
        for point, color in zip(CELL_POINTS, CELL_COLORS):
            assert baseline[point] == pytest.approx(color, abs=2), (
                point, baseline[point], color)
        for revision, grade in chain_cases.items():
            if revision == "v4r-hsl-chain":
                continue
            actual = _pixels(layer[revision])
            expected = {
                point: _reference_chain_pixel(color, grade)
                for point, color in zip(CELL_POINTS, CELL_COLORS)
            }
            for point in CELL_POINTS:
                assert actual[point] == pytest.approx(expected[point], abs=4), (
                    revision, point, actual[point], expected[point])
            assert any(actual[point] != baseline[point] for point in CELL_POINTS), (
                revision, "chain did not change any pixel")

    # WebGL and CPU must agree for every chain case, including non-neutral HSL.
    max_diff = 0
    for revision in chain_cases:
        gl_pixels = _pixels(webgl[revision])
        cpu_pixels = _pixels(cpu[revision])
        for point in CELL_POINTS:
            for channel in range(3):
                max_diff = max(
                    max_diff,
                    abs(gl_pixels[point][channel] - cpu_pixels[point][channel]),
                )
    assert max_diff <= 2, max_diff

    # Chain order changes pixels; the two orders are not commutative.
    for left, right in (("v4r-order-ab", "v4r-order-ba"),
                        ("v4r-order-cd", "v4r-order-dc")):
        left_gl = _pixels(webgl[left])
        right_gl = _pixels(webgl[right])
        assert any(left_gl[point] != right_gl[point] for point in CELL_POINTS), (left, right)
        left_cpu = _pixels(cpu[left])
        right_cpu = _pixels(cpu[right])
        assert any(left_cpu[point] != right_cpu[point] for point in CELL_POINTS), (left, right)

    # Non-neutral HSL engages for v4 and still precedes the LUT chain.
    for layer in (webgl, cpu):
        hsl_pixels = _pixels(layer["v4r-hsl-chain"])
        neutral_pixels = _pixels(layer["v4r-bgr-neutral"])
        assert any(hsl_pixels[point] != neutral_pixels[point] for point in CELL_POINTS), (
            hsl_pixels, neutral_pixels)
        assert any(hsl_pixels[point] != CELL_COLORS[index]
                   for index, point in enumerate(CELL_POINTS))

    # Alpha is preserved across a chain on both WebGL and CPU paths.
    expected_red = _reference_chain_pixel((128, 0, 0), grade_order_ab)
    for layer in (webgl, cpu):
        bands = _pixels(layer["v4r-alpha"], ALPHA_POINTS)
        assert bands["alpha0"] == pytest.approx((0, 0, 0), abs=8), bands
        assert bands["alpha255"] == pytest.approx(expected_red, abs=8), (
            bands, expected_red)
        assert bands["alpha128"] == pytest.approx(
            tuple(channel / 2 for channel in expected_red), abs=10), (
            bands, expected_red)


def test_v4_chain_missing_or_corrupt_lut_fails_closed():
    pytest.importorskip("playwright.async_api")

    media = _png_data_uri((128, 64, 32))
    chain = [("lut-invert", 0.5), ("lut-bgr3d", 1.0)]
    grade = _v4_grade(chain)
    valid_entries = _chain_entries(chain, inline={"lut-invert", "lut-bgr3d"})
    missing_second = [valid_entries[0]]
    corrupt_text = "LUT_1D_SIZE 2\n0 0 0\nnot a number\n"
    corrupt_entry = {
        "asset_id": "lut-bgr3d", "strength": 1.0,
        "url": "data:text/plain," + urllib.parse.quote(corrupt_text, safe=""),
        "sha256": hashlib.sha256(corrupt_text.encode("utf-8")).hexdigest(),
        "data": None,
    }
    mismatch_entry = {
        "asset_id": "lut-bgr3d", "strength": 1.0,
        "url": valid_entries[1]["url"], "sha256": "0" * 64, "data": None,
    }
    wrong_asset_entry = {**valid_entries[1], "asset_id": "other-asset"}
    payloads = [
        _grade_payload(media, grade, "v4r-missing-entry", grade_luts=missing_second),
        _grade_payload(media, grade, "v4r-missing-array", grade_luts=None),
        _grade_payload(media, grade, "v4r-corrupt-lut",
                       grade_luts=[valid_entries[0], corrupt_entry]),
        _grade_payload(media, grade, "v4r-sha-mismatch",
                       grade_luts=[valid_entries[0], mismatch_entry]),
        _grade_payload(media, grade, "v4r-asset-mismatch",
                       grade_luts=[valid_entries[0], wrong_asset_entry]),
    ]
    results = _capture_errors(payloads, ["--no-sandbox"])
    for payload in payloads:
        revision = payload["rev"]
        messages = results[revision]["messages"]
        assert len(messages) == 1, (revision, messages)
        message = messages[0]
        assert message.get("error"), (revision, message)
        assert "LUT" in message["error"], (revision, message)
