from __future__ import annotations

import asyncio
import base64
import importlib
import json
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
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


# ---------------------------------------------------------------------------
# UNMATCHED replacement preview (batch H)
#
# These tests drive the real webui server + real Chromium against the frozen
# preview DOM contract:
#   [data-preview-asset], #fs-unmatched-replace-preview,
#   data-preview-state / data-preview-base-revision,
#   [data-preview-thumbnail] / [data-preview-confirm] / [data-preview-cancel]
# The preview opening/cancel/invalidated paths must never write film.html;
# only confirm may call the existing window.filmStudioAddAsset path.
# ---------------------------------------------------------------------------

PROJECT_ID = "film-unmatched-preview-browser"
OTHER_PROJECT_ID = "film-unmatched-preview-other"
SLOT_ID = "slot-unmatched-browser"

VIDEO_ASSET = "fixture-preview-video"
IMAGE_ASSET = "fixture-preview-image"
AUDIO_ASSET = "fixture-preview-audio"
GHOST_ASSET = "fixture-preview-ghost"

_FILM_WRITE_PATHS = {"/api/editor/film/insert-asset", "/api/editor/film/edit"}

# Smallest decodable PNG (1x1). Chromium must actually decode it before the
# preview reports "ready".
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)

PREVIEW_MANIFEST = [
    {
        "id": VIDEO_ASSET,
        "type": "video",
        "file": "assets/replacement.mp4",
        "duration": 12.0,
        "description": "Verified video replacement",
    },
    {
        "id": IMAGE_ASSET,
        "type": "image",
        "file": "assets/still.jpg",
        "duration": 5.0,
        "description": "Verified still replacement",
    },
    {
        "id": AUDIO_ASSET,
        "type": "audio",
        "file": "assets/score.wav",
        "duration": 12.0,
        "description": "Audio candidate",
    },
]

# Ghost asset is advertised by the mocked /api/assets_library but deliberately
# absent from every project manifest.
LIBRARY_RESPONSE = [
    {"asset_id": VIDEO_ASSET, "type": "video", "duration": 12, "description": "Verified video replacement"},
    {"asset_id": IMAGE_ASSET, "type": "image", "duration": 5, "description": "Verified still replacement"},
    {"asset_id": AUDIO_ASSET, "type": "audio", "duration": 12, "description": "Audio candidate"},
    {"asset_id": GHOST_ASSET, "type": "video", "duration": 12, "description": "Ghost asset absent from manifest"},
]

MULTI_SAMPLE = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=1920,height=1080"></head><body>
<section id="video-main" data-label="Main">
<video id="slot-other" src="../assets/other.mp4#t=0,2" at="8"></video>
<unmatched id="slot-unmatched-browser" at="2.5" data-unmatched-duration="3.5" data-unmatched-requirement="Close-up of the brass key" data-unmatched-reason="NO_CANDIDATE"></unmatched>
</section></body></html>"""

SECOND_SAMPLE = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=1920,height=1080"></head><body>
<section id="video-main" data-label="Main">
<unmatched id="slot-other-project" at="1" data-unmatched-duration="2" data-unmatched-requirement="Second project shot" data-unmatched-reason="NO_CANDIDATE"></unmatched>
</section></body></html>"""


def _default_probe(_path):
    return SimpleNamespace(has_video_stream=True, has_audio_stream=False, duration=12.0)


def _short_probe(_path):
    # Catalog duration is 12.0s, but the authoritative real probe says 1.0s.
    return SimpleNamespace(has_video_stream=True, has_audio_stream=False, duration=1.0)


