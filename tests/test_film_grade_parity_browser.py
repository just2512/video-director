"""Preview, look and MP4 must share one Grade frame transform."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

import pytest
from PIL import Image

from video_director import film_document as fd
from video_director import film_render
from video_director import project_manifest

LUT_TEXT = "LUT_1D_SIZE 2\n1 1 1\n0 0 0\n"
FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=320,height=180">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#000}</style></head>
<body><section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,1" at="0"
 style="left:0px;top:0px;width:320px;height:180px;object-fit:fill">
</section></body></html>'''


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
    project = storage / "grade-parity"
    (project / "img").mkdir(parents=True)
    (project / "assets" / "luts").mkdir(parents=True)
    buffer = io.BytesIO()
    Image.new("RGB", (320, 180), (128, 64, 32)).save(buffer, format="PNG")
    (project / "img" / "p.png").write_bytes(buffer.getvalue())
    (project / "assets" / "luts" / "invert.cube").write_bytes(LUT_TEXT.encode("utf-8"))
    digest = hashlib.sha256(LUT_TEXT.encode("utf-8")).hexdigest()
    project_manifest.merge_project_manifest_entries("grade-parity", [{
        "id": "lut-invert", "file": "assets/luts/invert.cube", "type": "lut",
        "name": "invert", "sha256": digest,
    }])
    (project / fd.FILM_NAME).write_text(FILM, encoding="utf-8")
    revision = fd.read_project_film("grade-parity")["rev"]
    fd.edit_project_film(
        "grade-parity", revision,
        [{"op": "set", "clip": "i1", "field": "data-film-grade",
          "value": {"version": 1, "basic": {"exposure_ev": 0.0},
                    "lut": {"asset_id": "lut-invert", "strength": 1.0}}}],
        require_base=True, source="grade-parity-test",
    )
    return storage, project


def test_preview_look_and_mp4_share_the_same_grade(tmp_path, monkeypatch):
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    storage, project = _setup(tmp_path, monkeypatch)
    import webui.server as web_server
    web_server = __import__("importlib").reload(web_server)
    web_server.COMPOSER_ROOT = storage

    revision = fd.read_project_film("grade-parity")["rev"]
    expected = (127, 191, 223)

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def preview_pixel() -> tuple[int, int, int]:
        payload = fd.film_payload("grade-parity", fd.read_project_film("grade-parity"))
        clip = payload["tracks"][0]["clips"][0]
        with urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_port}{clip['grade_lut_url']}", timeout=30) as response:
            served = response.read()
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
        look_request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/editor/film/look",
            data=json.dumps({"project_id": "grade-parity",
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
        with urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_port}{look['image_url']}", timeout=60) as response:
            sheet_bytes = response.read()
        with Image.open(io.BytesIO(sheet_bytes)) as sheet:
            sheet = sheet.convert("RGB")
            cell = sheet.crop((0, 0, sheet.width // max(1, look["sheet"]["columns"]),
                               sheet.height // max(1, look["sheet"]["rows"])))
            look_pixel = cell.getpixel((cell.width // 2, cell.height // 2))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    rendered = film_render.render_project_film("grade-parity", revision)
    assert rendered.get("ok") is True and rendered.get("mp4_path"), rendered
    mp4_path = Path(rendered["mp4_path"])
    assert mp4_path.is_file() and mp4_path.stat().st_size > 0
    frame_path = project / ".film" / "grade-parity-frame.png"
    frame_path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required for the MP4 parity check"
    subprocess.run(
        [ffmpeg, "-y", "-ss", "0.5", "-i", str(mp4_path), "-frames:v", "1",
         str(frame_path)],
        check=True, capture_output=True, timeout=120,
    )
    mp4_pixel = _pixel(frame_path)

    assert preview == pytest.approx(expected, abs=6), preview
    assert look_pixel == pytest.approx(expected, abs=6), look_pixel
    assert mp4_pixel == pytest.approx(expected, abs=12), mp4_pixel
