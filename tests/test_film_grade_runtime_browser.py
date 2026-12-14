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