def _prepare_storage(tmp_path, monkeypatch, films, manifest, probe):
    storage_root = tmp_path / "storage"
    storage_root.mkdir()
    monkeypatch.setattr(fd.config, "composer_storage_root", lambda: storage_root)
    monkeypatch.setattr(prober, "probe_media", probe)

    film_paths = {}
    for project_id, film_html in films.items():
        project_root = storage_root / project_id
        assets = project_root / "assets"
        assets.mkdir(parents=True)
        for name in ("replacement.mp4", "still.jpg", "score.wav", "other.mp4"):
            (assets / name).write_bytes(b"test-media-bytes")
        if manifest is not None and project_id == PROJECT_ID:
            (assets / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
            )
        film_path = project_root / fd.FILM_NAME
        film_path.write_text(film_html, encoding="utf-8")
        film_paths[project_id] = film_path

    for project_id in films:
        state = fd.read_project_film(project_id)
        assert state["exists"], f"fixture film.html did not parse: {project_id}"
    return storage_root, film_paths


def _start_server(storage_root):
    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage_root
    server = _DrainingThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    baseline_threads = {item.ident for item in threading.enumerate() if item.is_alive()}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, baseline_threads


def _stop_server(server, thread, baseline_threads):
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    assert not thread.is_alive(), "serve_forever thread is still running after close"
    leftover = sorted(
        item.name for item in threading.enumerate()
        if item.is_alive() and item.ident not in baseline_threads
    )
    assert leftover == [], f"server threads outlived server_close: {leftover}"


def _record_film_write(request, writes):
    if request.method != "POST":
        return
    path = urlsplit(request.url).path
    if path not in _FILM_WRITE_PATHS:
        return
    try:
        payload = request.post_data_json
    except (TypeError, ValueError, PlaywrightError):
        payload = None
    writes.append({"path": path, "payload": payload, "url": request.url})


def _run_studio_browser(tmp_path, monkeypatch, scenario, *, films, manifest=None, probe=None):
    """Boot one real server + Chromium page and hand it to ``scenario``."""
    storage_root, film_paths = _prepare_storage(
        tmp_path, monkeypatch, films, manifest, probe or _default_probe
    )
    server, thread, baseline_threads = _start_server(storage_root)
    try:
        async def main():
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(headless=True)
                page = await browser.new_page(viewport={"width": 1440, "height": 1100})
                errors: list[str] = []
                writes: list[dict] = []

                async def accept_dialog(dialog):
                    await dialog.accept()

                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on("dialog", accept_dialog)
                page.on("request", lambda request: _record_film_write(request, writes))
                try:
                    response = await page.goto(
                        f"http://127.0.0.1:{server.server_port}/",
                        wait_until="domcontentloaded",
                    )
                    assert response and response.status == 200
                    await page.wait_for_function("typeof window.filmStudioToggle === 'function'")
                    await scenario(page, errors, writes, film_paths)
                finally:
                    await page.close()
                    await browser.close()

        asyncio.run(main())
    finally:
        _stop_server(server, thread, baseline_threads)


async def _route_library(page, assets=None):
    body = json.dumps(LIBRARY_RESPONSE if assets is None else assets)

    async def fulfill(route):
        await route.fulfill(status=200, content_type="application/json", body=body)

    await page.route("**/api/assets_library*", fulfill)


async def _route_thumbnails(page, status=200):
    async def fulfill(route):
        if status == 200:
            await route.fulfill(
                status=200,
                content_type="image/png",
                body=PNG_1X1,
                headers={"Cache-Control": "no-store"},
            )
        else:
            await route.fulfill(
                status=404,
                content_type="application/json",
                body=json.dumps({"ok": False, "error": "素材不存在"}),
            )

    await page.route("**/api/asset_thumbnail*", fulfill)


async def _open_studio(page, project_id):
    await page.locator("#tab-editor").click()
    await page.locator("#pane-editor").wait_for(state="visible")
    await page.wait_for_function(
        "() => { const select=document.querySelector('#editor-project');"
        "return !!select && select.options.length>0; }"
    )
    await page.evaluate(
        """pid => {
            const select=document.querySelector('#editor-project');
            let option=[...select.options].find(item=>item.value===pid);
            if(!option){option=new Option(pid,pid);select.add(option);}
            select.value=pid;
        }""",
        project_id,
    )
    await page.evaluate("window.filmStudioToggle()")
    await page.locator("#film-studio-panel.fs-studio-expanded").wait_for(state="visible")
    await page.wait_for_function(
        """pid => {
            const state=window.filmStudioStore?.getSnapshot();
            return !!state && state.projectId===pid && !!state.revision && state.busy===false;
        }""",
        arg=project_id,
        timeout=15000,
    )


