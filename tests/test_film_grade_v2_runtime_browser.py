"""Real-Chromium acceptance for Grade v2 Basic on WebGL and the CPU fallback."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import threading
from http.server import ThreadingHTTPServer

import pytest
from PIL import Image

QUAD_POINTS = {"dark": (8, 8), "bright": (24, 8), "mid": (8, 24), "saturated": (24, 24)}


def _png_data_uri(color: tuple[int, int, int]) -> str:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _quad_png_data_uri() -> str:
    image = Image.new("RGB", (32, 32))
    quadrants = {
        (0, 0): (20, 20, 20),
        (16, 0): (230, 230, 230),
        (0, 16): (128, 64, 32),
        (16, 16): (200, 30, 30),
    }
    for (left, top), color in quadrants.items():
        for x in range(left, left + 16):
            for y in range(top, top + 16):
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


def _v2_basic(**overrides: float) -> dict[str, float]:
    basic = {
        "exposure_ev": 0.0, "contrast": 1.0, "temperature_shift": 0.0,
        "tint_shift": 0.0, "saturation": 1.0,
        "vibrance": 0.0, "highlights": 0.0, "shadows": 0.0,
        "whites": 0.0, "blacks": 0.0,
    }
    basic.update(overrides)
    return basic


def _grade(media_url: str, grade: dict | None, revision: str) -> dict:
    attrs = {
        "id": "grade-img",
        "at": "0",
        "style": "left:0px;top:0px;width:32px;height:32px;object-fit:fill",
        "alt": "grade",
    }
    if grade is not None:
        attrs["data-film-grade"] = json.dumps(grade, separators=(",", ":"))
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
                "grade_lut_url": "",
                "grade_lut_sha256": "",
            }],
        }],
    }


def _pixels(screenshot: bytes, points=QUAD_POINTS) -> dict[str, tuple[int, int, int]]:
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


def _srgb_to_linear(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _linear_to_srgb(c: float) -> float:
    c = max(0.0, min(1.0, c))
    return 12.92 * c if c <= 0.0031308 else 1.055 * (c ** (1 / 2.4)) - 0.055


def test_v2_runtime_parse_acceptance_and_rejection():
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    import webui.server as web_server

    accepted = {
        "display": json.dumps({"version": 2, "basic": _v2_basic(blacks=10)}, separators=(",", ":")),
        "linear": json.dumps({"version": 2, "exposure_domain": "linear",
                              "basic": _v2_basic(highlights=-20)}, separators=(",", ":")),
    }
    rejected = {
        "version_three": json.dumps({"version": 3, "basic": _v2_basic()}, separators=(",", ":")),
        "missing_basic": '{"version":2}',
        "empty_basic": '{"version":2,"basic":{}}',
        "partial_basic": json.dumps({"version": 2, "basic": {
            key: value for key, value in _v2_basic().items() if key != "blacks"}}, separators=(",", ":")),
        "unknown_top": json.dumps({"version": 2, "basic": _v2_basic(), "extra": 1}, separators=(",", ":")),
        "unknown_basic": json.dumps({"version": 2, "basic": _v2_basic(midtones=1)}, separators=(",", ":")),
        "bad_domain": json.dumps({"version": 2, "exposure_domain": "aces",
                                  "basic": _v2_basic()}, separators=(",", ":")),
        "bool_control": json.dumps({"version": 2, "basic": _v2_basic(blacks=True)}, separators=(",", ":")),
        "out_of_range": json.dumps({"version": 2, "basic": _v2_basic(highlights=101)}, separators=(",", ":")),
        "v1_with_v2_key": json.dumps({"version": 1, "basic": {"vibrance": 10}}, separators=(",", ":")),
        "v1_with_domain": json.dumps({"version": 1, "exposure_domain": "linear"}, separators=(",", ":")),
        "nan_literal": '{"version":2,"basic":' + json.dumps(_v2_basic()).replace("0.0", "NaN", 1) + "}",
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
                  const result = {accepted: {}, rejected: {}};
                  for (const [name, text] of Object.entries(cases.accepted)) {
                    const grade = window.FilmGrade.parseGrade(text);
                    result.accepted[name] = {
                      version: grade.version,
                      domain: grade.exposure_domain,
                      keys: Object.keys(grade.basic).sort(),
                    };
                  }
                  for (const [name, text] of Object.entries(cases.rejected)) {
                    try { window.FilmGrade.parseGrade(text); result.rejected[name] = 'accepted'; }
                    catch (error) { result.rejected[name] = error.code; }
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

    assert result["accepted"]["display"]["version"] == 2
    assert result["accepted"]["display"]["domain"] == "display"
    assert result["accepted"]["linear"]["domain"] == "linear"
    for accepted_case in result["accepted"].values():
        assert accepted_case["keys"] == sorted(_v2_basic()), accepted_case
    for name in rejected:
        assert result["rejected"][name] == "INVALID_GRADE", (name, result)


def test_v2_display_exposure_matches_v1_and_v1_pixels_unchanged():
    pytest.importorskip("playwright.async_api")

    media = _png_data_uri((128, 64, 32))
    v1 = _grade(media, {"version": 1, "basic": {"exposure_ev": 1.0}}, "v2-v1-rev")
    v2 = _grade(media, {"version": 2, "exposure_domain": "display",
                        "basic": _v2_basic(exposure_ev=1.0)}, "v2-display-rev")
    neutral = _grade(media, None, "v2-neutral-rev")
    payloads = [neutral, v1, v2]
    webgl = _capture(payloads, ["--no-sandbox"])
    cpu = _capture(payloads, ["--no-sandbox", "--disable-webgl", "--disable-gpu"])

    for layer in (webgl, cpu):
        base = _pixels(layer["v2-neutral-rev"])["mid"]
        assert base == pytest.approx((128, 64, 32), abs=2), (layer, base)
        exposed_v1 = _pixels(layer["v2-v1-rev"])["mid"]
        exposed_v2 = _pixels(layer["v2-display-rev"])["mid"]
        assert exposed_v1[0] >= 250, exposed_v1
        assert exposed_v1[1] == pytest.approx(128, abs=3), exposed_v1
        assert exposed_v1[2] == pytest.approx(64, abs=3), exposed_v1
        assert exposed_v2 == pytest.approx(exposed_v1, abs=1), (exposed_v1, exposed_v2)
    assert _pixels(webgl["v2-v1-rev"])["mid"] == pytest.approx(
        _pixels(cpu["v2-v1-rev"])["mid"], abs=1)


def test_v2_linear_exposure_uses_srgb_eotf_and_oetf():
    pytest.importorskip("playwright.async_api")

    payload = _grade(
        _png_data_uri((128, 64, 32)),
        {"version": 2, "exposure_domain": "linear",
         "basic": _v2_basic(exposure_ev=1.0)},
        "v2-linear-rev",
    )
    expected = tuple(
        round(_linear_to_srgb(min(1.0, _srgb_to_linear(channel / 255) * 2.0)) * 255)
        for channel in (128, 64, 32)
    )
    webgl = _pixels(_capture([payload], ["--no-sandbox"])["v2-linear-rev"])["mid"]
    cpu = _pixels(_capture([payload], ["--no-sandbox", "--disable-webgl", "--disable-gpu"])[
        "v2-linear-rev"])["mid"]
    assert webgl == pytest.approx(expected, abs=3), (webgl, expected)
    assert cpu == pytest.approx(expected, abs=3), (cpu, expected)
    assert webgl == pytest.approx(cpu, abs=1), (webgl, cpu)
    # Linear exposure must differ from the encoded-domain display result.
    assert expected[0] < 240


def _fixtures(media: str) -> dict[str, dict]:
    fixtures = {"neutral": _grade(media, {
        "version": 2, "basic": _v2_basic()}, "v2-neutral-fixture")}
    for control in ("blacks", "shadows", "highlights", "whites", "vibrance"):
        fixtures[control + "_pos"] = _grade(media, {
            "version": 2, "basic": _v2_basic(**{control: 100})}, f"v2-{control}-pos")
        fixtures[control + "_neg"] = _grade(media, {
            "version": 2, "basic": _v2_basic(**{control: -100})}, f"v2-{control}-neg")
    fixtures["all_pos"] = _grade(media, {
        "version": 2, "basic": _v2_basic(
            blacks=100, shadows=100, highlights=100, whites=100, vibrance=100)},
        "v2-all-pos")
    fixtures["all_neg"] = _grade(media, {
        "version": 2, "basic": _v2_basic(
            blacks=-100, shadows=-100, highlights=-100, whites=-100, vibrance=-100)},
        "v2-all-neg")
    fixtures["tone_overlap"] = _grade(media, {
        "version": 2, "basic": _v2_basic(shadows=80, highlights=80, vibrance=40)},
        "v2-tone-overlap")
    return fixtures


CONTROL_POINT = {
    "blacks": "dark",
    "shadows": "mid",
    "highlights": "bright",
    "whites": "bright",
    "vibrance": "saturated",
}


def test_v2_controls_pixels_and_webgl_cpu_parity_are_within_one_code():
    pytest.importorskip("playwright.async_api")

    fixtures = _fixtures(_quad_png_data_uri())
    by_revision = {payload["rev"]: payload for payload in fixtures.values()}
    webgl = _capture(list(by_revision.values()), ["--no-sandbox"])
    cpu = _capture(list(by_revision.values()), ["--no-sandbox", "--disable-webgl", "--disable-gpu"])

    baseline = _pixels(cpu["v2-neutral-fixture"])
    max_diff = 0
    for revision in by_revision:
        gl_pixels = _pixels(webgl[revision])
        cpu_pixels = _pixels(cpu[revision])
        for point in QUAD_POINTS:
            for channel in range(3):
                max_diff = max(max_diff, abs(gl_pixels[point][channel] - cpu_pixels[point][channel]))
    assert max_diff <= 1, max_diff

    for control, point in CONTROL_POINT.items():
        positive = _pixels(cpu[f"v2-{control}-pos"])[point]
        negative = _pixels(cpu[f"v2-{control}-neg"])[point]
        if control == "vibrance":
            def chroma(pixel):
                return max(pixel) - min(pixel)
            assert chroma(positive) > chroma(baseline[point]), (control, positive, baseline[point])
            assert chroma(negative) < chroma(baseline[point]), (control, negative, baseline[point])
        else:
            assert sum(positive) > sum(baseline[point]), (control, positive, baseline[point])
            assert sum(negative) < sum(baseline[point]), (control, negative, baseline[point])
    # Combined and overlapping tone controls must actually move the frame.
    assert _pixels(cpu["v2-all-pos"]) != baseline
    assert _pixels(cpu["v2-all-neg"]) != baseline
    assert _pixels(cpu["v2-tone-overlap"]) != baseline


def test_v2_preserves_source_alpha_on_webgl_and_cpu():
    pytest.importorskip("playwright.async_api")

    payload = _grade(
        _alpha_band_png_data_uri(),
        {"version": 2, "basic": _v2_basic(blacks=60, vibrance=60)},
        "v2-alpha-rev",
    )
    points = {"alpha0": (5, 16), "alpha128": (16, 16), "alpha255": (27, 16)}
    webgl = _pixels(_capture([payload], ["--no-sandbox"])["v2-alpha-rev"], points)
    cpu = _pixels(_capture([payload], ["--no-sandbox", "--disable-webgl", "--disable-gpu"])[
        "v2-alpha-rev"], points)
    for bands in (webgl, cpu):
        assert bands["alpha0"] == pytest.approx((0, 0, 0), abs=8), bands
        assert bands["alpha255"] == pytest.approx((177, 20, 20), abs=8), bands
        assert bands["alpha128"] == pytest.approx((89, 10, 10), abs=10), bands
    for band in points:
        assert webgl[band] == pytest.approx(cpu[band], abs=6), (band, webgl, cpu)
