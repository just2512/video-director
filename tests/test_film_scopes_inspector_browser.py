"""Real Studio browser contract for the W2 Scopes inspector panel.

The success path is the real local WebUI server and the real W3
``/api/editor/film/scopes`` analyzer: a controlled tmp project, a generated PNG
fixture and the real Film Runtime composite. ``route.fulfill`` is used only for
the negative UI cases (HTTP 500, non-JSON 502, stale revision); the success
response is never mocked.
"""
from __future__ import annotations

import asyncio
import importlib
import io
import json
import threading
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


def _write_project(storage, project_id: str) -> None:
    project = storage / project_id
    (project / "img").mkdir(parents=True)
    image = Image.new("RGB", (320, 180))
    # Deterministic gradient: enough luma/chroma spread for every real scope
    # matrix to carry meaningful ink without any user media.
    image.putdata([
        (
            (x * 255) // 319,
            (y * 255) // 179,
            ((x + y) * 255) // (319 + 179),
        )
        for y in range(180)
        for x in range(320)
    ])
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    (project / "img" / "p.png").write_bytes(buffer.getvalue())
    (project / fd.FILM_NAME).write_text(FILM, encoding="utf-8")


def _matrix_sum(matrix) -> int:
    return sum(sum(row) for row in matrix)


def _tree_state(root):
    """File fingerprint used to prove the scopes request never publishes a look sheet."""
    if not root.exists():
        return None
    return {
        path.relative_to(root).as_posix(): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _argmax(values) -> int:
    best = 0
    for index in range(1, len(values)):
        if values[index] > values[best]:
            best = index
    return best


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


SCOPE_CANVASES = (
    "fs-scope-waveform",
    "fs-scope-parade",
    "fs-scope-histogram",
    "fs-scope-vectorscope",
)

# Deterministic gradient fixture: measured real-matrix ink is waveform 13721 /
# parade 12750 / histogram 65536 / vectorscope 150. Thresholds stay well below
# those values but high enough to reject a blank or near-black canvas.
MINIMUM_INK = {
    "fs-scope-waveform": 10000,
    "fs-scope-parade": 10000,
    "fs-scope-histogram": 60000,
    "fs-scope-vectorscope": 100,
}


async def _assert_canvases_empty(page) -> None:
    for canvas_id in SCOPE_CANVASES:
        assert await _canvas_ink(page, canvas_id) == 0, canvas_id
        assert await page.locator(f"#{canvas_id}").get_attribute("data-scope-ready") == "false"


async def _assert_canvases_drawn(page) -> None:
    for canvas_id in SCOPE_CANVASES:
        ink = await _canvas_ink(page, canvas_id)
        assert ink >= MINIMUM_INK[canvas_id], f"{canvas_id} ink={ink}"
        assert await page.locator(f"#{canvas_id}").get_attribute("data-scope-ready") == "true"


async def _click_refresh(page, timeout: float = 120000):
    async with page.expect_response(
        lambda response: response.url.endswith("/api/editor/film/scopes")
        and response.request.method == "POST",
        timeout=timeout,
    ) as info:
        await page.locator("#fs-scopes-refresh").click()
    response = await info.value
    payload = await response.json()
    await _wait_status(page, "ready", timeout=timeout)
    return response.status, payload


def test_film_scopes_panel_browser_contract(tmp_path, monkeypatch):
    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage
    web_server.STORAGE = storage.parent
    project_id = "scopes-inspector-browser"
    _write_project(storage, project_id)
    stage = fd.read_project_film(project_id)["doc"]["stage"]
    project = storage / project_id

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

            # The Studio filmstrip look preview publishes a contact sheet on
            # open. Wait for that independent request so the scopes cache check
            # only covers the scopes endpoint's own behavior.
            loop = asyncio.get_running_loop()
            look_finished = asyncio.Event()

            def _on_look_response(look_response):
                if (
                    look_response.url.endswith("/api/editor/film/look")
                    and look_response.request.method == "POST"
                ):
                    loop.call_soon_threadsafe(look_finished.set)

            page.on("response", _on_look_response)

            async def scope_route(route):
                body = json.loads(route.request.post_data or "{}")
                requests.append(body)
                current = mode["value"]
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
                if current == "stale":
                    await route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({
                            "ok": True,
                            "project_id": str(body.get("project_id", "")),
                            "revision": "stale-revision-000000",
                            "time": float(body.get("time", 0)),
                            "scopes": {},
                            "determinism_status": "PASS",
                        }),
                    )
                    return
                # Success must reach the real local WebUI analyzer. This route
                # only counts; it never fabricates the success response.
                assert current == "ok", current
                await route.continue_()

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
                await _assert_canvases_empty(page)
                # The Studio filmstrip look preview may publish its own contact
                # sheet; the scopes request must leave that cache untouched.
                look_dir = project / ".film" / "cache" / "look"
                try:
                    await asyncio.wait_for(look_finished.wait(), timeout=120)
                except asyncio.TimeoutError:
                    pass
                previous_look_state = object()
                look_state = _tree_state(look_dir)
                for _ in range(30):
                    if look_state == previous_look_state:
                        break
                    previous_look_state = look_state
                    await asyncio.sleep(0.1)
                    look_state = _tree_state(look_dir)

                # Manual refresh hits the real API. The button is disabled while
                # the real render/analysis is in flight and cannot be re-clicked.
                async with page.expect_response(
                    lambda response: response.url.endswith("/api/editor/film/scopes")
                    and response.request.method == "POST",
                    timeout=120000,
                ) as info:
                    await page.locator("#fs-scopes-refresh").click()
                    await page.wait_for_function(
                        "() => { const button=document.querySelector('#fs-scopes-refresh');"
                        " return button?.disabled === true"
                        " && button?.getAttribute('data-scopes-pending') === 'true'; }",
                        timeout=10000,
                    )
                response = await info.value
                real = await response.json()
                await _wait_status(page, "ready", timeout=120000)
                assert response.status == 200, real
                assert len(requests) == 1, requests
                assert requests[0]["project_id"] == project_id
                assert requests[0]["expected_revision"] == revision
                assert abs(float(requests[0]["time"]) - 2.0) < 1e-6
                assert await page.locator("#fs-scopes-refresh").is_enabled()
                assert (
                    await page.locator("#fs-scopes-refresh").get_attribute("data-scopes-pending")
                    == "false"
                )

                # Assert against the real response values, not a fixture.
                assert real["ok"] is True
                assert real["project_id"] == project_id
                assert real["revision"] == revision
                assert real["time"] == 2.0
                assert real["determinism_status"] == "PASS"
                scopes = real["scopes"]
                assert scopes["source"] == "film-runtime-composited-frame"
                assert scopes["color_domain"] == "display-referred-srgb-encoded"
                assert scopes["source_dimensions"] == stage, scopes["source_dimensions"]
                sample_width = scopes["sample_dimensions"]["width"]
                sample_height = scopes["sample_dimensions"]["height"]
                sample_pixels = scopes["sample_pixels"]
                assert sample_pixels == sample_width * sample_height
                # Every real matrix accounts for exactly the sampled pixels.
                assert _matrix_sum(scopes["waveform"]["values"]) == sample_pixels
                assert _matrix_sum(scopes["rgb_parade"]["red"]) == sample_pixels
                assert _matrix_sum(scopes["rgb_parade"]["green"]) == sample_pixels
                assert _matrix_sum(scopes["rgb_parade"]["blue"]) == sample_pixels
                assert _matrix_sum(scopes["vectorscope"]["values"]) == sample_pixels
                for channel in ("red", "green", "blue", "luma"):
                    assert sum(scopes["histogram"][channel]) == sample_pixels, channel

                assert await _panel_attr(page, "data-scopes-loaded-time") == "2"
                assert await _panel_attr(page, "data-scopes-loaded-revision") == revision
                assert (
                    await _panel_attr(page, "data-scopes-source")
                    == "film-runtime-composited-frame"
                )
                assert (
                    await _panel_attr(page, "data-scopes-color-domain")
                    == "display-referred sRGB encoded"
                )
                assert await _panel_attr(page, "data-scopes-source-dimensions") == (
                    f"{stage['width']} × {stage['height']}"
                )
                assert await _panel_attr(page, "data-scopes-sample-dimensions") == (
                    f"{sample_width} × {sample_height}"
                )
                assert await _panel_attr(page, "data-scopes-sample-pixels") == str(sample_pixels)
                assert await _panel_attr(page, "data-scopes-determinism") == "PASS"
                time_text = await page.locator("#fs-scopes-time").inner_text()
                revision_text = await page.locator("#fs-scopes-revision").inner_text()
                assert "00:02.000" in time_text, time_text
                assert revision_text == revision, revision_text
                expected_peaks = ",".join(
                    str(_argmax(scopes["histogram"][channel]))
                    for channel in ("red", "green", "blue", "luma")
                )
                assert (
                    await page.locator("#fs-scope-histogram").get_attribute("data-histogram-peaks")
                    == expected_peaks
                )
                await _assert_canvases_drawn(page)
                assert _tree_state(look_dir) == look_state, "scopes request touched .film/cache/look"

                description = await page.locator("#fs-scopes-panel").inner_text()
                assert "film-runtime-composited-frame" in description
                assert "display-referred sRGB encoded" in description
                assert "不是实时" in description
                assert "不代表全分辨率" in description
                lowered = description.lower()
                assert "program-monitor" not in lowered
                assert "scene-linear" not in lowered
                assert "scene linear" not in lowered

                # Real HTTP errors are shown; old data is not kept as current.
                mode["value"] = "error"
                await page.locator("#fs-scopes-refresh").click()
                await _wait_status(page, "error", timeout=120000)
                error_text = await page.locator("#fs-scopes-status").inner_text()
                assert "HTTP 500" in error_text, error_text
                assert "SCOPE_ANALYZER_UNAVAILABLE" in error_text, error_text
                assert "analyzer unavailable" in error_text, error_text
                assert await _panel_attr(page, "data-scopes-loaded-time") == ""
                await _assert_canvases_empty(page)
                assert len(requests) == 2, requests

                # A non-JSON error body still reports the real HTTP status.
                mode["value"] = "error-html"
                await page.locator("#fs-scopes-refresh").click()
                await _wait_status(page, "error", timeout=120000)
                html_error_text = await page.locator("#fs-scopes-status").inner_text()
                assert "HTTP 502" in html_error_text, html_error_text
                assert await _panel_attr(page, "data-scopes-loaded-time") == ""
                assert len(requests) == 3, requests

                # A stale-revision response is discarded and reported.
                mode["value"] = "stale"
                await page.locator("#fs-scopes-refresh").click()
                await _wait_status(page, "stale", timeout=120000)
                stale_response_text = await page.locator("#fs-scopes-status").inner_text()
                assert "revision" in stale_response_text, stale_response_text
                assert await _panel_attr(page, "data-scopes-loaded-revision") == ""
                await _assert_canvases_empty(page)
                assert len(requests) == 4, requests

                # Recovery through the real API keeps working after error/stale.
                mode["value"] = "ok"
                status, recovered = await _click_refresh(page)
                assert status == 200, recovered
                assert recovered["revision"] == revision
                assert recovered["time"] == 2.0
                assert await _panel_attr(page, "data-scopes-loaded-revision") == revision
                await _assert_canvases_drawn(page)
                assert len(requests) == 5, requests

                # Moving the playhead after a result clears the canvases and
                # marks the loaded data stale. No request is sent by the move.
                await page.evaluate("window.filmStudioSeek(3)")
                await _wait_status(page, "stale")
                assert await _panel_attr(page, "data-scopes-loaded-time") == ""
                await _assert_canvases_empty(page)
                stale_text = await page.locator("#fs-scopes-status").inner_text()
                assert "过期" in stale_text
                assert len(requests) == 5, requests

                # A refresh at the new playhead becomes current again.
                status, moved = await _click_refresh(page)
                assert status == 200, moved
                assert moved["time"] == 3.0
                assert await _panel_attr(page, "data-scopes-loaded-time") == "3"
                await _assert_canvases_drawn(page)
                assert len(requests) == 6, requests

                # A revision change after a result also clears the canvases.
                await page.evaluate(
                    "(value) => window.filmStudioStore.setField('revision', value)",
                    revision + "-changed",
                )
                await _wait_status(page, "stale")
                await _assert_canvases_empty(page)
                await page.evaluate(
                    "(value) => window.filmStudioStore.setField('revision', value)",
                    revision,
                )
                await _wait_status(page, "ready")
                await _assert_canvases_drawn(page)
                assert len(requests) == 6, requests

                assert not errors, errors
            finally:
                await browser.close()

    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