async def _select_clip(page, clip_id):
    clip = page.locator(f'#fs-timeline .fs-clip[data-clip="{clip_id}"]')
    await clip.wait_for(state="visible")
    await clip.click()
    await page.wait_for_function(
        "id => window.filmStudioStore?.getSnapshot()?.selectedId===id",
        arg=clip_id,
        timeout=10000,
    )


async def _load_library(page, expected_preview_asset=None):
    await page.evaluate("() => window.filmStudioLoadLibrary()")
    await page.wait_for_function(
        "() => !!document.querySelector('[data-react-asset-list=\"true\"]')",
        timeout=15000,
    )
    if expected_preview_asset:
        await page.locator(
            f'[data-preview-asset="{expected_preview_asset}"]'
        ).wait_for(state="visible", timeout=15000)


async def _store_revision(page):
    return await page.evaluate("() => window.filmStudioStore.getSnapshot().revision")


async def _open_preview(page, asset_id, *, expected_state="ready"):
    button = page.locator(f'[data-preview-asset="{asset_id}"]')
    await button.wait_for(state="visible", timeout=15000)
    await button.click()
    container = page.locator("#fs-unmatched-replace-preview")
    await container.wait_for(state="visible", timeout=15000)
    await page.wait_for_function(
        """state => {
            const el=document.querySelector('#fs-unmatched-replace-preview');
            return !!el && el.getAttribute('data-preview-state')===state;
        }""",
        arg=expected_state,
        timeout=20000,
    )
    return await container.get_attribute("data-preview-base-revision")


async def _wait_preview_invalidated(page, base_revision):
    await page.wait_for_function(
        """base => {
            const el=document.querySelector('#fs-unmatched-replace-preview');
            if(!el) return true;
            const visible=el.getClientRects().length>0 && getComputedStyle(el).display!=='none';
            if(!visible) return true;
            const state=el.getAttribute('data-preview-state');
            return state==='stale' || state==='error' ||
                el.getAttribute('data-preview-base-revision')!==base;
        }""",
        arg=base_revision,
        timeout=15000,
    )


async def _try_confirm(page):
    """Click confirm only when the frozen contract leaves it actionable."""
    confirm = page.locator("#fs-unmatched-replace-preview [data-preview-confirm]")
    try:
        if await confirm.count() == 0:
            return False
        if not await confirm.is_visible():
            return False
        if await confirm.is_disabled():
            return False
        await confirm.click(timeout=3000)
        # Negative assertion only: give an incorrectly-enabled confirm one
        # bounded window to surface a write request before the test proves none.
        await page.wait_for_timeout(500)
        return True
    except PlaywrightError:
        return False


async def _wait_store_idle(page):
    await page.wait_for_function(
        """() => {
            const state=window.filmStudioStore?.getSnapshot();
            return !!state && state.busy===false && state.pendingTransaction===null;
        }""",
        timeout=15000,
    )


