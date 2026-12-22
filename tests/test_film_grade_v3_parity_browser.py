"""Preview, look and MP4 must share one Grade v3 frame transform."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image

from video_director import film_document as fd
from video_director import film_render
from video_director import project_manifest

LUT_TEXT = "LUT_1D_SIZE 2\n1 1 1\n0 0 0\n"
LUT_ROWS = [(1.0, 1.0, 1.0), (0.0, 0.0, 0.0)]
FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=320,height=180">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#000}</style></head>
<body><section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,1" at="0"
 style="left:0px;top:0px;width:320px;height:180px;object-fit:fill">
</section></body></html>'''
SOURCE_PIXEL = (128, 64, 32)
BASIC = {
    "exposure_ev": 0.25, "contrast": 1.05, "temperature_shift": 10.0,
    "tint_shift": -5.0, "saturation": 1.1, "vibrance": 15.0,
    "highlights": -10.0, "shadows": 15.0, "whites": 0.0, "blacks": 5.0,
}
WHEELS = {
    "lift": {"r": 0.06, "g": -0.03, "b": 0.02, "m": 0.01},
    "gamma": {"r": 1.3, "g": 0.85, "b": 1.15, "m": 1.05},
    "gain": {"r": 1.15, "g": 0.9, "b": 1.05, "m": 0.95},
}
CURVES = {
    "master": [[0.0, 0.0], [0.25, 0.2], [0.75, 0.85], [1.0, 1.0]],
    "red": [[0.0, 0.05], [1.0, 0.95]],
    "green": [[0.0, 0.0], [0.5, 0.4], [1.0, 1.0]],
    "blue": [[0.0, 0.1], [0.5, 0.35], [1.0, 0.9]],
}
HSL_BANDS = ("red", "orange", "yellow", "green", "cyan", "blue", "purple", "magenta")
HSL_CENTERS = {
    "red": 0.0, "orange": 30.0, "yellow": 60.0, "green": 120.0,
    "cyan": 180.0, "blue": 240.0, "purple": 270.0, "magenta": 300.0,
}
HSL = {
    band: {"hue": 0.0, "saturation": 0.0, "lightness": 0.0}
    for band in HSL_BANDS
}
HSL["red"] = {"hue": 12.0, "saturation": -15.0, "lightness": 5.0}
HSL["orange"] = {"hue": -8.0, "saturation": 20.0, "lightness": -4.0}
HSL["blue"] = {"hue": -15.0, "saturation": 25.0, "lightness": 6.0}


def _v3_grade() -> dict:
    return {
        "version": 3,
        "space": "rec709",
        "exposure_domain": "display",
        "basic": dict(BASIC),
        "wheels": json.loads(json.dumps(WHEELS)),
        "curves": json.loads(json.dumps(CURVES)),
        "hsl": json.loads(json.dumps(HSL)),
        "lut": {"asset_id": "lut-invert", "strength": 0.5},
    }


def _pixel(image_path_or_bytes) -> tuple[int, int, int]:
    if isinstance(image_path_or_bytes, (bytes, bytearray)):
        image = Image.open(io.BytesIO(image_path_or_bytes))
    else:
        image = Image.open(image_path_or_bytes)
    with image:
        rgb = image.convert("RGB")
        return rgb.getpixel((rgb.width // 2, rgb.height // 2))


def _setup(tmp_path, monkeypatch):
    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project = storage / "grade-v3-parity"
    (project / "img").mkdir(parents=True)
    (project / "assets" / "luts").mkdir(parents=True)
    buffer = io.BytesIO()
    Image.new("RGB", (320, 180), SOURCE_PIXEL).save(buffer, format="PNG")
    (project / "img" / "p.png").write_bytes(buffer.getvalue())
    (project / "assets" / "luts" / "invert.cube").write_bytes(LUT_TEXT.encode("utf-8"))
    digest = hashlib.sha256(LUT_TEXT.encode("utf-8")).hexdigest()
    project_manifest.merge_project_manifest_entries("grade-v3-parity", [{
        "id": "lut-invert", "file": "assets/luts/invert.cube", "type": "lut",
        "name": "invert", "sha256": digest,
    }])
    (project / fd.FILM_NAME).write_text(FILM, encoding="utf-8")
    initial_revision = fd.read_project_film("grade-v3-parity")["rev"]
    grade = _v3_grade()
    result = fd.edit_project_film(
        "grade-v3-parity", initial_revision,
        [{"op": "set", "clip": "i1", "field": "data-film-grade", "value": grade}],
        require_base=True, source="grade-v3-parity-test",
    )
    assert result.get("ok") is not False, result
    state = fd.read_project_film("grade-v3-parity")
    revision = state["rev"]
    assert revision != initial_revision, (initial_revision, revision)
    clip = state["doc"]["tracks"][0]["clips"][0]
    persisted_text = clip["attrs"]["data-film-grade"]
    persisted = json.loads(persisted_text)
    assert persisted["version"] == 3, persisted
    assert persisted["space"] == "rec709" and persisted["exposure_domain"] == "display"
    assert persisted["basic"] == BASIC, persisted["basic"]
    assert persisted["wheels"] == WHEELS, persisted["wheels"]
    assert persisted["curves"] == CURVES, persisted["curves"]
    assert persisted["hsl"] == HSL, persisted["hsl"]
    assert persisted["lut"] == {"asset_id": "lut-invert", "strength": 0.5}, persisted["lut"]
    return storage, project, revision, grade, initial_revision


# Independent reference implementation of the frozen v3 contract.
def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _srgb_to_linear(value: float) -> float:
    c = _clamp01(value)
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _linear_to_srgb(value: float) -> float:
    c = _clamp01(value)
    return 12.92 * c if c <= 0.0031308 else 1.055 * (c ** (1 / 2.4)) - 0.055


def _hsl_prep_curve_data(points):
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


def _hsl_estimate_slopes(points):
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


def _hsl_calc_ksi(index, points, slopes):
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


def _hsl_fit_periodic(points, identity):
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


def _hsl_eval_curve(fit, x, identity):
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


def _hsl_adjust(r: float, g: float, b: float, hsl_adjust: dict) -> list[float]:
    if max(r, g, b) - min(r, g, b) <= 1e-10:
        return [r, g, b]
    mx, mn = max(r, g, b), min(r, g, b)
    delta = mx - mn
    l = (mx + mn) / 2.0
    s = delta / max(mx + mn, 1e-10) if l <= 0.5 else delta / max(2.0 - mx - mn, 1e-10)
    if mx == r:
        h = (((g - b) / delta) % 6.0) * 60.0
    elif mx == g:
        h = ((b - r) / delta + 2.0) * 60.0
    else:
        h = ((r - g) / delta + 4.0) * 60.0
    if h < 0:
        h += 360.0
    anchors = [HSL_CENTERS[band] / 360.0 for band in HSL_BANDS]
    x = h / 360.0
    hue_fit = _hsl_fit_periodic(
        [[anchor, hsl_adjust[band]["hue"] / 360.0]
         for band, anchor in zip(HSL_BANDS, anchors)], 0.0)
    sat_fit = _hsl_fit_periodic(
        [[anchor, 1.0 + hsl_adjust[band]["saturation"] / 100.0]
         for band, anchor in zip(HSL_BANDS, anchors)], 1.0)
    light_fit = _hsl_fit_periodic(
        [[anchor, hsl_adjust[band]["lightness"] / 100.0]
         for band, anchor in zip(HSL_BANDS, anchors)], 0.0)
    hue_delta = _hsl_eval_curve(hue_fit, x, 0.0)
    sat_gain = max(0.0, _hsl_eval_curve(sat_fit, x, 1.0))
    light_delta = _hsl_eval_curve(light_fit, x, 0.0)
    h = (h + hue_delta * 360.0) % 360.0
    s = _clamp01(s * sat_gain)
    l = _clamp01(l + light_delta)
    c = (1.0 - abs(2.0 * l - 1.0)) * s
    hp = h / 60.0
    x = c * (1.0 - abs((hp % 2.0) - 1.0))
    if hp < 1:
        rr, gg, bb = c, x, 0.0
    elif hp < 2:
        rr, gg, bb = x, c, 0.0
    elif hp < 3:
        rr, gg, bb = 0.0, c, x
    elif hp < 4:
        rr, gg, bb = 0.0, x, c
    elif hp < 5:
        rr, gg, bb = x, 0.0, c
    else:
        rr, gg, bb = c, 0.0, x
    m = l - c / 2.0
    return [_clamp01(rr + m), _clamp01(gg + m), _clamp01(bb + m)]


def _reference_pixel(rgb: tuple[int, int, int], grade: dict) -> tuple[int, int, int]:
    basic = grade["basic"]
    r, g, b = (channel / 255.0 for channel in rgb)
    exposure = 2.0 ** basic["exposure_ev"]
    if grade.get("exposure_domain") == "linear":
        r, g, b = (
            _linear_to_srgb(_srgb_to_linear(channel) * exposure)
            for channel in (r, g, b)
        )
    else:
        r, g, b = r * exposure, g * exposure, b * exposure
    temp, tint = basic["temperature_shift"] / 100.0, basic["tint_shift"] / 100.0
    r *= 1 + 0.2 * temp
    b *= 1 - 0.2 * temp
    g *= 1 + 0.1 * tint
    r *= 1 - 0.05 * tint
    b *= 1 - 0.05 * tint
    r = (r - 0.5) * basic["contrast"] + 0.5
    g = (g - 0.5) * basic["contrast"] + 0.5
    b = (b - 0.5) * basic["contrast"] + 0.5
    luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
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
    r += offset
    g += offset
    b += offset
    luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
    r = luma + (r - luma) * basic["saturation"]
    g = luma + (g - luma) * basic["saturation"]
    b = luma + (b - luma) * basic["saturation"]
    chroma = max(r, g, b) - min(r, g, b)
    scale = max(0.0, min(2.0, 1 + (basic["vibrance"] / 100.0) * 0.75 * (1 - _clamp01(chroma))))
    luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
    r = luma + (r - luma) * scale
    g = luma + (g - luma) * scale
    b = luma + (b - luma) * scale

    wheels = grade["wheels"]
    wheeled = []
    for channel, value in zip(("r", "g", "b"), (r, g, b)):
        c = value + wheels["lift"][channel] + wheels["lift"]["m"]
        gexp = max(0.01, min(16.0, wheels["gamma"][channel] * wheels["gamma"]["m"]))
        c = max(c, 0.0) ** (1.0 / gexp)
        c = _clamp01(c * (wheels["gain"][channel] * wheels["gain"]["m"]))
        wheeled.append(c)
    r, g, b = wheeled

    curves = grade["curves"]

    def eval_curve(points, x):
        value = _clamp01(x)
        for index in range(1, len(points)):
            if value <= points[index][0]:
                x0, y0 = points[index - 1]
                x1, y1 = points[index]
                t = (value - x0) / (x1 - x0) if x1 > x0 else 0.0
                return _clamp01(y0 + (y1 - y0) * t)
        return _clamp01(points[-1][1])

    curved = []
    for name, value in zip(("red", "green", "blue"), (r, g, b)):
        y = eval_curve(curves[name], _clamp01(value))
        curved.append(_clamp01(eval_curve(curves["master"], y)))
    r, g, b = curved

    r, g, b = _hsl_adjust(r, g, b, grade["hsl"])

    strength = grade["lut"]["strength"]
    mapped = []
    for channel, value in enumerate((r, g, b)):
        normalized = max(0.0, min(1.0, value))
        position = normalized * (len(LUT_ROWS) - 1)
        low = int(math.floor(position))
        high = min(len(LUT_ROWS) - 1, low + 1)
        t = position - low
        target = LUT_ROWS[low][channel] + (LUT_ROWS[high][channel] - LUT_ROWS[low][channel]) * t
        mapped.append(value + (target - value) * strength)
    return tuple(
        max(0, min(255, int(math.floor(_clamp01(channel) * 255.0 + 0.5))))
        for channel in mapped
    )


def test_preview_look_and_mp4_share_the_same_v3_grade(tmp_path, monkeypatch):
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    storage, project, revision, grade, initial_revision = _setup(tmp_path, monkeypatch)
    import webui.server as web_server
    web_server = __import__("importlib").reload(web_server)
    web_server.COMPOSER_ROOT = storage

    expected = _reference_pixel(SOURCE_PIXEL, grade)
    assert expected != pytest.approx(SOURCE_PIXEL, abs=2), expected

    # A stale revision must be rejected by the real set operation.
    with pytest.raises(fd.FilmError) as stale_edit:
        fd.edit_project_film(
            "grade-v3-parity", initial_revision,
            [{"op": "set", "clip": "i1", "field": "data-film-grade",
              "value": _v3_grade()}],
            require_base=True, source="grade-v3-parity-stale-test",
        )
    assert stale_edit.value.code == "REVISION_CONFLICT", stale_edit.value

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def preview_pixel() -> tuple[int, int, int]:
        payload = fd.film_payload("grade-v3-parity", fd.read_project_film("grade-v3-parity"))
        assert payload["rev"] == revision
        clip = payload["tracks"][0]["clips"][0]
        assert clip["grade_lut_data"] == LUT_TEXT
        with urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_port}{clip['grade_lut_url']}", timeout=30) as response:
            served = response.read()
        assert served == LUT_TEXT.encode("utf-8"), served[:64]
        assert hashlib.sha256(served).hexdigest() == clip["grade_lut_sha256"], (
            hashlib.sha256(served).hexdigest(), clip["grade_lut_sha256"], served[:64])
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 400, "height": 300})
            try:
                await page.goto(
                    f"http://127.0.0.1:{server.server_port}/static/film-runtime.html",
                    wait_until="load",
                )
                await page.evaluate("""() => {
                  window.__filmRuntimeMessages = [];
                  window.addEventListener('message', event => {
                    if (event.origin === window.location.origin) window.__filmRuntimeMessages.push(event.data);
                  });
                }""")
                await page.evaluate(
                    "(args) => window.postMessage({type:'film-runtime:load',data:args.data,rev:args.rev},"
                    "window.location.origin)",
                    {"data": payload, "rev": revision},
                )
                await page.wait_for_function(
                    "(rev) => window.__filmRuntimeMessages.some(m => m.type==='film-runtime:loaded' && m.rev===rev)",
                    arg=revision, timeout=15000,
                )
                await page.evaluate(
                    "() => window.postMessage({type:'film-runtime:render-frame',time:0,frame:1},"
                    "window.location.origin)"
                )
                await page.wait_for_function(
                    "() => window.__filmRuntimeMessages.some(m => m.type==='film-runtime:frame-ready'"
                    " && m.frame===1)",
                    timeout=20000,
                )
                frame_messages = await page.evaluate(
                    "() => window.__filmRuntimeMessages.filter(m => m.type==='film-runtime:frame-ready')")
                assert frame_messages and not frame_messages[0].get("error"), frame_messages
                screenshot = await page.locator("#stage").screenshot()
                return _pixel(screenshot)
            finally:
                await browser.close()

    try:
        preview = asyncio.run(preview_pixel())

        # Stale revision must be rejected by the look endpoint without producing a sheet.
        stale_request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/editor/film/look",
            data=json.dumps({"project_id": "grade-v3-parity",
                             "expected_revision": "stale-revision",
                             "max_samples": 1}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as stale_look:
            urllib.request.urlopen(stale_request, timeout=60)
        assert stale_look.value.code == 409, stale_look.value.code
        stale_body = json.loads(stale_look.value.read().decode("utf-8"))
        assert stale_body.get("code") == "REVISION_CONFLICT", stale_body

        look_request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/editor/film/look",
            data=json.dumps({"project_id": "grade-v3-parity",
                             "expected_revision": revision,
                             "max_samples": 1}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(look_request, timeout=180) as response:
                look = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise AssertionError({
                "status": exc.code,
                "body": exc.read().decode("utf-8", "replace"),
            }) from exc
        assert look.get("ok") is True, look
        assert look.get("revision") == revision, look
        with urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_port}{look['image_url']}", timeout=60) as response:
            sheet_bytes = response.read()
        assert sheet_bytes, "look contact sheet is empty"
        with Image.open(io.BytesIO(sheet_bytes)) as sheet:
            sheet = sheet.convert("RGB")
            cell = sheet.crop((0, 0, sheet.width // max(1, look["sheet"]["columns"]),
                               sheet.height // max(1, look["sheet"]["rows"])))
            look_pixel = cell.getpixel((cell.width // 2, cell.height // 2))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    # A stale revision must be rejected before encoding an MP4.
    with pytest.raises(film_render.FilmRenderError) as stale_render:
        film_render.render_project_film("grade-v3-parity", "stale-revision")
    assert stale_render.value.code == "REVISION_CONFLICT", stale_render.value

    rendered = film_render.render_project_film("grade-v3-parity", revision)
    assert rendered.get("ok") is True and rendered.get("mp4_path"), rendered
    mp4_path = Path(rendered["mp4_path"])
    assert mp4_path.is_file() and mp4_path.stat().st_size > 0
    frame_path = project / ".film" / "grade-v3-parity-frame.png"
    frame_path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required for the MP4 parity check"
    subprocess.run(
        [ffmpeg, "-y", "-ss", "0.5", "-i", str(mp4_path), "-frames:v", "1",
         str(frame_path)],
        check=True, capture_output=True, timeout=120,
    )
    mp4_pixel = _pixel(frame_path)
    assert fd.read_project_film("grade-v3-parity")["rev"] == revision

    assert preview == pytest.approx(expected, abs=6), (preview, expected)
    assert look_pixel == pytest.approx(expected, abs=6), (look_pixel, expected)
    assert mp4_pixel == pytest.approx(expected, abs=12), (mp4_pixel, expected)
