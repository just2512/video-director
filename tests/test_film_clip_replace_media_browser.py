"""Real Chromium coverage for in-place media replacement in the React Studio."""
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

PROJECT_ID = "film-replace-media-browser"

VIDEO_ASSET = "fixture-replace-video"
IMAGE_ASSET = "fixture-replace-image"
AUDIO_ASSET = "fixture-replace-audio"

VIDEO_SRC = "../assets/old.mp4#t=0,4"

SAMPLE = f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=1920,height=1080"></head><body>
<section id="video-main" data-label="Main">
<video id="clip-v" src="{VIDEO_SRC}" at="1" speed="2" volume="0.8" title="Original title" data-asset-id="old-asset" data-link="g1" data-film-grade='{{"version":1,"basic":{{"exposure_ev":0.25}}}}'></video>
<video id="clip-v2" src="../assets/other.mp4#t=0,4" at="4" data-link="g1"></video>
<video id="clip-locked" src="../assets/other.mp4#t=0,2" at="9" data-clip-locked></video>
<img id="clip-i" src="../assets/old.jpg#t=0,3" at="13" title="Old still" data-asset-id="old-image">
</section>
<section id="audio-bed" data-label="Audio">
<audio id="clip-a" src="../assets/old.wav#t=0,4" at="0" speed="0.5" title="Old audio" data-asset-id="old-audio"></audio>
</section>
</body></html>"""

MANIFEST = [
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
        "description": "Verified audio replacement",
    },
]

LIBRARY_RESPONSE = [
    {"asset_id": VIDEO_ASSET, "type": "video", "duration": 12, "description": "Verified video replacement"},
    {"asset_id": IMAGE_ASSET, "type": "image", "duration": 5, "description": "Verified still replacement"},
    {"asset_id": AUDIO_ASSET, "type": "audio", "duration": 12, "description": "Verified audio replacement"},
]

MEDIA_FILES = (
    "old.mp4", "other.mp4", "old.jpg", "old.wav",
    "replacement.mp4", "still.jpg", "score.wav",
)

FILM_WRITE_PATHS = {
    "/api/editor/film/edit",
    "/api/editor/film/insert-asset",
    "/api/editor/film/undo",
    "/api/editor/film/redo",
}

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)


class _DrainingThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = False
    block_on_close = True


def _probe(path):
    name = str(path).replace("\\", "/").rsplit("/", 1)[-1]
    if name.endswith(".wav"):
        return SimpleNamespace(has_video_stream=False, has_audio_stream=True, duration=12.0)
    return SimpleNamespace(has_video_stream=True, has_audio_stream=False, duration=12.0)


def _clips(document):
    return {clip["id"]: clip for track in document["tracks"] for clip in track["clips"]}


def _prepare_storage(tmp_path, monkeypatch, probe=None):
    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True)
    monkeypatch.setattr(fd.config, "composer_storage_root", lambda: storage_root)
    monkeypatch.setattr(prober, "probe_media", probe or _probe)
    project_root = storage_root / PROJECT_ID
    assets = project_root / "assets"
    assets.mkdir(parents=True)
    for name in MEDIA_FILES:
        (assets / name).write_bytes(b"test-media-bytes")
    (assets / "manifest.json").write_text(json.dumps(MANIFEST), encoding="utf-8")
    film_path = project_root / fd.FILM_NAME
    film_path.write_text(SAMPLE, encoding="utf-8")
    state = fd.read_project_film(PROJECT_ID)
    assert state["exists"]
    return storage_root, film_path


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
    if path not in FILM_WRITE_PATHS:
        return
    try:
        payload = request.post_data_json
    except (TypeError, ValueError, PlaywrightError):
        payload = None
    writes.append({"path": path, "payload": payload, "url": request.url})


def _run_studio_browser(tmp_path, monkeypatch, scenario, probe=None):
    storage_root, film_path = _prepare_storage(tmp_path, monkeypatch, probe)
    server, thread, baseline_threads = _start_server(storage_root)
    try:
        async def main():
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(headless=True)
                page = await browser.new_page(viewport={"width": 1440, "height": 1100})
                errors: list[str] = []
                writes: list[dict] = []
                requests: list[str] = []

                async def accept_dialog(dialog):
                    await dialog.accept()

                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on("dialog", accept_dialog)
                page.on("request", lambda request: requests.append(request.url))
                page.on("request", lambda request: _record_film_write(request, writes))
                try:
                    response = await page.goto(
                        f"http://127.0.0.1:{server.server_port}/",
                        wait_until="domcontentloaded",
                    )
                    assert response and response.status == 200
                    await page.wait_for_function("typeof window.filmStudioToggle === 'function'")
                    await scenario(page, errors, writes, requests, film_path)
                finally:
                    await page.close()
                    await browser.close()

        asyncio.run(main())
    finally:
        _stop_server(server, thread, baseline_threads)


async def _route_library(page):
    body = json.dumps(LIBRARY_RESPONSE)

    async def fulfill(route):
        await route.fulfill(status=200, content_type="application/json", body=body)

    await page.route("**/api/assets_library*", fulfill)


async def _route_thumbnails(page):
    async def fulfill(route):
        await route.fulfill(
            status=200,
            content_type="image/png",
            body=PNG_1X1,
            headers={"Cache-Control": "no-store"},
        )

    await page.route("**/api/asset_thumbnail*", fulfill)


async def _open_studio(page):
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
        PROJECT_ID,
    )
    await page.evaluate("window.filmStudioToggle()")
    await page.locator("#film-studio-panel.fs-studio-expanded").wait_for(state="visible")
    await page.wait_for_function(
        """pid => {
            const state=window.filmStudioStore?.getSnapshot();
            return !!state && state.projectId===pid && !!state.revision && state.busy===false;
        }""",
        arg=PROJECT_ID,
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


async def _load_library(page):
    await page.evaluate("() => window.filmStudioLoadLibrary()")
    await page.wait_for_function(
        "() => !!document.querySelector('[data-react-asset-list=\"true\"]')",
        timeout=15000,
    )
    await page.locator(f'[data-react-library-asset="{VIDEO_ASSET}"]').wait_for(
        state="visible", timeout=15000
    )


async def _store_revision(page):
    return await page.evaluate("() => window.filmStudioStore.getSnapshot().revision")


async def _wait_store_idle(page):
    await page.wait_for_function(
        """() => {
            const state=window.filmStudioStore?.getSnapshot();
            return !!state && state.busy===false && state.pendingTransaction===null;
        }""",
        timeout=15000,
    )


async def _wait_inspector_src(page, clip_id, expected_src):
    await page.wait_for_function(
        """([clipId, src]) => {
            const inspector=document.querySelector('[data-react-clip-inspector="true"]');
            return !!inspector &&
                inspector.getAttribute('data-clip-form-id')===clipId &&
                inspector.textContent.includes(src);
        }""",
        arg=[clip_id, expected_src],
        timeout=15000,
    )


async def _open_replace_preview(page, asset_id, expected_state="ready"):
    button = page.locator(f'[data-replace-asset="{asset_id}"]')
    await button.wait_for(state="visible", timeout=15000)
    await button.click()
    container = page.locator("#fs-clip-replace-preview")
    await container.wait_for(state="visible", timeout=15000)
    await page.wait_for_function(
        """state => {
            const el=document.querySelector('#fs-clip-replace-preview');
            return !!el && el.getAttribute('data-replace-state')===state;
        }""",
        arg=expected_state,
        timeout=20000,
    )
    return await container.get_attribute("data-replace-base-revision")


async def _wait_replace_preview_invalidated(page, base_revision):
    await page.wait_for_function(
        """base => {
            const el=document.querySelector('#fs-clip-replace-preview');
            if(!el) return true;
            const visible=el.getClientRects().length>0 && getComputedStyle(el).display!=='none';
            if(!visible) return true;
            const state=el.getAttribute('data-replace-state');
            return state==='stale' || state==='error' ||
                el.getAttribute('data-replace-base-revision')!==base;
        }""",
        arg=base_revision,
        timeout=15000,
    )


def test_studio_replace_media_video_confirm_undo_redo_refresh_and_stale(tmp_path, monkeypatch):
    async def scenario(page, errors, writes, requests, film_path):
        await _route_library(page)
        await _route_thumbnails(page)
        await _open_studio(page)
        revision_before = await _store_revision(page)
        original_bytes = film_path.read_bytes()
        await _load_library(page)

        # The ordinary add path remains available in library mode.
        assert await page.locator(f'[data-add-asset="{VIDEO_ASSET}"]').count() == 1

        # Locked matched clips advertise the action as disabled.
        await _select_clip(page, "clip-locked")
        locked_button = page.locator(f'[data-replace-asset="{VIDEO_ASSET}"]')
        await locked_button.wait_for(state="visible", timeout=15000)
        assert await locked_button.is_disabled()
        assert "锁定" in (await locked_button.get_attribute("title") or "")
        assert await page.locator(f'[data-add-asset="{VIDEO_ASSET}"]').count() == 1

        await _select_clip(page, "clip-v")
        await page.locator(f'[data-replace-asset="{VIDEO_ASSET}"]').wait_for(
            state="visible", timeout=15000
        )
        # Category compatibility: only video assets offer replacement for a video clip.
        assert await page.locator(f'[data-replace-asset="{VIDEO_ASSET}"]').count() == 1
        assert await page.locator(f'[data-replace-asset="{IMAGE_ASSET}"]').count() == 0
        assert await page.locator(f'[data-replace-asset="{AUDIO_ASSET}"]').count() == 0
        assert await page.locator("[data-preview-asset]").count() == 0

        preview_base = await _open_replace_preview(page, VIDEO_ASSET)
        assert preview_base == revision_before
        await page.wait_for_function(
            """() => {
                const img=document.querySelector(
                    '#fs-clip-replace-preview [data-replace-thumbnail]');
                return !!img && img.complete && img.naturalWidth>0;
            }""",
            timeout=15000,
        )
        src = await page.locator(
            "#fs-clip-replace-preview [data-replace-thumbnail]"
        ).get_attribute("src")
        assert f"asset_id={VIDEO_ASSET}" in src
        assert f"project_id={PROJECT_ID}" in src

        # Opening the preview is a pure read; no film write happened yet.
        assert writes == []
        assert film_path.read_bytes() == original_bytes
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision_before
        assert await _store_revision(page) == revision_before

        writes_before = len(writes)
        async with page.expect_response(
            lambda response: response.request.method == "POST"
            and urlsplit(response.url).path == "/api/editor/film/edit",
            timeout=15000,
        ) as replace_response:
            await page.locator("#fs-clip-replace-preview [data-replace-confirm]").click()
        response = await replace_response.value
        assert response.status == 200, await response.text()
        payload = await response.json()
        assert payload["ok"] is True
        assert payload["unchanged"] is False
        assert payload["base"] == revision_before
        assert payload["ops"] == [{
            "op": "replace_media", "clip": "clip-v", "asset_id": VIDEO_ASSET,
            "tag": "video", "at": "1", "duration": "2", "source_in": "0",
        }]
        await _wait_store_idle(page)
        assert await page.locator("#fs-clip-replace-preview").count() == 0

        new_writes = writes[writes_before:]
        assert [item["path"] for item in new_writes] == ["/api/editor/film/edit"], new_writes
        assert new_writes[0]["payload"] == {
            "project_id": PROJECT_ID,
            "base": revision_before,
            "require_base": True,
            "ops": [{
                "op": "replace_media", "clip": "clip-v",
                "asset_id": VIDEO_ASSET, "source_in": 0,
            }],
        }

        after_bytes = film_path.read_bytes()
        assert after_bytes != original_bytes
        persisted = fd.read_project_film(PROJECT_ID)
        assert persisted["rev"] == payload["rev"] != revision_before
        clip = _clips(persisted["doc"])["clip-v"]
        assert clip["tag"] == "video"
        assert clip["attrs"]["src"] == "assets/replacement.mp4#t=0,4"
        assert clip["attrs"]["data-asset-id"] == VIDEO_ASSET
        assert clip["attrs"]["speed"] == "2"
        assert clip["attrs"]["volume"] == "0.8"
        assert clip["attrs"]["title"] == "Original title"
        assert clip["attrs"]["data-link"] == "g1"
        assert clip["attrs"]["data-film-grade"] == '{"version":1,"basic":{"exposure_ev":0.25}}'
        assert fd.clip_duration(clip) == 2.0

        # React Studio state, timeline data and Inspector all refresh from the new revision.
        await page.wait_for_function(
            """rev => {
                const state=window.filmStudioStore?.getSnapshot();
                return !!state && state.revision===rev && state.busy===false;
            }""",
            arg=payload["rev"],
            timeout=15000,
        )
        await _wait_inspector_src(page, "clip-v", "assets/replacement.mp4#t=0,4")
        snapshot = await page.evaluate(
            "() => window.filmStudioStore.getSnapshot().film.tracks"
        )
        snapshot_clip = next(
            c for t in snapshot for c in t["clips"] if c["id"] == "clip-v"
        )
        assert snapshot_clip["attrs"]["src"] == "assets/replacement.mp4#t=0,4"
        assert snapshot_clip["attrs"]["data-asset-id"] == VIDEO_ASSET
        assert await page.locator('#fs-timeline .fs-clip[data-clip="clip-v"]').is_visible()
        # The selected clip identity and duration remain unchanged in the timeline geometry.
        geometry = await page.evaluate(
            """() => {
                const el=document.querySelector('#fs-timeline .fs-clip[data-clip="clip-v"]');
                return el ? {left:el.style.left,width:el.style.width} : null;
            }"""
        )
        assert geometry and geometry["width"]

        async with page.expect_response(
            lambda response: response.request.method == "POST"
            and urlsplit(response.url).path == "/api/editor/film/undo",
            timeout=15000,
        ) as undo_response:
            await page.evaluate("() => window.filmStudioUndo()")
        assert (await undo_response.value).status == 200
        await _wait_store_idle(page)
        assert film_path.read_bytes() == original_bytes
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision_before
        await _wait_inspector_src(page, "clip-v", VIDEO_SRC)

        async with page.expect_response(
            lambda response: response.request.method == "POST"
            and urlsplit(response.url).path == "/api/editor/film/redo",
            timeout=15000,
        ) as redo_response:
            await page.evaluate("() => window.filmStudioRedo()")
        assert (await redo_response.value).status == 200
        await _wait_store_idle(page)
        assert film_path.read_bytes() == after_bytes
        assert fd.read_project_film(PROJECT_ID)["rev"] == payload["rev"]
        await _wait_inspector_src(page, "clip-v", "assets/replacement.mp4#t=0,4")
        assert [item["path"] for item in writes] == [
            "/api/editor/film/edit",
            "/api/editor/film/undo",
            "/api/editor/film/redo",
        ], writes

        # Stale revision: an external film.html write advances the revision while a
        # replacement preview is open. The preview must invalidate and confirm must
        # stay disabled and produce no write.
        await _select_clip(page, "clip-v2")
        await page.locator(f'[data-replace-asset="{VIDEO_ASSET}"]').wait_for(
            state="visible", timeout=15000
        )
        base_stale = await _open_replace_preview(page, VIDEO_ASSET)
        external_text = SAMPLE.replace(
            '<video id="clip-v2" ', '<video id="clip-v2" title="External edit" '
        )
        assert external_text != SAMPLE
        film_path.write_bytes(external_text.encode("utf-8"))
        expected_revision = fd.revision_of(external_text)
        assert expected_revision != base_stale
        await page.wait_for_function(
            "expected => window.filmStudioStore?.getSnapshot()?.revision===expected",
            arg=expected_revision,
            timeout=20000,
        )
        await _wait_replace_preview_invalidated(page, base_stale)
        await page.wait_for_function(
            """() => {
                const el=document.querySelector('#fs-clip-replace-preview');
                return !!el && el.getAttribute('data-replace-state')==='stale';
            }""",
            timeout=15000,
        )
        confirm = page.locator("#fs-clip-replace-preview [data-replace-confirm]")
        assert await confirm.count() == 1
        assert await confirm.is_disabled()
        writes_before_stale = len(writes)
        try:
            if await confirm.is_visible() and not await confirm.is_disabled():
                await confirm.click(timeout=3000)
            await page.wait_for_timeout(400)
        except PlaywrightError:
            pass
        assert len(writes) == writes_before_stale, writes
        assert film_path.read_bytes() == external_text.encode("utf-8")
        assert fd.read_project_film(PROJECT_ID)["rev"] == expected_revision
        assert not errors, f"browser JavaScript errors: {errors}"

    _run_studio_browser(tmp_path, monkeypatch, scenario)


def test_studio_replace_media_audio_and_image_targets_stay_in_category(tmp_path, monkeypatch):
    async def scenario(page, errors, writes, requests, film_path):
        await _route_library(page)
        await _route_thumbnails(page)
        await _open_studio(page)
        original_bytes = film_path.read_bytes()
        await _load_library(page)

        # Audio target: only the audio asset offers replacement and no thumbnail is needed.
        await _select_clip(page, "clip-a")
        await page.locator(f'[data-replace-asset="{AUDIO_ASSET}"]').wait_for(
            state="visible", timeout=15000
        )
        assert await page.locator(f'[data-replace-asset="{AUDIO_ASSET}"]').count() == 1
        assert await page.locator(f'[data-replace-asset="{VIDEO_ASSET}"]').count() == 0
        assert await page.locator(f'[data-replace-asset="{IMAGE_ASSET}"]').count() == 0

        audio_preview_base = await _open_replace_preview(page, AUDIO_ASSET)
        assert audio_preview_base == await _store_revision(page)
        container = page.locator("#fs-clip-replace-preview")
        assert await container.locator("[data-replace-thumbnail]").count() == 0
        assert not any(
            "/api/asset_thumbnail" in url and AUDIO_ASSET in url for url in requests
        ), requests
        assert writes == []
        assert film_path.read_bytes() == original_bytes

        async with page.expect_response(
            lambda response: response.request.method == "POST"
            and urlsplit(response.url).path == "/api/editor/film/edit",
            timeout=15000,
        ) as audio_response:
            await page.locator("#fs-clip-replace-preview [data-replace-confirm]").click()
        assert (await audio_response.value).status == 200
        await _wait_store_idle(page)
        await page.wait_for_function(
            """() => {
                const state=window.filmStudioStore?.getSnapshot();
                return !!state && state.busy===false &&
                    state.selectedId==='clip-a' &&
                    !!state.film.tracks
                        .flatMap(t=>t.clips||[])
                        .find(c=>c.id==='clip-a' && c.attrs.src==='assets/score.wav#t=0,4');
            }""",
            timeout=15000,
        )
        await _wait_inspector_src(page, "clip-a", "assets/score.wav#t=0,4")
        persisted = fd.read_project_film(PROJECT_ID)
        audio_clip = _clips(persisted["doc"])["clip-a"]
        assert audio_clip["tag"] == "audio"
        assert audio_clip["attrs"]["src"] == "assets/score.wav#t=0,4"
        assert audio_clip["attrs"]["data-asset-id"] == AUDIO_ASSET
        assert audio_clip["attrs"]["speed"] == "0.5"
        assert audio_clip["attrs"]["title"] == "Old audio"
        assert fd.clip_duration(audio_clip) == 8.0
        assert [item["path"] for item in writes] == ["/api/editor/film/edit"]

        # Image target: only the image asset offers replacement; the image duration is kept.
        await _select_clip(page, "clip-i")
        await page.locator(f'[data-replace-asset="{IMAGE_ASSET}"]').wait_for(
            state="visible", timeout=15000
        )
        assert await page.locator(f'[data-replace-asset="{IMAGE_ASSET}"]').count() == 1
        assert await page.locator(f'[data-replace-asset="{VIDEO_ASSET}"]').count() == 0
        assert await page.locator(f'[data-replace-asset="{AUDIO_ASSET}"]').count() == 0

        await _open_replace_preview(page, IMAGE_ASSET)
        await page.wait_for_function(
            """() => {
                const img=document.querySelector(
                    '#fs-clip-replace-preview [data-replace-thumbnail]');
                return !!img && img.complete && img.naturalWidth>0;
            }""",
            timeout=15000,
        )
        async with page.expect_response(
            lambda response: response.request.method == "POST"
            and urlsplit(response.url).path == "/api/editor/film/edit",
            timeout=15000,
        ) as image_response:
            await page.locator("#fs-clip-replace-preview [data-replace-confirm]").click()
        assert (await image_response.value).status == 200
        await _wait_store_idle(page)
        await _wait_inspector_src(page, "clip-i", "assets/still.jpg#t=0,3")
        persisted = fd.read_project_film(PROJECT_ID)
        img_clip = _clips(persisted["doc"])["clip-i"]
        assert img_clip["tag"] == "img"
        assert img_clip["attrs"]["src"] == "assets/still.jpg#t=0,3"
        assert img_clip["attrs"]["data-asset-id"] == IMAGE_ASSET
        assert img_clip["attrs"]["title"] == "Old still"
        assert fd.clip_duration(img_clip) == 3.0
        assert [item["path"] for item in writes] == [
            "/api/editor/film/edit",
            "/api/editor/film/edit",
        ], writes

        async with page.expect_response(
            lambda response: response.request.method == "POST"
            and urlsplit(response.url).path == "/api/editor/film/undo",
            timeout=15000,
        ) as undo_response:
            await page.evaluate("() => window.filmStudioUndo()")
        assert (await undo_response.value).status == 200
        await _wait_store_idle(page)
        persisted = fd.read_project_film(PROJECT_ID)
        reverted = _clips(persisted["doc"])["clip-i"]
        assert reverted["attrs"]["src"] == "../assets/old.jpg#t=0,3"
        assert reverted["attrs"]["data-asset-id"] == "old-image"
        assert not errors, f"browser JavaScript errors: {errors}"

    _run_studio_browser(tmp_path, monkeypatch, scenario)


def test_studio_replace_media_short_probe_error_disables_confirm_without_partial_write(
    tmp_path, monkeypatch,
):
    def short_probe(path):
        return SimpleNamespace(has_video_stream=True, has_audio_stream=False, duration=1.0)

    async def scenario(page, errors, writes, requests, film_path):
        await _route_library(page)
        await _route_thumbnails(page)
        await _open_studio(page)
        revision_before = await _store_revision(page)
        original_bytes = film_path.read_bytes()
        await _load_library(page)
        await _select_clip(page, "clip-v")

        # The catalog says 12s, which is not authoritative; the real probe says 1s.
        preview_base = await _open_replace_preview(page, VIDEO_ASSET)
        assert preview_base == revision_before
        writes_before = len(writes)
        async with page.expect_response(
            lambda response: response.request.method == "POST"
            and urlsplit(response.url).path == "/api/editor/film/edit",
            timeout=15000,
        ) as failed_response:
            await page.locator("#fs-clip-replace-preview [data-replace-confirm]").click()
        response = await failed_response.value
        assert response.status == 422, await response.text()
        body = await response.json()
        assert body.get("code") == "REPLACE_MEDIA_SOURCE_RANGE_UNAVAILABLE", body
        await _wait_store_idle(page)

        await page.wait_for_function(
            """() => {
                const el=document.querySelector('#fs-clip-replace-preview');
                return !!el && el.getAttribute('data-replace-state')==='error';
            }""",
            timeout=15000,
        )
        confirm = page.locator("#fs-clip-replace-preview [data-replace-confirm]")
        assert await confirm.count() == 1
        assert await confirm.is_disabled()
        assert [item["path"] for item in writes[writes_before:]] == [
            "/api/editor/film/edit"
        ]
        assert film_path.read_bytes() == original_bytes
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision_before
        assert _clips(fd.read_project_film(PROJECT_ID)["doc"])["clip-v"]["attrs"]["src"] == VIDEO_SRC
        assert not errors, f"browser JavaScript errors: {errors}"

    _run_studio_browser(tmp_path, monkeypatch, scenario, probe=short_probe)