def test_A_preview_open_is_read_only_and_shows_real_thumbnail(tmp_path, monkeypatch):
    async def scenario(page, errors, writes, film_paths):
        film_path = film_paths[PROJECT_ID]
        await _route_library(page)
        await _route_thumbnails(page)
        await _open_studio(page, PROJECT_ID)
        revision_before = await _store_revision(page)
        bytes_before = film_path.read_bytes()
        await _select_clip(page, SLOT_ID)
        await _load_library(page, VIDEO_ASSET)

        writes_before = len(writes)
        preview_base = await _open_preview(page, VIDEO_ASSET)
        assert preview_base == revision_before, (preview_base, revision_before)

        # Chromium must actually decode the routed thumbnail bytes.
        await page.wait_for_function(
            """() => {
                const img=document.querySelector('#fs-unmatched-replace-preview [data-preview-thumbnail]');
                return !!img && img.complete && img.naturalWidth>0;
            }""",
            timeout=15000,
        )
        src = await page.locator(
            "#fs-unmatched-replace-preview [data-preview-thumbnail]"
        ).get_attribute("src")
        assert f"asset_id={VIDEO_ASSET}" in src
        assert f"project_id={PROJECT_ID}" in src

        # A. Opening a preview must be a pure read.
        assert [item["path"] for item in writes[writes_before:]] == []
        assert film_path.read_bytes() == bytes_before
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision_before
        assert await _store_revision(page) == revision_before
        assert not errors, f"browser JavaScript errors: {errors}"

    _run_studio_browser(
        tmp_path,
        monkeypatch,
        scenario,
        films={PROJECT_ID: SAMPLE},
        manifest=PREVIEW_MANIFEST,
    )


def test_B_cancel_discards_preview_without_writes_and_reopens_fresh(tmp_path, monkeypatch):
    async def scenario(page, errors, writes, film_paths):
        film_path = film_paths[PROJECT_ID]
        await _route_library(page)
        await _route_thumbnails(page)
        thumbnail_requests: list[str] = []
        page.on(
            "request",
            lambda request: thumbnail_requests.append(request.url)
            if "/api/asset_thumbnail" in request.url and VIDEO_ASSET in request.url
            else None,
        )
        await _open_studio(page, PROJECT_ID)
        revision_before = await _store_revision(page)
        bytes_before = film_path.read_bytes()
        await _select_clip(page, SLOT_ID)
        await _load_library(page, VIDEO_ASSET)

        await _open_preview(page, VIDEO_ASSET)
        assert thumbnail_requests, "preview never requested its thumbnail"

        await page.locator("#fs-unmatched-replace-preview [data-preview-cancel]").click()
        await page.wait_for_function(
            "() => !document.querySelector('#fs-unmatched-replace-preview')",
            timeout=5000,
        )
        assert writes == []
        assert film_path.read_bytes() == bytes_before
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision_before

        # B. Reopening builds a new snapshot instead of reusing the cancelled one.
        preview_base = await _open_preview(page, VIDEO_ASSET)
        assert preview_base == await _store_revision(page) == revision_before
        # Chromium may serve a repeated same-src image from its decoded memory
        # cache on Linux, so a second network request is not guaranteed; the
        # contract is that the reopened preview reaches "ready" with a decoded
        # thumbnail rather than inheriting the cancelled state.
        assert thumbnail_requests, "preview never requested its thumbnail"
        reopened_decoded = await page.evaluate(
            """() => {
                const img=document.querySelector(
                    '#fs-unmatched-replace-preview [data-preview-thumbnail]');
                return !!img && img.complete && img.naturalWidth > 0;
            }"""
        )
        assert reopened_decoded, "reopened preview did not decode its thumbnail"
        assert writes == []
        assert film_path.read_bytes() == bytes_before
        assert not errors, f"browser JavaScript errors: {errors}"

    _run_studio_browser(
        tmp_path,
        monkeypatch,
        scenario,
        films={PROJECT_ID: SAMPLE},
        manifest=PREVIEW_MANIFEST,
    )


