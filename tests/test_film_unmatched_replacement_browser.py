from __future__ import annotations

import asyncio
import importlib
import json
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

from playwright.async_api import async_playwright

from video_director import film_document as fd
from video_director import prober

SAMPLE = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=1920,height=1080"></head><body>
<section id="video-main" data-label="Main">
<unmatched id="slot-unmatched-browser" at="2.5" data-unmatched-duration="3.5" data-unmatched-requirement="Close-up of the brass key" data-unmatched-reason="NO_CANDIDATE"></unmatched>
</section></body></html>"""


class _DrainingThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that waits for its request-handler threads.

    The stdlib class marks handler threads as daemons, so ``server_close``
    returns without waiting for a handler still blocked in ``recv``.  A handler
    that outlives the test races with interpreter/native teardown.  Non-daemon
    workers plus ``block_on_close`` make ``server_close`` join every request
    thread, so the test can prove no server thread is alive afterwards.
    """

    daemon_threads = False
    block_on_close = True


def _clips(document):
    return {clip["id"]: clip for track in document["tracks"] for clip in track["clips"]}


def test_studio_library_selection_replaces_unmatched_slot_and_undo_restores_it(tmp_path, monkeypatch):
    storage_root = tmp_path / "storage"
    storage_root.mkdir()
    monkeypatch.setattr(fd.config, "composer_storage_root", lambda: storage_root)
    monkeypatch.setattr(
        prober,
        "probe_media",
        lambda _path: SimpleNamespace(
            has_video_stream=True,
            has_audio_stream=False,
            duration=12.0,
        ),
    )

    project_id = "film-unmatched-replace-browser"
    project_root = storage_root / project_id
    assets = project_root / "assets"
    assets.mkdir(parents=True)
    (assets / "replacement.mp4").write_bytes(b"test-media-bytes")
    manifest = [{
        "id": "fixture-unmatched-browser-asset",
        "type": "video",
        "file": "assets/replacement.mp4",
        "duration": 12.0,
        "description": "Verified replacement asset",
    }]
    (assets / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    film_path = project_root / fd.FILM_NAME
    film_path.write_text(SAMPLE, encoding="utf-8")
    fd.read_project_film(project_id)

    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage_root

    server = _DrainingThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    baseline_threads = {item.ident for item in threading.enumerate() if item.is_alive()}
    thread.start()

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            page_errors: list[str] = []
            page.on("pageerror", lambda error: page_errors.append(str(error)))

            async def accept_dialog(dialog):
                await dialog.accept()

            async def fulfill_assets(route):
                await route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps([{
                        "asset_id": "fixture-unmatched-browser-asset",
                        "type": "video",
                        "description": "Verified replacement asset",
                        "duration": 12,
                    }]),
                )

            page.on("dialog", accept_dialog)
            await page.route("**/api/assets_library*", fulfill_assets)
            try:
                response = await page.goto(
                    f"http://127.0.0.1:{server.server_port}/",
                    wait_until="domcontentloaded",
                )
                assert response and response.status == 200
                await page.wait_for_function("typeof window.filmStudioToggle === 'function'")
                await page.locator("#tab-editor").click()
                await page.locator("#pane-editor").wait_for(state="visible")
                await page.wait_for_function(
                    "() => { const select=document.querySelector('#editor-project');"
                    "return !!select && select.options.length>0; }"
                )
                await page.evaluate("""pid => {
                    const select=document.querySelector('#editor-project');
                    let option=[...select.options].find(item=>item.value===pid);
                    if(!option){option=new Option(pid,pid);select.add(option);}
                    select.value=pid;
                }""", project_id)
                await page.evaluate("window.filmStudioToggle()")
                await page.locator("#film-studio-panel.fs-studio-expanded").wait_for(state="visible")
                slot = page.locator(
                    '#fs-timeline .fs-clip[data-clip="slot-unmatched-browser"]'
                )
                await slot.wait_for(state="visible")
                await slot.click()
                await page.evaluate("window.filmStudioLoadLibrary()")
                asset_button = page.locator(
                    '[data-add-asset="fixture-unmatched-browser-asset"]'
                )
                await asset_button.wait_for(state="visible")

                async with page.expect_response(
                    lambda item: item.request.method == "POST"
                    and item.url.endswith("/api/editor/film/insert-asset"),
                    timeout=10000,
                ) as replace_response:
                    await asset_button.click()

                response = await replace_response.value
                assert response.status == 200, await response.text()
                payload = await response.json()
                assert payload["placement_mode"] == "replace-unmatched"
                assert payload["replaced_clip_id"] == "slot-unmatched-browser"

                replaced = fd.read_project_film(project_id)
                clip = _clips(replaced["doc"])["slot-unmatched-browser"]
                assert clip["tag"] == "video"
                assert clip["attrs"]["id"] == "slot-unmatched-browser"
                assert clip["attrs"]["at"] == "2.5"
                assert clip["attrs"]["src"].endswith("#t=0,3.5")
                assert clip["attrs"]["data-asset-id"] == "fixture-unmatched-browser-asset"

                await page.wait_for_function("""() => {
                    const state=window.filmStudioStore?.getSnapshot();
                    const inspector=document.querySelector('[data-react-clip-inspector="true"]');
                    return !!state && !state.busy && state.pendingTransaction===null &&
                        state.selectedId==='slot-unmatched-browser' &&
                        inspector?.getAttribute('data-clip-form-id')==='slot-unmatched-browser';
                }""", timeout=10000)

                async with page.expect_response(
                    lambda item: item.request.method == "POST"
                    and item.url.endswith("/api/editor/film/undo"),
                    timeout=10000,
                ) as undo_response:
                    await page.evaluate("() => window.filmStudioUndo()")
                assert (await undo_response.value).status == 200

                restored = fd.read_project_film(project_id)
                restored_slot = _clips(restored["doc"])["slot-unmatched-browser"]
                assert restored_slot["tag"] == "unmatched"
                assert restored_slot["attrs"]["data-unmatched-requirement"] == "Close-up of the brass key"
                assert film_path.read_text(encoding="utf-8") == SAMPLE
                assert not page_errors, f"browser JavaScript errors: {page_errors}"
            finally:
                await page.close()
                await browser.close()

    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert not thread.is_alive(), "serve_forever thread is still running after close"
    leftover = sorted(
        item.name for item in threading.enumerate()
        if item.is_alive() and item.ident not in baseline_threads
    )
    assert leftover == [], f"server threads outlived server_close: {leftover}"
