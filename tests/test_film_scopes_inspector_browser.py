"""Real Studio browser contract for the W2 Scopes inspector panel.

The W3 analyzer endpoint is mocked here with a deterministic, real-shaped
matrix fixture. Production code must fetch every matrix from the API and the
panel must never derive scope data from Grade parameters.
"""
from __future__ import annotations

import asyncio
import importlib
import io
import json
import threading
import time
from http.server import ThreadingHTTPServer

from PIL import Image
from playwright.async_api import async_playwright

from video_director import film_document as fd

FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=320,height=180"></head>
<body><section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,4" at="0"
 style="left:0px;top:0px;width:320px;height:180px;object-fit:contain">
</section></body></html>'''

HISTOGRAM_PEAKS = (40, 120, 200, 80)


def _matrix(rows: int, cols: int, value) -> list[list[float]]:
    return [[value(y, x) for x in range(cols)] for y in range(rows)]


def _sparse_histogram(peak: int) -> list[float]:
    values = [0.0] * 256
    values[peak] = 1.0
    if peak > 0:
        values[peak - 1] = 0.5
    if peak < 255:
        values[peak + 1] = 0.5
    return values


WAVEFORM = _matrix(96, 192, lambda y, x: 0.85 if (x + y) % 7 == 0 else 0.02)
PARADE_RED = _matrix(96, 96, lambda y, x: 0.9 if x < 24 else 0.02)
PARADE_GREEN = _matrix(96, 96, lambda y, x: 0.9 if 32 <= x < 56 else 0.02)
PARADE_BLUE = _matrix(96, 96, lambda y, x: 0.9 if 64 <= x < 88 else 0.02)
VECTORSCOPE = _matrix(
    128,
    128,
    lambda y, x: 1.0 if 50 <= x <= 78 and 44 <= y <= 84 else 0.0,
)

# Real W3 matrices are integer counts, not normalized 0..1 values.
COUNT_WAVEFORM = _matrix(96, 192, lambda y, x: (y * 192 + x) % 13)
COUNT_PARADE_RED = _matrix(96, 96, lambda y, x: (y * 7 + x) % 10)
COUNT_PARADE_GREEN = _matrix(96, 96, lambda y, x: (y * 3 + x * 5) % 10)
COUNT_PARADE_BLUE = _matrix(96, 96, lambda y, x: (y * 11 + x * 7) % 10)
COUNT_VECTORSCOPE = _matrix(128, 128, lambda y, x: (y * 128 + x) % 8)


def _count_histogram(offset: int) -> list[int]:
    return [max(0, 2000 - abs(index - offset) * 8) for index in range(256)]


def _scope_fixture(project_id: str, revision: str, at: float) -> dict:
    return {
        "ok": True,
        "project_id": project_id,
        "revision": revision,
        "time": at,
        "scopes": {
            "waveform": {"width": 192, "height": 96, "values": WAVEFORM},
            "rgb_parade": {
                "width": 96,
                "height": 96,
                "red": PARADE_RED,
                "green": PARADE_GREEN,
                "blue": PARADE_BLUE,
            },
            "histogram": {
                "red": _sparse_histogram(HISTOGRAM_PEAKS[0]),
                "green": _sparse_histogram(HISTOGRAM_PEAKS[1]),
                "blue": _sparse_histogram(HISTOGRAM_PEAKS[2]),
                "luma": _sparse_histogram(HISTOGRAM_PEAKS[3]),
            },
            "vectorscope": {"width": 128, "height": 128, "values": VECTORSCOPE},
            "source": "program-monitor",
            "color_domain": "display-referred sRGB encoded",
            "source_dimensions": {"width": 1920, "height": 1080},
            "sample_dimensions": {"width": 480, "height": 270},
            "sample_pixels": 129600,
        },
        "resource_snapshot": {"mode": "test"},
        "determinism_status": "PASS",
    }


def _count_scope_fixture(project_id: str, revision: str, at: float) -> dict:
    return {
        "ok": True,
        "project_id": project_id,
        "revision": revision,
        "time": at,
        "scopes": {
            "waveform": {"width": 192, "height": 96, "values": COUNT_WAVEFORM},
            "rgb_parade": {
                "width": 96,
                "height": 96,
                "red": COUNT_PARADE_RED,
                "green": COUNT_PARADE_GREEN,
                "blue": COUNT_PARADE_BLUE,
            },
            "histogram": {
                "red": _count_histogram(96),
                "green": _count_histogram(128),
                "blue": _count_histogram(160),
                "luma": _count_histogram(112),
            },
            "vectorscope": {"width": 128, "height": 128, "values": COUNT_VECTORSCOPE},
            "source": "program-monitor",
            "color_domain": "display-referred sRGB encoded",
            "source_dimensions": {"width": 1920, "height": 1080},
            "sample_dimensions": {"width": 480, "height": 270},
            "sample_pixels": 129600,
        },
        "resource_snapshot": {"mode": "test"},
        "determinism_status": "PASS",
    }


async def _open_studio(page, port: int, project_id: str) -> None:
    response = await page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
    assert response and response.status == 200
    await page.locator("#tab-editor").click()
    await page.locator("#pane-editor").wait_for(state="visible")
    await page.wait_for_function(
        "() => { const select=document.querySelector('#editor-project'); return !!select && select.options.length > 0; }"
    )
    await page.evaluate("""(pid) => {
      const select=document.querySelector('#editor-project');
      let option=[...select.options].find(item=>item.value===pid);
      if(!option){option=new Option(pid,pid);select.add(option);}
      select.value=pid;
    }""", project_id)
    await page.evaluate("window.filmStudioToggle()")
    await page.locator("#film-studio-panel.fs-studio-expanded").wait_for(state="visible")
    await page.locator('#fs-timeline .fs-clip[data-clip="i1"]').wait_for(state="visible")
    await page.locator("#fs-scopes-panel").wait_for(state="visible", timeout=10000)


async def _wait_status(page, status: str, timeout: float = 10000) -> None:
    await page.wait_for_function(
        "(status) => document.querySelector('#fs-scopes-panel')?.getAttribute('data-scopes-status') === status",
        arg=status,
        timeout=timeout,
    )


async def _canvas_ink(page, canvas_id: str) -> int:
    return int(await page.evaluate("""(id) => {
      const canvas=document.getElementById(id);
      if(!canvas||!canvas.width||!canvas.height) return -1;
      const context=canvas.getContext('2d');
      const pixels=context.getImageData(0,0,canvas.width,canvas.height).data;
      let ink=0;
      for(let index=0;index<pixels.length;index+=4){
        if(pixels[index]+pixels[index+1]+pixels[index+2]>24) ink+=1;
      }
      return ink;
    }""", canvas_id))


def _panel_attr(page, name: str) -> str:
    return page.evaluate(
        "(name) => document.querySelector('#fs-scopes-panel')?.getAttribute(name) || ''",
        name,
    )


def test_film_scopes_panel_browser_contract(tmp_path, monkeypatch):
    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage
    project_id = "scopes-inspector-browser"
    project = storage / project_id
    (project / "img").mkdir(parents=True)
    buffer = io.BytesIO()
    Image.new("RGB", (16, 9), (40, 80, 120)).save(buffer, format="PNG")
    (project / "img" / "p.png").write_bytes(buffer.getvalue())
    (project / fd.FILM_NAME).write_text(FILM, encoding="utf-8")

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    requests: list[dict] = []
    mode = {"value": "ok"}

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            errors: list[str] = []
            page.on(
                "pageerror",
                lambda error: errors.append(str(getattr(error, "stack", "") or error)),
            )

            async def scope_route(route):
                body = json.loads(route.request.post_data or "{}")
                requests.append(body)
                current = mode["value"]
                if current == "slow":
                    await asyncio.sleep(0.8)
                if current == "error":
                    await route.fulfill(
                        status=500,
                        content_type="application/json",
                        body=json.dumps({
                            "ok": False,
                            "code": "SCOPE_ANALYZER_UNAVAILABLE",
                            "error": "analyzer unavailable",
                        }),
                    )
                    return
                if current == "error-html":
                    await route.fulfill(
                        status=502,
                        content_type="text/plain",
                        body="bad gateway",
                    )
                    return
                revision = str(body.get("expected_revision", ""))
                if current == "stale":
                    revision = "stale-revision-000000"
                if current == "counts":
                    fixture = _count_scope_fixture(
                        str(body.get("project_id", "")), revision, float(body.get("time", 0))
                    )
                else:
                    fixture = _scope_fixture(
                        str(body.get("project_id", "")), revision, float(body.get("time", 0))
                    )
                await route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(fixture),
                )

            await page.route("**/api/editor/film/scopes", scope_route)
            try:
                await _open_studio(page, server.server_port, project_id)
                revision = await page.evaluate(
                    "() => window.filmStudioStore?.getSnapshot?.().revision || ''"
                )
                assert revision, "studio did not expose a FilmDocument revision"
                assert await _panel_attr(page, "data-scopes-revision") == revision

                # No automatic request on open, seek, or playhead movement.
                assert requests == [], requests
                await page.evaluate("window.filmStudioSeek(2)")
                await page.wait_for_function(
                    "() => Math.abs((window.filmStudioStore?.getSnapshot?.().playhead || 0) - 2) < 1e-6"
                )
                await asyncio.sleep(0.4)
                assert requests == [], requests

                # Manual refresh draws all four matrices.
                await page.locator("#fs-scopes-refresh").click()
                await _wait_status(page, "ready")
                assert len(requests) == 1, requests
                assert requests[0]["project_id"] == project_id
                assert requests[0]["expected_revision"] == revision
                assert abs(float(requests[0]["time"]) - 2.0) < 1e-6
                assert await _panel_attr(page, "data-scopes-time") == "2"
                assert await _panel_attr(page, "data-scopes-loaded-time") == "2"
                assert await _panel_attr(page, "data-scopes-loaded-revision") == revision
                assert await _panel_attr(page, "data-scopes-source") == "program-monitor"
                assert "display-referred sRGB" in await _panel_attr(page, "data-scopes-color-domain")
                assert await _panel_attr(page, "data-scopes-source-dimensions") == "1920 × 1080"
                assert await _panel_attr(page, "data-scopes-sample-dimensions") == "480 × 270"
                assert await _panel_attr(page, "data-scopes-sample-pixels") == "129600"
                assert await _panel_attr(page, "data-scopes-determinism") == "PASS"
                time_text = await page.locator("#fs-scopes-time").inner_text()
                revision_text = await page.locator("#fs-scopes-revision").inner_text()
                assert "00:02.000" in time_text, time_text
                assert revision_text == revision, revision_text
                status_text = await page.locator("#fs-scopes-status").inner_text()
                assert "revision" in status_text, status_text
                for canvas_id in (
                    "fs-scope-waveform",
                    "fs-scope-parade",
                    "fs-scope-histogram",
                    "fs-scope-vectorscope",
                ):
                    assert await _canvas_ink(page, canvas_id) > 0, canvas_id
                    assert await page.locator(f"#{canvas_id}").get_attribute("data-scope-ready") == "true"
                assert (
                    await page.locator("#fs-scope-histogram").get_attribute("data-histogram-peaks")
                    == ",".join(str(peak) for peak in HISTOGRAM_PEAKS)
                )
                description = await page.locator("#fs-scopes-panel").inner_text()
                assert "display-referred sRGB encoded" in description
                assert "不是实时" in description
                assert "不代表全分辨率" in description

                # Integer-count matrices (real W3 shape) must still render with
                # meaningful ink after peak normalization, not a near-black image.
                mode["value"] = "counts"
                await page.locator("#fs-scopes-refresh").click()
                await _wait_status(page, "ready")
                assert len(requests) == 2, requests
                assert await _panel_attr(page, "data-scopes-loaded-time") == "2"
                assert await _canvas_ink(page, "fs-scope-waveform") > 12000
                assert await _canvas_ink(page, "fs-scope-parade") > 5000
                assert await _canvas_ink(page, "fs-scope-histogram") > 1000
                assert await _canvas_ink(page, "fs-scope-vectorscope") > 1000
                mode["value"] = "ok"

                # Refresh is disabled while a request is in flight.
                mode["value"] = "slow"
                await page.locator("#fs-scopes-refresh").click()
                await page.wait_for_function(
                    "() => document.querySelector('#fs-scopes-refresh')?.disabled === true",
                    timeout=3000,
                )
                await _wait_status(page, "ready", timeout=10000)
                assert len(requests) == 3, requests
                mode["value"] = "ok"

                # Moving the playhead marks the loaded data stale and hides it.
                await page.evaluate("window.filmStudioSeek(3)")
                await _wait_status(page, "stale")
                assert await _panel_attr(page, "data-scopes-loaded-time") == ""
                for canvas_id in (
                    "fs-scope-waveform",
                    "fs-scope-parade",
                    "fs-scope-histogram",
                    "fs-scope-vectorscope",
                ):
                    assert await _canvas_ink(page, canvas_id) == 0, canvas_id
                    assert await page.locator(f"#{canvas_id}").get_attribute("data-scope-ready") == "false"
                stale_text = await page.locator("#fs-scopes-status").inner_text()
                assert "过期" in stale_text

                # A refresh at the new playhead becomes current again.
                await page.locator("#fs-scopes-refresh").click()
                await _wait_status(page, "ready")
                assert await _panel_attr(page, "data-scopes-loaded-time") == "3"
                assert await _canvas_ink(page, "fs-scope-waveform") > 0

                # Real HTTP errors are shown; old data is not kept as current.
                mode["value"] = "error"
                await page.locator("#fs-scopes-refresh").click()
                await _wait_status(page, "error")
                error_text = await page.locator("#fs-scopes-status").inner_text()
                assert "HTTP 500" in error_text, error_text
                assert "SCOPE_ANALYZER_UNAVAILABLE" in error_text, error_text
                assert "analyzer unavailable" in error_text, error_text
                assert await _panel_attr(page, "data-scopes-loaded-time") == ""
                assert await _canvas_ink(page, "fs-scope-histogram") == 0
                assert await page.locator("#fs-scope-histogram").get_attribute("data-scope-ready") == "false"

                # A non-JSON error body still reports the real HTTP status.
                mode["value"] = "error-html"
                await page.locator("#fs-scopes-refresh").click()
                await _wait_status(page, "error")
                html_error_text = await page.locator("#fs-scopes-status").inner_text()
                assert "HTTP 502" in html_error_text, html_error_text
                assert await _panel_attr(page, "data-scopes-loaded-time") == ""

                # A stale-revision response is discarded and reported.
                mode["value"] = "stale"
                await page.locator("#fs-scopes-refresh").click()
                await _wait_status(page, "stale")
                stale_response_text = await page.locator("#fs-scopes-status").inner_text()
                assert "revision" in stale_response_text, stale_response_text
                assert await _panel_attr(page, "data-scopes-loaded-revision") == ""
                assert await _canvas_ink(page, "fs-scope-vectorscope") == 0

                # Recovery keeps working after stale/error states.
                mode["value"] = "ok"
                await page.locator("#fs-scopes-refresh").click()
                await _wait_status(page, "ready")
                assert await _panel_attr(page, "data-scopes-loaded-revision") == revision
                assert await _canvas_ink(page, "fs-scope-vectorscope") > 0
                assert not errors, errors
            finally:
                await browser.close()

    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