def test_C_confirm_posts_once_with_preview_revision_and_undo_restores_bytes(tmp_path, monkeypatch):
    async def scenario(page, errors, writes, film_paths):
        film_path = film_paths[PROJECT_ID]
        await _route_library(page)
        await _route_thumbnails(page)
        await _open_studio(page, PROJECT_ID)
        await _select_clip(page, SLOT_ID)
        await _load_library(page, VIDEO_ASSET)

        preview_base = await _open_preview(page, VIDEO_ASSET)
        assert preview_base == await _store_revision(page)
        writes_before = len(writes)

        async with page.expect_response(
            lambda response: response.request.method == "POST"
            and urlsplit(response.url).path == "/api/editor/film/insert-asset",
            timeout=15000,
        ) as replace_response:
            await page.locator(
                "#fs-unmatched-replace-preview [data-preview-confirm]"
            ).click()
        response = await replace_response.value
        assert response.status == 200, await response.text()
        await _wait_store_idle(page)

        new_writes = writes[writes_before:]
        assert [item["path"] for item in new_writes] == ["/api/editor/film/insert-asset"], new_writes
        payload = new_writes[0]["payload"]
        assert payload["base"] == preview_base
        assert payload["placement_mode"] == "replace-unmatched"
        assert payload["clip_id"] == SLOT_ID
        assert payload["asset_id"] == VIDEO_ASSET

        replaced = fd.read_project_film(PROJECT_ID)
        clip = _clips(replaced["doc"])[SLOT_ID]
        assert clip["tag"] == "video"
        assert clip["attrs"]["id"] == SLOT_ID
        assert clip["attrs"]["at"] == "2.5"
        assert fd.clip_duration(clip) == 3.5
        assert clip["attrs"]["src"].endswith("#t=0,3.5")
        assert clip["attrs"]["data-asset-id"] == VIDEO_ASSET

        async with page.expect_response(
            lambda response: response.request.method == "POST"
            and urlsplit(response.url).path == "/api/editor/film/undo",
            timeout=15000,
        ) as undo_response:
            await page.evaluate("() => window.filmStudioUndo()")
        assert (await undo_response.value).status == 200

        restored = fd.read_project_film(PROJECT_ID)
        restored_slot = _clips(restored["doc"])[SLOT_ID]
        assert restored_slot["tag"] == "unmatched"
        assert restored_slot["attrs"]["data-unmatched-requirement"] == "Close-up of the brass key"
        assert film_path.read_text(encoding="utf-8") == SAMPLE
        assert [item["path"] for item in writes[writes_before:]] == [
            "/api/editor/film/insert-asset"
        ]
        assert not errors, f"browser JavaScript errors: {errors}"

    _run_studio_browser(
        tmp_path,
        monkeypatch,
        scenario,
        films={PROJECT_ID: SAMPLE},
        manifest=PREVIEW_MANIFEST,
    )


