"""Real Chromium acceptance for the single Grade v1 frame transform."""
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


def _png_data_uri(color: tuple[int, int, int]) -> str:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _payload(grade: dict | None, lut_url: str = "", lut_sha: str = "") -> dict:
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
        "rev": "grade-runtime-rev",
        "stage": {"width": 32, "height": 32},
        "duration": 1,
        "render_css": "",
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
                "media_url": _png_data_uri((128, 64, 32)),
                "grade_lut_url": lut_url,
                "grade_lut_sha256": lut_sha,
            }],
        }],
    }


def _pixel(screenshot: bytes) -> tuple[int, int, int]:
    with Image.open(io.BytesIO(screenshot)) as image:
        image = image.convert("RGB")
        return image.getpixel((image.width // 2, image.height // 2))


def _alpha_band_png_data_uri() -> str:
    """32x32 RGBA PNG: alpha 0, 128 and 255 vertical bands over RGB (128,0,0)."""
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


def _single_clip_payload(media_url: str, grade: dict | None, revision: str,
                         render_css: str = "", lut_url: str = "",
                         lut_sha: str = "") -> dict:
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
        "render_css": render_css,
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


async def _render_stage(page, payload: dict, revision: str) -> bytes:
    await page.evaluate(
        "(args) => window.postMessage({type:'film-runtime:load',data:args.data,rev:args.rev},"
        "window.location.origin)",
        {"data": payload, "rev": revision},
    )
    await page.wait_for_function(
        "(rev) => window.__filmRuntimeMessages.some(m => m.type==='film-runtime:loaded' && m.rev===rev)",
        arg=revision, timeout=10000,
    )
    await page.evaluate(
        "() => window.postMessage({type:'film-runtime:render-frame',time:0,frame:1},"
        "window.location.origin)"
    )
    await page.wait_for_function(
        "() => window.__filmRuntimeMessages.some(m => m.type==='film-runtime:frame-ready'"
        " && m.frame===1 && !m.error)",
        timeout=15000,
    )
    return await page.locator("#stage").screenshot()


def _band_pixels(screenshot: bytes) -> dict[str, tuple[int, int, int]]:
    with Image.open(io.BytesIO(screenshot)) as image:
        frame = image.convert("RGB").resize((32, 32), Image.NEAREST)
    return {
        "alpha0": frame.getpixel((5, 16)),
        "alpha128": frame.getpixel((16, 16)),
        "alpha255": frame.getpixel((27, 16)),
    }


def _capture_payload(payload: dict, revision: str, args: list[str]) -> dict[str, tuple[int, int, int]]:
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
                screenshot = await _render_stage(page, payload, revision)
            finally:
                await browser.close()
        assert not errors, errors
        return _band_pixels(screenshot)

    try:
        return asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_grade_runtime_preserves_source_alpha_on_webgl_and_cpu():
    pytest.importorskip("playwright.async_api")

    payload = _single_clip_payload(
        _alpha_band_png_data_uri(),
        {"version": 1, "basic": {"exposure_ev": 1.0}},
        "grade-alpha-rev",
        render_css="#stage{background:#000000}",
    )
    webgl = _capture_payload(payload, "grade-alpha-rev", ["--no-sandbox"])
    cpu = _capture_payload(
        payload, "grade-alpha-rev", ["--no-sandbox", "--disable-webgl", "--disable-gpu"],
    )

    for bands in (webgl, cpu):
        assert bands["alpha0"] == pytest.approx((0, 0, 0), abs=8), bands
        assert bands["alpha128"] == pytest.approx((128, 0, 0), abs=10), bands
        assert bands["alpha255"] == pytest.approx((255, 0, 0), abs=10), bands
    for band in ("alpha0", "alpha128", "alpha255"):
        assert webgl[band] == pytest.approx(cpu[band], abs=6), (band, webgl, cpu)


def _capture_center_pixels(requests: list[tuple[dict, str]],
                           args: list[str]) -> list[tuple[int, int, int]]:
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
                screenshots = [await _render_stage(page, payload, revision)
                               for payload, revision in requests]
            finally:
                await browser.close()
        assert not errors, errors
        return [_pixel(screenshot) for screenshot in screenshots]

    try:
        return asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


DOMAIN_LUT_TEXT = (
    "LUT_1D_SIZE 2\n"
    "DOMAIN_MIN 0.25 0.25 0.25\n"
    "DOMAIN_MAX 0.75 0.75 0.75\n"
    "0 0 0\n"
    "1 1 1\n"
)


def test_grade_runtime_1d_lut_domain_matches_between_webgl_and_cpu():
    pytest.importorskip("playwright.async_api")

    lut_url = "data:text/plain," + DOMAIN_LUT_TEXT.replace("\n", "%0A").replace(" ", "%20")
    lut_sha = hashlib.sha256(DOMAIN_LUT_TEXT.encode("utf-8")).hexdigest()
    grade = {
        "version": 1,
        "basic": {"exposure_ev": 0.0},
        "lut": {"asset_id": "lut-domain", "strength": 1.0},
    }
    bright = _single_clip_payload(
        _png_data_uri((192, 192, 192)), grade, "grade-domain-bright", lut_url=lut_url, lut_sha=lut_sha,
    )
    dark = _single_clip_payload(
        _png_data_uri((32, 32, 32)), grade, "grade-domain-dark", lut_url=lut_url, lut_sha=lut_sha,
    )

    requests = [(bright, "grade-domain-bright"), (dark, "grade-domain-dark")]
    webgl = _capture_center_pixels(requests, ["--no-sandbox"])
    cpu = _capture_center_pixels(
        requests, ["--no-sandbox", "--disable-webgl", "--disable-gpu"])
    webgl = {"bright": webgl[0], "dark": webgl[1]}
    cpu = {"bright": cpu[0], "dark": cpu[1]}

    for result in (webgl, cpu):
        assert result["bright"] == pytest.approx((255, 255, 255), abs=5), result
        assert result["dark"] == pytest.approx((0, 0, 0), abs=5), result
    for layer in ("bright", "dark"):
        assert webgl[layer] == pytest.approx(cpu[layer], abs=5), (layer, webgl, cpu)


FLOAT_LUT_TEXT = "LUT_1D_SIZE 2\n0 0 0\n2 2 2\n"


def test_grade_runtime_preserves_lut_values_above_one_on_webgl_and_cpu():
    pytest.importorskip("playwright.async_api")

    lut_url = "data:text/plain," + FLOAT_LUT_TEXT.replace("\n", "%0A").replace(" ", "%20")
    lut_sha = hashlib.sha256(FLOAT_LUT_TEXT.encode("utf-8")).hexdigest()
    grade = {
        "version": 1,
        "basic": {"exposure_ev": 0.0},
        "lut": {"asset_id": "lut-float", "strength": 0.5},
    }
    payload = _single_clip_payload(
        _png_data_uri((192, 192, 192)), grade, "grade-float-rev", lut_url=lut_url, lut_sha=lut_sha,
    )
    requests = [(payload, "grade-float-rev")]
    webgl = _capture_center_pixels(requests, ["--no-sandbox"])[0]
    cpu = _capture_center_pixels(
        requests, ["--no-sandbox", "--disable-webgl", "--disable-gpu"])[0]

    # The 0 -> 2 LUT row at ~0.75 input maps to ~1.5; strength 0.5 pushes the
    # result above 1.0. RGB8 GPU uploads used to clamp that value to ~192.
    assert webgl == pytest.approx((255, 255, 255), abs=5), webgl
    assert cpu == pytest.approx((255, 255, 255), abs=5), cpu
    assert webgl == pytest.approx(cpu, abs=5), (webgl, cpu)


def test_grade_runtime_parse_grade_matches_document_contract():
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    import webui.server as web_server

    cases = {
        "version_true": '{"version": true}',
        "version_float": '{"version": 1.5}',
        "version_other": '{"version": 2}',
        "version_string": '{"version": "1"}',
        "space_null": '{"version": 1, "space": null}',
        "space_empty": '{"version": 1, "space": ""}',
        "space_zero": '{"version": 1, "space": 0}',
        "space_false": '{"version": 1, "space": false}',
        "basic_false": '{"version": 1, "basic": false}',
        "basic_zero": '{"version": 1, "basic": 0}',
        "basic_empty": '{"version": 1, "basic": ""}',
        "basic_null": '{"version": 1, "basic": null}',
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
                  const rejected = {};
                  for (const [name, text] of Object.entries(cases)) {
                    try { window.FilmGrade.parseGrade(text); rejected[name] = 'accepted'; }
                    catch (error) { rejected[name] = error.code; }
                  }
                  return {rejected, defaults: window.FilmGrade.parseGrade('{"version":1}')};
                }""", cases)
            finally:
                await browser.close()

    try:
        result = asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    for name in cases:
        assert result["rejected"][name] == "INVALID_GRADE", result
    defaults = result["defaults"]
    assert defaults["space"] == "rec709" and defaults["lut"] is None, defaults
    assert defaults["basic"] == {
        "exposure_ev": 0, "contrast": 1, "temperature_shift": 0, "tint_shift": 0, "saturation": 1,
    }, defaults


def test_grade_runtime_rejects_reversed_or_equal_lut_domain():
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    import webui.server as web_server

    cases = {
        "reversed": "LUT_1D_SIZE 2\nDOMAIN_MIN 0.75 0.25 0.25\nDOMAIN_MAX 0.25 0.75 0.75\n0 0 0\n1 1 1\n",
        "equal": "LUT_1D_SIZE 2\nDOMAIN_MIN 0.5 0.25 0.25\nDOMAIN_MAX 0.5 0.75 0.75\n0 0 0\n1 1 1\n",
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
                return await page.evaluate(
                    "(cases) => Object.fromEntries(Object.entries(cases).map(([name, text]) => {"
                    " try { window.FilmGrade.parseCube(text); return [name, 'accepted']; }"
                    " catch (error) { return [name, error.code]; } }))",
                    cases,
                )
            finally:
                await browser.close()

    try:
        result = asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert result == {"reversed": "LUT_INVALID_DOMAIN", "equal": "LUT_INVALID_DOMAIN"}, result


def test_grade_runtime_applies_basic_and_lut_in_one_frame_transform():
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    import webui.server as web_server

    lut_text = "LUT_1D_SIZE 2\n1 1 1\n0 0 0\n"
    lut_url = "data:text/plain," + lut_text.replace("\n", "%0A").replace(" ", "%20")
    lut_sha = hashlib.sha256(lut_text.encode("utf-8")).hexdigest()

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def render(page, payload: dict, revision: str) -> tuple[int, int, int]:
        await page.evaluate(
            "(args) => window.postMessage({type:'film-runtime:load',data:args.data,rev:args.rev},"
            "window.location.origin)",
            {"data": payload, "rev": revision},
        )
        await page.wait_for_function(
            "(rev) => window.__filmRuntimeMessages.some(m => m.type === 'film-runtime:loaded' && m.rev === rev)",
            arg=revision, timeout=10000,
        )
        await page.evaluate(
            "() => window.postMessage({type:'film-runtime:render-frame',time:0,frame:1},"
            "window.location.origin)"
        )
        await page.wait_for_function(
            "() => window.__filmRuntimeMessages.some(m => m.type === 'film-runtime:frame-ready' && m.frame === 1 && !m.error)",
            timeout=15000,
        )
        return _pixel(await page.locator("#stage").screenshot())

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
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
                baseline = await render(page, _payload(None), "grade-neutral-rev")
                exposed = await render(page, _payload({
                    "version": 1, "basic": {"exposure_ev": 1.0},
                }), "grade-exposure-rev")
                inverted = await render(page, _payload({
                    "version": 1,
                    "basic": {"exposure_ev": 0.0},
                    "lut": {"asset_id": "lut-invert", "strength": 1.0},
                }, lut_url=lut_url, lut_sha=lut_sha), "grade-lut-rev")
            finally:
                await browser.close()

        assert baseline == pytest.approx((128, 64, 32), abs=3), baseline
        assert exposed[0] >= 250, exposed
        assert exposed[1] == pytest.approx(128, abs=4), exposed
        assert exposed[2] == pytest.approx(64, abs=4), exposed
        assert inverted == pytest.approx((127, 191, 223), abs=5), inverted
        assert not errors, errors

    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _layout_payload(track_id: str, clips: list[dict]) -> dict:
    return {
        "exists": True,
        "rev": track_id,
        "stage": {"width": 64, "height": 64},
        "duration": 1,
        "render_css": "",
        "tracks": [{"id": track_id, "attrs": {}, "clips": clips}],
    }


def _layout_clip(clip_id: str, color: tuple[int, int, int], style: str,
                 grade: dict | None = None) -> dict:
    attrs = {"id": clip_id, "at": "0", "style": style}
    if grade is not None:
        attrs["data-film-grade"] = json.dumps(grade, separators=(",", ":"))
    return {
        "id": clip_id,
        "tag": "img",
        "at": 0, "end": 1, "duration": 1,
        "attrs": attrs,
        "src_in": 0, "src_out": 1,
        "media_url": _png_data_uri(color),
    }


def _split_png_data_uri(left: tuple[int, int, int], right: tuple[int, int, int]) -> str:
    image = Image.new("RGB", (64, 64), left)
    for x in range(32, 64):
        for y in range(64):
            image.putpixel((x, y), right)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def test_grade_runtime_preserves_overlap_mask_and_rotate():
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    import webui.server as web_server

    full = "left:0px;top:0px;width:64px;height:64px;object-fit:fill"
    exposure = {"version": 1, "basic": {"exposure_ev": 1.0}}
    overlap = _layout_payload("layout-overlap", [
        _layout_clip("overlap-bottom", (200, 40, 40), full),
        _layout_clip("overlap-top", (40, 40, 200), full, exposure),
    ])
    masked = _layout_payload("layout-mask", [
        _layout_clip("mask-bottom", (200, 40, 40), full),
        _layout_clip("mask-top", (40, 40, 200), full + ";clip-path:inset(0% 0% 0% 50%)", exposure),
    ])
    rotated = _layout_payload("layout-rotate", [
        _layout_clip("rotate-bottom", (200, 40, 200), full),
        {
            "id": "rotate-top", "tag": "img", "at": 0, "end": 1, "duration": 1,
            "attrs": {"id": "rotate-top", "at": "0",
                      "style": full + ";rotate:90deg",
                      "data-film-grade": json.dumps(exposure, separators=(",", ":"))},
            "src_in": 0, "src_out": 1,
            "media_url": _split_png_data_uri((100, 20, 20), (20, 100, 20)),
        },
    ])

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def capture():
        screenshots: dict[str, bytes] = {}
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 200, "height": 200})
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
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
                for index, payload in enumerate((overlap, masked, rotated), start=1):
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
                        "frame:frame}, window.location.origin)", index,
                    )
                    await page.wait_for_function(
                        "(frame) => window.__filmRuntimeMessages.some(m => m.type==='film-runtime:frame-ready'"
                        " && m.frame===frame && !m.error)",
                        arg=index, timeout=20000,
                    )
                    screenshots[revision] = await page.locator("#stage").screenshot()
            finally:
                await browser.close()
        assert not errors, errors
        return screenshots

    def pixel(screenshots: dict[str, bytes], revision: str, x: int, y: int) -> tuple[int, int, int]:
        with Image.open(io.BytesIO(screenshots[revision])) as image:
            frame = image.convert("RGB").resize((64, 64), Image.NEAREST)
            return frame.getpixel((x, y))

    try:
        screenshots = asyncio.run(capture())
        assert pixel(screenshots, "layout-overlap", 32, 32) == pytest.approx((80, 80, 255), abs=8)
        assert pixel(screenshots, "layout-mask", 8, 32) == pytest.approx((200, 40, 40), abs=8)
        assert pixel(screenshots, "layout-mask", 56, 32) == pytest.approx((80, 80, 255), abs=8)
        assert pixel(screenshots, "layout-rotate", 40, 8) == pytest.approx((200, 40, 40), abs=8)
        assert pixel(screenshots, "layout-rotate", 24, 56) == pytest.approx((40, 200, 40), abs=8)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _video_data_uri(tmp_path) -> str:
    import shutil
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required for the video Grade check"
    video = tmp_path / "grade-source.mp4"
    subprocess.run(
        [ffmpeg, "-y", "-f", "lavfi", "-i", "color=c=0x804020:s=32x32:r=10:d=0.6",
         "-pix_fmt", "yuv420p", str(video)],
        check=True, capture_output=True, timeout=120,
    )
    return "data:video/mp4;base64," + base64.b64encode(video.read_bytes()).decode("ascii")


def test_grade_runtime_applies_to_video_layers(tmp_path):
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    import webui.server as web_server

    payload = {
        "exists": True,
        "rev": "grade-video-rev",
        "stage": {"width": 32, "height": 32},
        "duration": 0.6,
        "render_css": "",
        "tracks": [{
            "id": "grade-video-track",
            "attrs": {},
            "clips": [{
                "id": "grade-video",
                "tag": "video",
                "at": 0,
                "end": 0.6,
                "duration": 0.6,
                "source_fps": 10,
                "attrs": {
                    "id": "grade-video",
                    "at": "0",
                    "style": "left:0px;top:0px;width:32px;height:32px;object-fit:fill",
                    "data-film-grade": json.dumps({
                        "version": 1, "basic": {"exposure_ev": 1.0},
                    }, separators=(",", ":")),
                },
                "src_in": 0,
                "src_out": 0.6,
                "media_url": _video_data_uri(tmp_path),
                "grade_lut_url": None,
                "grade_lut_sha256": None,
                "grade_lut_data": None,
            }],
        }],
    }

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 320, "height": 320})
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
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
                    {"data": payload, "rev": "grade-video-rev"},
                )
                await page.wait_for_function(
                    "() => window.__filmRuntimeMessages.some(m => m.type==='film-runtime:loaded')",
                    timeout=15000,
                )
                await page.evaluate(
                    "() => window.postMessage({type:'film-runtime:render-frame',time:0.1,frame:1},"
                    "window.location.origin)"
                )
                await page.wait_for_function(
                    "() => window.__filmRuntimeMessages.filter(m => m.type==='film-runtime:frame-ready')"
                    ".some(m => m.frame===1)",
                    timeout=30000,
                )
                messages = await page.evaluate(
                    "() => window.__filmRuntimeMessages.filter(m => m.type==='film-runtime:frame-ready')")
                assert not messages[0].get("error"), messages
                pixel = _pixel(await page.locator("#stage").screenshot())
            finally:
                await browser.close()
        assert pixel[0] >= 245, pixel
        assert pixel[1] == pytest.approx(128, abs=8), pixel
        assert pixel[2] == pytest.approx(64, abs=8), pixel
        assert not errors, errors

    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