def test_D_preview_invalidates_without_writes_on_selection_revision_and_project(tmp_path, monkeypatch):
    async def scenario(page, errors, writes, film_paths):
        film_path = film_paths[PROJECT_ID]
        other_film_path = film_paths[OTHER_PROJECT_ID]
        await _route_library(page)
        await _route_thumbnails(page)
        await _open_studio(page, PROJECT_ID)
        revision_before = await _store_revision(page)

        # D1: selection moves away from the preview target.
        await _select_clip(page, SLOT_ID)
        await _load_library(page, VIDEO_ASSET)
        base1 = await _open_preview(page, VIDEO_ASSET)
        await _select_clip(page, "slot-other")
        await _wait_preview_invalidated(page, base1)
        writes_before = len(writes)
        await _try_confirm(page)
        assert len(writes) == writes_before, writes
        assert film_path.read_text(encoding="utf-8") == MULTI_SAMPLE
        assert await _store_revision(page) == revision_before
        assert await page.locator(f'[data-preview-asset="{VIDEO_ASSET}"]').count() == 0

        # D2: an external file write advances the revision while the preview is open.
        # Mechanism: write film.html, then wait for the Studio's own revision poll
        # (GET /api/editor/film, every 1.6s) to reload the newer authoritative text.
        # This is the same app path the debounced file watcher feeds; waiting on the
        # store revision keeps the test independent of watcher debounce timing.
        await _select_clip(page, SLOT_ID)
        await _load_library(page, IMAGE_ASSET)
        base2 = await _open_preview(page, IMAGE_ASSET)
        external_text = MULTI_SAMPLE.replace(
            "Close-up of the brass key",
            "Close-up of the brass key (external)",
        )
        assert external_text != MULTI_SAMPLE
        film_path.write_bytes(external_text.encode("utf-8"))
        expected_revision = fd.revision_of(external_text)
        assert expected_revision != base2
        await page.wait_for_function(
            "expected => window.filmStudioStore?.getSnapshot()?.revision===expected",
            arg=expected_revision,
            timeout=20000,
        )
        await _wait_preview_invalidated(page, base2)
        writes_before = len(writes)
        await _try_confirm(page)
        assert len(writes) == writes_before, writes
        assert film_path.read_bytes() == external_text.encode("utf-8")
        assert fd.read_project_film(PROJECT_ID)["rev"] == expected_revision

        # D3: project switch invalidates the preview snapshot.
        await _select_clip(page, SLOT_ID)
        await _load_library(page, VIDEO_ASSET)
        base3 = await _open_preview(page, VIDEO_ASSET)
        before_switch_bytes = film_path.read_bytes()
        other_bytes = other_film_path.read_bytes()
        await page.evaluate(
            """pid => {
                const select=document.querySelector('#editor-project');
                let option=[...select.options].find(item=>item.value===pid);
                if(!option){option=new Option(pid,pid);select.add(option);}
                select.value=pid;
            }""",
            OTHER_PROJECT_ID,
        )
        await page.evaluate("() => window.editorLoad()")
        await page.wait_for_function(
            "pid => window.filmStudioStore?.getSnapshot()?.projectId===pid",
            arg=OTHER_PROJECT_ID,
            timeout=20000,
        )
        await _wait_store_idle(page)
        await _wait_preview_invalidated(page, base3)
        writes_before = len(writes)
        await _try_confirm(page)
        assert len(writes) == writes_before, writes
        assert film_path.read_bytes() == before_switch_bytes
        assert other_film_path.read_bytes() == other_bytes
        assert not errors, f"browser JavaScript errors: {errors}"

    _run_studio_browser(
        tmp_path,
        monkeypatch,
        scenario,
        films={PROJECT_ID: MULTI_SAMPLE, OTHER_PROJECT_ID: SECOND_SAMPLE},
        manifest=PREVIEW_MANIFEST,
    )


def test_E1_thumbnail_failure_disables_confirm_without_writes(tmp_path, monkeypatch):
    async def scenario(page, errors, writes, film_paths):
        film_path = film_paths[PROJECT_ID]
        await _route_library(page)
        await _route_thumbnails(page, status=404)
        await _open_studio(page, PROJECT_ID)
        revision_before = await _store_revision(page)
        bytes_before = film_path.read_bytes()
        await _select_clip(page, SLOT_ID)
        await _load_library(page, VIDEO_ASSET)

        await _open_preview(page, VIDEO_ASSET, expected_state="error")
        confirm = page.locator("#fs-unmatched-replace-preview [data-preview-confirm]")
        assert await confirm.count() == 1
        assert await confirm.is_disabled(), "confirm must be unavailable after thumbnail failure"
        writes_before = len(writes)
        assert await _try_confirm(page) is False
        assert len(writes) == writes_before
        assert film_path.read_bytes() == bytes_before
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision_before
        assert not errors, f"browser JavaScript errors: {errors}"

    _run_studio_browser(
        tmp_path,
        monkeypatch,
        scenario,
        films={PROJECT_ID: SAMPLE},
        manifest=PREVIEW_MANIFEST,
    )


def test_E2_missing_manifest_asset_confirm_has_no_partial_write(tmp_path, monkeypatch):
    async def scenario(page, errors, writes, film_paths):
        film_path = film_paths[PROJECT_ID]
        await _route_library(page)
        await _route_thumbnails(page)
        await _open_studio(page, PROJECT_ID)
        revision_before = await _store_revision(page)
        bytes_before = film_path.read_bytes()
        await _select_clip(page, SLOT_ID)
        await _load_library(page, GHOST_ASSET)

        preview_base = await _open_preview(page, GHOST_ASSET)
        assert preview_base == revision_before
        writes_before = len(writes)
        async with page.expect_response(
            lambda response: response.request.method == "POST"
            and urlsplit(response.url).path == "/api/editor/film/insert-asset",
            timeout=15000,
        ) as failed_response:
            await page.locator(
                "#fs-unmatched-replace-preview [data-preview-confirm]"
            ).click()
        response = await failed_response.value
        assert response.status >= 400, await response.text()
        await _wait_store_idle(page)

        assert [item["path"] for item in writes[writes_before:]] == [
            "/api/editor/film/insert-asset"
        ]
        assert film_path.read_bytes() == bytes_before
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision_before
        assert _clips(fd.read_project_film(PROJECT_ID)["doc"])[SLOT_ID]["tag"] == "unmatched"
        assert not errors, f"browser JavaScript errors: {errors}"

    _run_studio_browser(
        tmp_path,
        monkeypatch,
        scenario,
        films={PROJECT_ID: SAMPLE},
        manifest=PREVIEW_MANIFEST,
    )


def test_E3_audio_candidate_never_offers_preview(tmp_path, monkeypatch):
    async def scenario(page, errors, writes, film_paths):
        await _route_library(page)
        await _route_thumbnails(page)
        await _open_studio(page, PROJECT_ID)
        await _select_clip(page, SLOT_ID)
        await _load_library(page, VIDEO_ASSET)

        assert await page.locator(f'[data-preview-asset="{VIDEO_ASSET}"]').count() == 1
        assert await page.locator(f'[data-preview-asset="{IMAGE_ASSET}"]').count() == 1
        assert await page.locator(f'[data-preview-asset="{AUDIO_ASSET}"]').count() == 0
        # The audio candidate is still listed, it just cannot replace a shot.
        assert await page.locator(f'[data-add-asset="{AUDIO_ASSET}"]').count() == 1
        assert writes == []
        assert not errors, f"browser JavaScript errors: {errors}"

    _run_studio_browser(
        tmp_path,
        monkeypatch,
        scenario,
        films={PROJECT_ID: SAMPLE},
        manifest=PREVIEW_MANIFEST,
    )


def test_E4_short_probe_rejects_replacement_despite_catalog_duration(tmp_path, monkeypatch):
    async def scenario(page, errors, writes, film_paths):
        film_path = film_paths[PROJECT_ID]
        await _route_library(page)
        await _route_thumbnails(page)
        await _open_studio(page, PROJECT_ID)
        revision_before = await _store_revision(page)
        bytes_before = film_path.read_bytes()
        await _select_clip(page, SLOT_ID)
        await _load_library(page, VIDEO_ASSET)

        # The library displays the catalog duration (12.00s), which is NOT the
        # replacement authority; the server-side probe below says 1.0s.
        catalog_text = await page.locator(
            f'[data-react-library-asset="{VIDEO_ASSET}"]'
        ).inner_text()
        assert "12.00s" in catalog_text
        monkeypatch.setattr(prober, "probe_media", _short_probe)

        await _open_preview(page, VIDEO_ASSET)
        writes_before = len(writes)
        async with page.expect_response(
            lambda response: response.request.method == "POST"
            and urlsplit(response.url).path == "/api/editor/film/insert-asset",
            timeout=15000,
        ) as failed_response:
            await page.locator(
                "#fs-unmatched-replace-preview [data-preview-confirm]"
            ).click()
        response = await failed_response.value
        assert response.status == 422, await response.text()
        body = await response.json()
        assert body.get("code") in {
            "SOURCE_RANGE_OUT_OF_BOUNDS", "SOURCE_PROBE_FAILED", "SOURCE_DURATION_UNKNOWN",
        }, body
        await _wait_store_idle(page)

        assert [item["path"] for item in writes[writes_before:]] == [
            "/api/editor/film/insert-asset"
        ]
        assert film_path.read_bytes() == bytes_before
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision_before
        assert _clips(fd.read_project_film(PROJECT_ID)["doc"])[SLOT_ID]["tag"] == "unmatched"
        assert not errors, f"browser JavaScript errors: {errors}"

    _run_studio_browser(
        tmp_path,
        monkeypatch,
        scenario,
        films={PROJECT_ID: SAMPLE},
        manifest=PREVIEW_MANIFEST,
    )


def test_F1_studio_close_reopen_leaves_no_preview_container(tmp_path, monkeypatch):
    async def scenario(page, errors, writes, film_paths):
        await _route_library(page)
        await _route_thumbnails(page)
        await _open_studio(page, PROJECT_ID)
        await _select_clip(page, SLOT_ID)
        await _load_library(page, VIDEO_ASSET)
        await _open_preview(page, VIDEO_ASSET)

        await page.evaluate("() => window.filmStudioToggle()")
        await page.locator("#film-studio-panel.fs-studio-expanded").wait_for(
            state="detached", timeout=10000
        )
        await page.evaluate("() => window.filmStudioToggle()")
        await page.locator("#film-studio-panel.fs-studio-expanded").wait_for(
            state="visible", timeout=15000
        )
        await page.wait_for_function(
            "() => !!window.filmStudioStore?.getSnapshot()?.revision",
            timeout=15000,
        )

        # F. Closing/reopening Studio must not resurrect the preview container.
        await page.wait_for_function(
            """() => {
                const el=document.querySelector('#fs-unmatched-replace-preview');
                return !el || el.getClientRects().length===0 ||
                    getComputedStyle(el).display==='none';
            }""",
            timeout=10000,
        )
        assert writes == []
        assert not errors, f"browser JavaScript errors: {errors}"

    _run_studio_browser(
        tmp_path,
        monkeypatch,
        scenario,
        films={PROJECT_ID: SAMPLE},
        manifest=PREVIEW_MANIFEST,
    )


def test_F2_immediate_add_asset_path_is_unchanged(tmp_path, monkeypatch):
    async def scenario(page, errors, writes, film_paths):
        film_path = film_paths[PROJECT_ID]
        await _route_library(page)
        await _route_thumbnails(page)
        await _open_studio(page, PROJECT_ID)
        revision_before = await _store_revision(page)
        await _select_clip(page, SLOT_ID)
        await _load_library(page, VIDEO_ASSET)

        # No preview was opened: the ordinary add path must post immediately.
        assert await page.locator("#fs-unmatched-replace-preview").count() == 0
        catalog_text = await page.locator(
            f'[data-react-library-asset="{VIDEO_ASSET}"]'
        ).inner_text()
        assert "12.00s" in catalog_text

        writes_before = len(writes)
        async with page.expect_response(
            lambda response: response.request.method == "POST"
            and urlsplit(response.url).path == "/api/editor/film/insert-asset",
            timeout=15000,
        ) as replace_response:
            await page.locator(f'[data-add-asset="{VIDEO_ASSET}"]').click()
        response = await replace_response.value
        assert response.status == 200, await response.text()
        await _wait_store_idle(page)

        new_writes = writes[writes_before:]
        assert [item["path"] for item in new_writes] == ["/api/editor/film/insert-asset"]
        payload = new_writes[0]["payload"]
        assert payload["base"] == revision_before
        assert payload["placement_mode"] == "replace-unmatched"
        assert payload["clip_id"] == SLOT_ID
        assert not any("preview" in str(key).lower() for key in payload), payload
        assert _clips(fd.read_project_film(PROJECT_ID)["doc"])[SLOT_ID]["tag"] == "video"
        assert film_path.read_text(encoding="utf-8") != SAMPLE
        assert not errors, f"browser JavaScript errors: {errors}"

    _run_studio_browser(
        tmp_path,
        monkeypatch,
        scenario,
        films={PROJECT_ID: SAMPLE},
        manifest=PREVIEW_MANIFEST,
    )
