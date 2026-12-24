"""Real Chromium contract for the Program Monitor FilmStrip and view controls."""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import math
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from http.server import ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

import pytest
from PIL import Image, ImageDraw
from playwright.async_api import async_playwright

from video_director import film_document as fd
from video_director.project_lock import project_lock

FILM_TWO = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#111}</style></head>
<body>
<section id="video-track" data-label="video">
<video id="v1" src="media/a.mp4#t=0,4" at="0"
 style="left:0px;top:0px;width:160px;height:90px"></video>
</section>
<section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,4" at="4"
 style="left:0px;top:0px;width:160px;height:90px">
</section>
</body></html>'''

FILM_OVERLAP = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#111}</style></head>
<body>
<section id="video-track" data-label="video">
<video id="v1" src="media/a.mp4#t=0,4" at="0"
 style="left:0px;top:0px;width:160px;height:90px"></video>
</section>
<section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,4" at="0"
 style="left:0px;top:0px;width:160px;height:90px">
</section>
</body></html>'''

FILM_IMAGE = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#111}</style></head>
<body>
<section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,4" at="0"
 style="left:0px;top:0px;width:160px;height:90px">
</section>
</body></html>'''

FILM_IMAGE_TWO = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#111}</style></head>
<body>
<section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,4" at="0"
 style="left:0px;top:0px;width:160px;height:90px">
<img id="i2" src="img/p.png#t=0,4" at="4"
 style="left:0px;top:0px;width:160px;height:90px">
</section>
</body></html>'''


def _make_sheet(path: Path, columns: int, rows: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (columns * 640, rows * 388), (24, 24, 24))
    draw = ImageDraw.Draw(image)
    for index in range(columns * rows):
        column, row = index % columns, index // columns
        draw.rectangle(
            [column * 640 + 4, row * 388 + 4,
             (column + 1) * 640 - 4, (row + 1) * 388 - 4],
            outline=(69, 194, 180), width=3,
        )
    image.save(path, format="PNG")


def _look_payload(storage: Path, project_id: str, revision: str, frames: list[dict],
                  unsampled: list[str] | None = None) -> dict:
    columns = min(3, max(1, len(frames)))
    rows = max(1, math.ceil(len(frames) / columns))
    sheet_path = storage / project_id / ".film" / "cache" / "look" / f"contact-{revision}.png"
    _make_sheet(sheet_path, columns, rows)
    return {
        "ok": True,
        "project_id": project_id,
        "revision": revision,
        "duration": max((frame["time"] for frame in frames), default=0) + 1,
        "image_url": "/file?path=" + quote(str(sheet_path), safe=""),
        "sheet": {
            "columns": columns, "rows": rows, "cell_width": 640, "cell_height": 388,
            "image_width": columns * 640, "image_height": rows * 388, "count": len(frames),
        },
        "frames": [
            {"index": index, "time": frame["time"],
             "active_clips": frame.get("active_clips", [])}
            for index, frame in enumerate(frames)
        ],
        "sampled_clip_ids": [clip["clip_id"] for frame in frames for clip in frame.get("active_clips", [])],
        "unsampled_clip_ids": list(unsampled or []),
        "determinism_status": "PASS",
        "resource_snapshot": {},
    }


def _film_bytes(project: Path) -> bytes:
    return (project / "film.html").read_bytes()


def _rewrite_film_revision(storage: Path, project_id: str) -> str:
    """Change one clip attribute and return the new revision (caller holds lock)."""
    film_path = storage / project_id / "film.html"
    document = fd.parse_film(film_path.read_text(encoding="utf-8"))
    for track in document["tracks"]:
        for clip in track["clips"]:
            if "at" in clip.get("attrs", {}):
                clip["attrs"]["at"] = "0.25"
                text = fd.serialize_film(document)
                film_path.write_text(text, encoding="utf-8")
                return fd.revision_of(text)
    raise AssertionError("film has no clip with an at attribute")


class _DrainingThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that waits for its request-handler threads on close."""

    daemon_threads = False
    block_on_close = True


def _server_threads() -> set[int]:
    return {item.ident for item in threading.enumerate() if item.is_alive()}


def _drain_server(server, thread, baseline: set[int]) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    assert not thread.is_alive(), "serve_forever thread is still running after close"
    leftover = sorted(
        item.name for item in threading.enumerate()
        if item.is_alive() and item.ident not in baseline
    )
    assert leftover == [], f"server threads outlived server_close: {leftover}"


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


@asynccontextmanager
async def _studio(tmp_path, monkeypatch, films: dict[str, str], responder):
    storage = tmp_path / "composer"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage
    web_server.STORAGE = storage.parent
    for project_id, film in films.items():
        project = storage / project_id
        (project / "media").mkdir(parents=True, exist_ok=True)
        (project / "img").mkdir(parents=True, exist_ok=True)
        (project / "media" / "a.mp4").write_bytes(b"")
        Image.new("RGB", (32, 32), (120, 160, 200)).save(project / "img" / "p.png", format="PNG")
        (project / "film.html").write_text(film, encoding="utf-8")
    server = _DrainingThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    baseline = _server_threads()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            context = await browser.new_context(viewport={"width": 1440, "height": 1000})
            page = await context.new_page()
            if responder is not None:
                await page.route("**/api/editor/film/look", responder)
            try:
                yield page, storage, server.server_port
            finally:
                await context.close()
                await browser.close()
    finally:
        _drain_server(server, thread, baseline)


def _respond_ok(storage: Path, state: dict):
    async def respond(route):
        request = json.loads(route.request.post_data or "{}")
        project_id = request.get("project_id")
        revision = request.get("expected_revision")
        if state.get("error"):
            await route.fulfill(status=500, content_type="application/json",
                                body=json.dumps({"ok": False, "code": "LOOK_FAILED",
                                                 "error": state["error"]}))
            return
        frames = state["frames"]
        if callable(frames):
            frames = frames(project_id, revision)
        payload = _look_payload(storage, project_id, revision, frames,
                                unsampled=state.get("unsampled"))
        await route.fulfill(status=200, content_type="application/json",
                            body=json.dumps(payload))
    return respond


def test_filmstrip_loads_tiles_reports_clips_and_seeks(tmp_path, monkeypatch):
    state = {"frames": [
        {"time": 2.0, "active_clips": [{"clip_id": "v1", "track_id": "video-track", "tag": "video"}]},
        {"time": 6.0, "active_clips": [{"clip_id": "i1", "track_id": "image-track", "tag": "img"}]},
    ]}

    async def scenario():
        async with _studio(tmp_path, monkeypatch, {"strip-a": FILM_TWO}, None) as (page, storage, port):
            await page.route("**/api/editor/film/look", _respond_ok(storage, state))
            await _open_studio(page, port, "strip-a")
            tiles = page.locator("#fs-filmstrip .fs-filmstrip-tile")
            await tiles.nth(1).wait_for(state="visible")
            assert await tiles.count() == 2
            first_text = await tiles.nth(0).inner_text()
            second_text = await tiles.nth(1).inner_text()
            assert "v1" in first_text and "video-track" in first_text
            assert "i1" in second_text and "image-track" in second_text
            assert "未采样" not in await page.locator("#fs-filmstrip .fs-filmstrip-meta").inner_text()
            background = await tiles.nth(1).evaluate("el => el.style.backgroundImage")
            assert "/file?path=" in background
            assert await tiles.nth(0).evaluate("el => el.style.backgroundSize") == "200% 100%"

            await tiles.nth(0).click()
            await page.wait_for_function(
                "() => document.querySelector('#fs-monitor-time').textContent.includes('00:02')"
            )
            assert (await page.evaluate("window.filmStudioSelectionState()"))["selectedId"] == "v1"
            await tiles.nth(1).click()
            await page.wait_for_function(
                "() => document.querySelector('#fs-monitor-time').textContent.includes('00:06')"
            )

    asyncio.run(scenario())


def test_filmstrip_shows_all_overlapping_clips_without_guessing(tmp_path, monkeypatch):
    state = {"frames": [{
        "time": 2.0,
        "active_clips": [
            {"clip_id": "v1", "track_id": "video-track", "tag": "video"},
            {"clip_id": "i1", "track_id": "image-track", "tag": "img"},
        ],
    }], "unsampled": ["extra-clip"]}

    async def scenario():
        async with _studio(tmp_path, monkeypatch, {"strip-overlap": FILM_OVERLAP}, None) as (page, storage, port):
            await page.route("**/api/editor/film/look", _respond_ok(storage, state))
            await _open_studio(page, port, "strip-overlap")
            tile = page.locator("#fs-filmstrip .fs-filmstrip-tile").first
            await tile.wait_for(state="visible")
            text = await tile.inner_text()
            assert "v1" in text and "i1" in text
            meta = await page.locator("#fs-filmstrip .fs-filmstrip-meta").inner_text()
            assert "中点未单独采样" in meta
            assert "未检查" not in meta
            before = await page.evaluate("window.filmStudioSelectionState()")
            await tile.click()
            await page.wait_for_function(
                "() => document.querySelector('#fs-monitor-time').textContent.includes('00:02')"
            )
            after = await page.evaluate("window.filmStudioSelectionState()")
            assert after["selectedId"] == before["selectedId"]

    asyncio.run(scenario())


def test_filmstrip_error_state_is_visible(tmp_path, monkeypatch):
    state = {"frames": [], "error": "look backend unavailable"}

    async def scenario():
        async with _studio(tmp_path, monkeypatch, {"strip-error": FILM_TWO}, None) as (page, storage, port):
            await page.route("**/api/editor/film/look", _respond_ok(storage, state))
            await _open_studio(page, port, "strip-error")
            await page.wait_for_function(
                "() => (document.querySelector('#fs-filmstrip .fs-filmstrip-meta')?.textContent || '')"
                ".includes('联系表不可用')"
            )
            assert await page.locator("#fs-filmstrip .fs-filmstrip-tile").count() == 0

    asyncio.run(scenario())


def test_filmstrip_replaces_old_revision_and_project(tmp_path, monkeypatch):
    frames_by_project = {
        "strip-a": [{"time": 2.0, "active_clips": [
            {"clip_id": "v1", "track_id": "video-track", "tag": "video"}]}],
        "strip-b": [{"time": 1.0, "active_clips": [
            {"clip_id": "b1", "track_id": "video-track", "tag": "video"}]}],
    }
    films = {
        "strip-a": FILM_TWO,
        "strip-b": FILM_TWO.replace('id="v1"', 'id="b1"'),
    }

    async def scenario():
        async with _studio(tmp_path, monkeypatch, films, None) as (page, storage, port):
            await page.route("**/api/editor/film/look",
                             _respond_ok(storage, {"frames": lambda pid, rev: frames_by_project[pid]}))
            await _open_studio(page, port, "strip-a")
            await page.locator("#fs-filmstrip .fs-filmstrip-tile").first.wait_for(state="visible")
            await page.evaluate("""() => {
              const select=document.querySelector('#editor-project');
              if(![...select.options].find(item=>item.value==='strip-b')){
                select.add(new Option('strip-b','strip-b'));
              }
              select.value='strip-b';
            }""")
            await page.evaluate("window.filmStudioLoad(true)")
            await page.wait_for_function(
                "() => (document.querySelector('#fs-filmstrip')?.textContent || '').includes('b1')"
            )
            assert "v1" not in await page.locator("#fs-filmstrip").inner_text()

    asyncio.run(scenario())


def test_filmstrip_invalidates_old_revision_on_same_project(tmp_path, monkeypatch):
    state = {"new_rev": None,
             "frames": lambda pid, rev: [{
                 "time": 4.0 if rev == state["new_rev"] else 2.0,
                 "active_clips": [{"clip_id": "v1", "track_id": "video-track",
                                   "tag": "video"}],
             }]}

    async def scenario():
        async with _studio(tmp_path, monkeypatch, {"strip-rev": FILM_TWO}, None) as (page, storage, port):
            await page.route("**/api/editor/film/look", _respond_ok(storage, state))
            await _open_studio(page, port, "strip-rev")
            first = page.locator("#fs-filmstrip .fs-filmstrip-tile").first
            await first.wait_for(state="visible")
            assert "00:02" in await first.inner_text()

            old_rev = fd.read_project_film("strip-rev")["rev"]
            changed = fd.edit_project_film(
                "strip-rev", old_rev,
                [{"op": "set", "clip": "v1", "field": "at", "value": "0.1"}],
                require_base=True, source="screening-revision-browser-test",
            )
            assert changed.get("ok") is True
            state["new_rev"] = changed["rev"]
            await page.evaluate("window.filmStudioLoad(true)")
            await page.wait_for_function(
                "(rev) => window.filmStudioFilmStripState().rev === rev",
                arg=changed["rev"],
            )
            await page.wait_for_function(
                "() => (document.querySelector('#fs-filmstrip')?.textContent || '').includes('00:04')"
            )
            assert "00:02" not in await page.locator("#fs-filmstrip").inner_text()

    asyncio.run(scenario())


def test_monitor_zoom_pan_reset_keep_film_document_unchanged(tmp_path, monkeypatch):
    state = {"frames": [{"time": 2.0, "active_clips": [
        {"clip_id": "v1", "track_id": "video-track", "tag": "video"}]}]}

    async def scenario():
        async with _studio(tmp_path, monkeypatch, {"strip-zoom": FILM_TWO}, None) as (page, storage, port):
            await page.route("**/api/editor/film/look", _respond_ok(storage, state))
            await _open_studio(page, port, "strip-zoom")
            project = storage / "strip-zoom"
            before = _film_bytes(project)
            runtime = next(
                frame for frame in page.frames if frame.url.endswith("/static/film-runtime.html")
            )
            await runtime.wait_for_function("() => !!document.querySelector('#stage')")
            baseline = await runtime.locator("#stage").evaluate("el => el.style.transform")
            baseline_scale = float(baseline.rsplit("scale(", 1)[1].rstrip(")"))

            await page.locator('[data-monitor-view="in"]').click()
            await page.wait_for_function(
                "() => document.querySelector('#fs-monitor-zoom-label').textContent === '125%'"
            )
            await runtime.wait_for_function("() => window.filmRuntimeViewState().zoom === 1.25")
            zoomed = await runtime.locator("#stage").evaluate("el => el.style.transform")
            assert float(zoomed.rsplit("scale(", 1)[1].rstrip(")")) > baseline_scale

            box = await runtime.locator("#viewport").bounding_box()
            assert box is not None
            await page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            await page.mouse.down()
            await page.mouse.move(box["x"] + box["width"] / 2 + 32,
                                  box["y"] + box["height"] / 2 + 20, steps=4)
            await page.mouse.up()
            panned = await runtime.locator("#stage").evaluate("el => el.style.transform")
            assert "translate(" in panned
            import re
            pan = re.search(r"translate\((-?[\d.]+)px,\s*(-?[\d.]+)px\)", panned)
            assert pan and (abs(float(pan.group(1))) > 0 or abs(float(pan.group(2))) > 0)

            await page.locator('[data-monitor-view="reset"]').click()
            await page.wait_for_function(
                "() => document.querySelector('#fs-monitor-zoom-label').textContent === '100%'"
            )
            await runtime.wait_for_function(
                "() => { const s=window.filmRuntimeViewState(); "
                "return s.zoom === 1 && s.panX === 0 && s.panY === 0; }"
            )
            reset_transform = await runtime.locator("#stage").evaluate("el => el.style.transform")
            assert "translate(0px, 0px)" in reset_transform
            assert _film_bytes(project) == before

            await page.set_viewport_size({"width": 1100, "height": 820})
            await page.wait_for_timeout(150)
            resized = await runtime.locator("#stage").evaluate("el => el.style.transform")
            assert "scale(" in resized
            assert await page.locator("#fs-monitor-zoom-label").inner_text() == "100%"

            await page.locator('[data-film-action="monitor-fullscreen"]').click()
            await page.wait_for_function("() => !!document.fullscreenElement", timeout=5000)
            await page.evaluate("document.exitFullscreen()")
            await page.wait_for_function("() => !document.fullscreenElement", timeout=5000)
            assert await page.locator("#fs-monitor-zoom-label").inner_text() == "100%"

    asyncio.run(scenario())


def _post_look(port: int, project_id: str, revision: str) -> dict:
    request = Request(
        f"http://127.0.0.1:{port}/api/editor/film/look",
        data=json.dumps({
            "project_id": project_id,
            "expected_revision": revision,
            "max_samples": 24,
        }).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=180) as response:
        assert response.status == 200
        payload = json.loads(response.read().decode("utf-8"))
    assert payload["ok"] is True
    return payload


def test_filmstrip_uses_real_look_api(tmp_path, monkeypatch):
    films = {
        "strip-real": FILM_IMAGE_TWO,
        "strip-real-b": FILM_IMAGE.replace('id="i1"', 'id="b1"'),
    }

    async def scenario():
        async with _studio(tmp_path, monkeypatch, films, None) as (page, storage, port):
            for project_id in films:
                Image.new("RGB", (160, 90), (40, 80, 120)).save(
                    storage / project_id / "img" / "p.png", format="PNG")
            project = storage / "strip-real"
            before = _film_bytes(project)
            before_rev = fd.read_project_film("strip-real")["rev"]

            payload = _post_look(port, "strip-real", before_rev)
            assert payload["revision"] == before_rev
            assert payload["determinism_status"] == "PASS"
            assert [frame["time"] for frame in payload["frames"]] == [2.0, 6.0]
            assert [[clip["clip_id"] for clip in frame["active_clips"]]
                    for frame in payload["frames"]] == [["i1"], ["i2"]]
            assert payload["sheet"]["count"] == 2
            assert payload["sheet"]["columns"] == 2
            assert payload["image_url"].startswith("/file?path=")

            with urlopen(f"http://127.0.0.1:{port}{payload['image_url']}", timeout=30) as response:  # noqa: ASYNC210 - test-local blocking fetch
                assert response.status == 200
                sheet_bytes = response.read()
            with Image.open(BytesIO(sheet_bytes)) as sheet:
                assert sheet.size == (
                    payload["sheet"]["image_width"], payload["sheet"]["image_height"])

            await _open_studio(page, port, "strip-real")
            tiles = page.locator("#fs-filmstrip .fs-filmstrip-tile")
            await tiles.nth(1).wait_for(state="visible", timeout=60000)
            assert await tiles.count() == 2
            first, second = tiles.nth(0), tiles.nth(1)
            first_text = await first.inner_text()
            second_text = await second.inner_text()
            assert "i1" in first_text and "image-track" in first_text
            assert "00:02" in first_text
            assert "i2" in second_text and "image-track" in second_text
            assert "00:06" in second_text
            assert payload["image_url"] in await first.evaluate("el => el.style.backgroundImage")
            assert "未采样" not in await page.locator("#fs-filmstrip .fs-filmstrip-meta").inner_text()

            await first.click()
            await page.wait_for_function(
                "() => document.querySelector('#fs-monitor-time').textContent.includes('00:02')")
            assert (await page.evaluate("window.filmStudioSelectionState()"))["selectedId"] == "i1"
            await second.click()
            await page.wait_for_function(
                "() => document.querySelector('#fs-monitor-time').textContent.includes('00:06')")
            assert (await page.evaluate("window.filmStudioSelectionState()"))["selectedId"] == "i2"

            await page.locator('[data-monitor-view="in"]').click()
            await page.wait_for_function(
                "() => document.querySelector('#fs-monitor-zoom-label').textContent === '125%'")
            await page.locator('[data-monitor-view="reset"]').click()
            await page.wait_for_function(
                "() => document.querySelector('#fs-monitor-zoom-label').textContent === '100%'")
            assert _film_bytes(project) == before
            assert fd.read_project_film("strip-real")["rev"] == before_rev

            await page.evaluate("""() => {
              const select=document.querySelector('#editor-project');
              if(![...select.options].find(item=>item.value==='strip-real-b')){
                select.add(new Option('strip-real-b','strip-real-b'));
              }
              select.value='strip-real-b';
            }""")
            await page.evaluate("window.filmStudioLoad(true)")
            await page.wait_for_function(
                "() => (document.querySelector('#fs-filmstrip')?.textContent || '').includes('b1')")
            strip_text = await page.locator("#fs-filmstrip").inner_text()
            assert "b1" in strip_text and "i1" not in strip_text

            old_rev = fd.read_project_film("strip-real-b")["rev"]
            changed = fd.edit_project_film(
                "strip-real-b", old_rev,
                [{"op": "set", "clip": "b1", "field": "at", "value": "2"}],
                require_base=True, source="screening-real-look-browser-test",
            )
            assert changed.get("ok") is True
            stale = Request(
                f"http://127.0.0.1:{port}/api/editor/film/look",
                data=json.dumps({
                    "project_id": "strip-real-b",
                    "expected_revision": old_rev,
                    "max_samples": 24,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with pytest.raises(HTTPError) as raised:
                urlopen(stale, timeout=30)  # noqa: ASYNC210 - test-local blocking request
            assert raised.value.code == 409
            conflict = json.loads(raised.value.read().decode("utf-8"))
            assert conflict["code"] == "REVISION_CONFLICT"

            await page.evaluate("window.filmStudioLoad(true)")
            await page.wait_for_function(
                "(rev) => window.filmStudioFilmStripState().rev === rev", arg=changed["rev"])
            await page.wait_for_function(
                "() => (document.querySelector('#fs-filmstrip')?.textContent || '').includes('00:04')")
            assert "00:02" not in await page.locator("#fs-filmstrip").inner_text()

    asyncio.run(scenario())


def _runtime_frame(page):
    return next(
        frame for frame in page.frames if frame.url.endswith("/static/film-runtime.html"))


async def _open_studio_async(page, port: int, project_id: str) -> None:
    response = await page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
    assert response and response.status == 200
    await page.locator("#tab-editor").click()
    await page.locator("#pane-editor").wait_for(state="visible")
    await page.wait_for_function(
        "() => { const select=document.querySelector('#editor-project');"
        "return !!select && select.options.length > 0; }")
    await page.evaluate("""(pid) => {
      const select=document.querySelector('#editor-project');
      let option=[...select.options].find(item=>item.value===pid);
      if(!option){option=new Option(pid,pid);select.add(option);}
      select.value=pid;
    }""", project_id)
    await page.evaluate("window.filmStudioToggle()")
    await page.locator("#film-studio-panel.fs-studio-expanded").wait_for(state="visible")


async def _switch_project_async(page, project_id: str) -> None:
    await page.evaluate("""(pid) => {
      const select=document.querySelector('#editor-project');
      if(![...select.options].find(item=>item.value===pid)){
        select.add(new Option(pid,pid));
      }
      select.value=pid;
    }""", project_id)
    await page.evaluate("window.filmStudioLoad(true)")


async def _wait_review_draw_geometry(runtime, timeout_ms=5000) -> dict:
    """Wait for drawing-stable review geometry inside the runtime iframe.

    Runs entirely inside the iframe in one evaluate: samples the outer
    ``fs-preview-composition`` iframe (via ``window.frameElement``), the inner
    ``#viewport``/``#stage`` (with its computed transform) and the
    ``#fs-review-overlay`` SVG every requestAnimationFrame and only succeeds
    once all of them move less than 0.25 CSS px for three consecutive frames,
    with a finite positive stage transform scale. No fixed sleeps. Returns the
    last sampled geometry snapshot; on timeout the caller can attach it to an
    AssertionError.
    """
    return await runtime.evaluate("""(timeoutMs) => new Promise((resolve) => {
      const startedAt = performance.now();
      const rect = (el) => {
        const box = el.getBoundingClientRect();
        return [box.x, box.y, box.width, box.height];
      };
      const read = () => {
        const outerFrame = window.frameElement;
        const stage = document.getElementById('stage');
        const viewport = document.getElementById('viewport');
        const overlay = document.getElementById('fs-review-overlay');
        const stageStyle = stage ? getComputedStyle(stage) : null;
        return {
          outerFrame: outerFrame ? rect(outerFrame) : null,
          viewport: viewport ? rect(viewport) : null,
          stage: stage ? rect(stage) : null,
          stageTransform: stageStyle ? stageStyle.transform : null,
          overlay: overlay ? rect(overlay) : null,
          svgConnected: overlay ? overlay.isConnected : false,
          devicePixelRatio: window.devicePixelRatio,
          innerViewport: [window.innerWidth, window.innerHeight],
        };
      };
      const validRect = (value) => value !== null && value.length === 4 &&
        value[2] > 0 && value[3] > 0;
      const positiveScale = (value) => {
        if (!value || value === 'none') return false;
        const match = /matrix\\(([^)]+)\\)/.exec(value);
        if (!match) return false;
        const parts = match[1].split(',').map((part) => Number(part.trim()));
        return parts.length === 6 && parts.every(Number.isFinite) &&
          parts[0] > 0 && parts[3] > 0;
      };
      const complete = (state) => state.outerFrame !== null &&
        state.viewport !== null && state.stage !== null &&
        state.overlay !== null && state.svgConnected === true &&
        positiveScale(state.stageTransform) &&
        validRect(state.outerFrame) && validRect(state.viewport) &&
        validRect(state.stage) && validRect(state.overlay);
      const same = (a, b) => (a === null && b === null) ||
        (a !== null && b !== null && a.length === b.length &&
          a.every((value, index) => Math.abs(value - b[index]) < 0.25));
      const stable = (current, previous) => !!previous &&
        complete(current) &&
        same(current.outerFrame, previous.outerFrame) &&
        same(current.viewport, previous.viewport) &&
        same(current.stage, previous.stage) &&
        current.stageTransform === previous.stageTransform &&
        same(current.overlay, previous.overlay);
      let previous = null;
      let stableFrames = 0;
      const tick = () => {
        const current = read();
        if (stable(current, previous)) stableFrames += 1;
        else stableFrames = 0;
        previous = current;
        if (stableFrames >= 3) {
          resolve({stable: true, state: current});
          return;
        }
        if (performance.now() - startedAt >= timeoutMs) {
          resolve({stable: false, state: current});
          return;
        }
        requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    })""", timeout_ms)


async def _wait_review_draw_geometry_or_fail(runtime, timeout_ms=5000) -> dict:
    result = await _wait_review_draw_geometry(runtime, timeout_ms)
    state = result["state"]
    if (not result["stable"] or state["outerFrame"] is None
            or state["viewport"] is None or state["stage"] is None
            or not state["overlay"] or state["svgConnected"] is not True
            or any(value[2] <= 0 or value[3] <= 0 for value in (
                state["outerFrame"], state["viewport"], state["stage"],
                state["overlay"]))):
        raise AssertionError(
            "review overlay geometry did not stabilize before drawing: "
            f"{result['state']}")
    return result["state"]


def _assert_stable_review_baseline(geometry: dict, baseline_fraction) -> None:
    assert baseline_fraction[0] >= 0.0 and baseline_fraction[1] >= 0.0, (
        "review annotation fraction must be measurable inside the stage",
        baseline_fraction, geometry)
    assert abs(baseline_fraction[0] - 0.4) < 0.03, (
        baseline_fraction, geometry)
    assert abs(baseline_fraction[1] - 0.425) < 0.03, (
        baseline_fraction, geometry)


async def _draw_annotation(page, overlay, tool: str, start, end, expected_count: int,
                           runtime=None) -> None:
    await page.locator(f'[data-review-tool="{tool}"]').click()
    if runtime is not None:
        await _wait_review_draw_geometry_or_fail(runtime)
    box = await overlay.bounding_box()
    assert box and box["width"] > 0 and box["height"] > 0
    x1 = box["x"] + box["width"] * start[0]
    y1 = box["y"] + box["height"] * start[1]
    await page.mouse.move(x1, y1)
    await page.mouse.down()
    if end is None:
        await page.mouse.up()
    else:
        await page.mouse.move(
            box["x"] + box["width"] * end[0],
            box["y"] + box["height"] * end[1], steps=8)
        await page.mouse.up()
    await page.locator("#fs-review-save").click()
    await page.wait_for_function(
        "(count) => window.filmStudioReviewState().items.length === count",
        arg=expected_count)
    if runtime is not None:
        await _wait_review_draw_geometry_or_fail(runtime)


def _get_review_state(port: int, project_id: str) -> dict:
    with urlopen(
            f"http://127.0.0.1:{port}/api/editor/film/review-state"
            f"?project_id={quote(project_id)}", timeout=30) as response:
        assert response.status == 200
        return json.loads(response.read().decode("utf-8"))


def _post_review_item(port: int, project_id: str, revision: str, item: dict):
    request = Request(
        f"http://127.0.0.1:{port}/api/editor/film/review-state",
        data=json.dumps({
            "project_id": project_id,
            "expected_revision": revision,
            "item": item,
        }).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _run_async_studio(tmp_path, monkeypatch, films: dict[str, str], scenario, *,
                      viewport=None) -> None:
    storage = tmp_path / "composer"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage
    web_server.STORAGE = storage.parent
    for project_id, film in films.items():
        project = storage / project_id
        (project / "media").mkdir(parents=True, exist_ok=True)
        (project / "img").mkdir(parents=True, exist_ok=True)
        (project / "media" / "a.mp4").write_bytes(b"")
        Image.new("RGB", (32, 32), (120, 160, 200)).save(project / "img" / "p.png", format="PNG")
        (project / "film.html").write_text(film, encoding="utf-8")
    server = _DrainingThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    baseline = _server_threads()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def run():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            context = await browser.new_context(
                viewport=viewport or {"width": 1440, "height": 1000})
            page = await context.new_page()
            try:
                await scenario(page, storage, server.server_port)
            finally:
                await context.close()
                await browser.close()

    try:
        asyncio.run(run())
    finally:
        _drain_server(server, thread, baseline)


def _run_review_api(tmp_path, monkeypatch, films: dict[str, str], scenario) -> None:
    storage = tmp_path / "composer"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage
    web_server.STORAGE = storage.parent
    for project_id, film in films.items():
        project = storage / project_id
        (project / "img").mkdir(parents=True, exist_ok=True)
        (project / "film.html").write_text(film, encoding="utf-8")
    server = _DrainingThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    baseline = _server_threads()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        scenario(server.server_port, storage)
    finally:
        _drain_server(server, thread, baseline)


def test_review_state_concurrent_posts_preserve_all_items(tmp_path, monkeypatch):
    def scenario(port, storage):
        revision = fd.read_project_film("review-atomic")["rev"]
        items = [{
            "id": f"concurrent-{index}",
            "type": "annotation",
            "film_revision": revision,
            "time": 0.1 * index,
            "geometry": {"kind": "point", "x": 0.01 * index, "y": 0.5},
        } for index in range(16)]
        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(
                lambda item: _post_review_item(
                    port, "review-atomic", revision, item), items))
        assert [status for status, _payload in results] == [200] * 16, results
        persisted = _get_review_state(port, "review-atomic")
        persisted_ids = {item["id"] for item in persisted["state"]["items"]}
        assert persisted_ids == {item["id"] for item in items}
        assert len(persisted["state"]["items"]) == 16

    _run_review_api(tmp_path, monkeypatch, {"review-atomic": FILM_IMAGE}, scenario)


def test_review_post_revision_check_and_append_share_one_lock(tmp_path, monkeypatch):
    editor_inside = threading.Event()
    release_editor = threading.Event()
    lock_attempted = threading.Event()
    post_done = threading.Event()

    def scenario(port, storage):
        from video_director import project_review_state as review_state
        project_id = "review-lock-atomic"
        old_revision = fd.read_project_film(project_id)["rev"]
        before_items = _get_review_state(port, project_id)["state"]["items"]
        real_module_lock = review_state.project_lock

        def tracking_lock(pid):
            lock_attempted.set()
            return real_module_lock(pid)

        monkeypatch.setattr(review_state, "project_lock", tracking_lock)

        def editor():
            with project_lock(project_id):
                editor_inside.set()
                assert release_editor.wait(15)
                _rewrite_film_revision(storage, project_id)

        result = {}

        def post():
            item = {
                "id": "stale-lock-atomic",
                "type": "annotation",
                "film_revision": old_revision,
                "time": 0.5,
                "geometry": {"kind": "point", "x": 0.2, "y": 0.5},
            }
            result["value"] = _post_review_item(port, project_id, old_revision, item)
            post_done.set()

        editor_thread = threading.Thread(target=editor, daemon=True)
        editor_thread.start()
        assert editor_inside.wait(10), "editor never took the project lock"
        post_thread = threading.Thread(target=post, daemon=True)
        post_thread.start()
        assert lock_attempted.wait(10), "review POST never reached project_lock"
        assert not post_done.is_set(), (
            "review POST completed while the FilmDocument writer held the lock")
        release_editor.set()
        editor_thread.join(timeout=20)
        post_thread.join(timeout=20)
        assert not editor_thread.is_alive()
        assert not post_thread.is_alive(), "review POST deadlocked on the project lock"

        status, payload = result["value"]
        assert status == 409, (status, payload)
        assert payload["code"] == "REVISION_CONFLICT"
        assert payload.get("saved") is not True
        assert _get_review_state(port, project_id)["state"]["items"] == before_items
        assert fd.read_project_film(project_id)["rev"] != old_revision

    _run_review_api(tmp_path, monkeypatch, {"review-lock-atomic": FILM_IMAGE}, scenario)


def test_review_get_revision_and_state_are_one_locked_snapshot(tmp_path, monkeypatch):
    editor_inside = threading.Event()
    release_editor = threading.Event()
    get_attempted = threading.Event()
    get_done = threading.Event()

    def scenario(port, storage):
        from video_director import project_review_state as review_state
        project_id = "review-lock-snapshot"
        old_revision = fd.read_project_film(project_id)["rev"]
        real_module_lock = review_state.project_lock

        def tracking_lock(pid):
            get_attempted.set()
            return real_module_lock(pid)

        monkeypatch.setattr(review_state, "project_lock", tracking_lock)

        def editor():
            with project_lock(project_id):
                editor_inside.set()
                assert release_editor.wait(15)
                _rewrite_film_revision(storage, project_id)

        holder = {}

        def read():
            holder["value"] = _get_review_state(port, project_id)
            get_done.set()

        editor_thread = threading.Thread(target=editor, daemon=True)
        editor_thread.start()
        assert editor_inside.wait(10), "editor never took the project lock"
        get_thread = threading.Thread(target=read, daemon=True)
        get_thread.start()
        assert get_attempted.wait(10), "review GET never reached project_lock"
        assert not get_done.is_set(), (
            "review GET returned while the FilmDocument writer held the lock")
        release_editor.set()
        editor_thread.join(timeout=20)
        get_thread.join(timeout=20)
        assert not editor_thread.is_alive()
        assert not get_thread.is_alive()

        new_revision = fd.read_project_film(project_id)["rev"]
        assert new_revision != old_revision
        assert holder["value"]["revision"] == new_revision
        assert isinstance(holder["value"]["state"]["items"], list)

    _run_review_api(tmp_path, monkeypatch, {"review-lock-snapshot": FILM_IMAGE}, scenario)


def test_review_ui_annotations_comments_and_reload(tmp_path, monkeypatch):
    async def scenario(page, storage, port):
        project = storage / "review-a"
        film_before = _film_bytes(project)
        revision = fd.read_project_film("review-a")["rev"]
        await _open_studio_async(page, port, "review-a")
        runtime = _runtime_frame(page)
        await runtime.wait_for_function("() => !!document.querySelector('#stage')")
        overlay = runtime.locator("#fs-review-overlay")
        await overlay.wait_for(state="attached", timeout=15000)

        await _draw_annotation(page, overlay, "rect", (0.18, 0.22), (0.52, 0.56), 1, runtime=runtime)
        await _draw_annotation(page, overlay, "point", (0.42, 0.38), None, 2, runtime=runtime)
        await _draw_annotation(page, overlay, "freehand", (0.2, 0.68), (0.62, 0.8), 3, runtime=runtime)

        await page.evaluate("window.filmStudioSeek(1)")
        await page.locator("#fs-review-range-start").click()
        await page.evaluate("window.filmStudioSeek(2)")
        await page.locator("#fs-review-range-end").click()
        await page.locator("#fs-review-text").fill("  需要复核这一帧  ")
        await page.locator('[data-review-add="comment"]').click()
        await page.wait_for_function(
            "() => window.filmStudioReviewState().items.length === 4")

        await page.evaluate("window.filmStudioSeek(2.5)")
        await page.locator("#fs-review-range-start").click()
        await page.evaluate("window.filmStudioSeek(3.5)")
        await page.locator("#fs-review-range-end").click()
        await page.locator("#fs-review-text").fill("这个镜头是否符合脚本？")
        await page.locator('[data-review-add="question"]').click()
        await page.wait_for_function(
            "() => window.filmStudioReviewState().items.length === 5")

        state = await page.evaluate("window.filmStudioReviewState()")
        items = state["items"]
        assert [item["type"] for item in items] == [
            "annotation", "annotation", "annotation", "comment", "question"]
        assert all(item["film_revision"] == revision for item in items)
        assert all(item.get("clip_id") == "i1" for item in items)

        # Geometry annotations use the capture-backed endpoint: each is tied to
        # a real PNG and the exact resource snapshot; comments/questions stay text-only.
        for annotation in items[:3]:
            screenshot = annotation.get("screenshot")
            assert screenshot and re.fullmatch(r"screenshots/[0-9a-f]{64}\.png", screenshot["path"])
            screenshot_path = project / ".video-director" / "reviews" / screenshot["path"]
            png = screenshot_path.read_bytes()
            assert png.startswith(bytes([137, 80, 78, 71, 13, 10, 26, 10]))
            assert hashlib.sha256(png).hexdigest() == screenshot["sha256"]
            assert isinstance(annotation.get("resource_snapshot"), dict)
        assert all("screenshot" not in item for item in items[3:])
        assert all("resource_snapshot" not in item for item in items[3:])

        rect, point, freehand = (items[0]["geometry"], items[1]["geometry"],
                                 items[2]["geometry"])
        assert rect["kind"] == "rect"
        assert 0 <= rect["x"] <= 1 and 0 <= rect["y"] <= 1
        assert 0 < rect["width"] <= 1 and 0 < rect["height"] <= 1
        assert point["kind"] == "point" and 0 <= point["x"] <= 1 and 0 <= point["y"] <= 1
        assert freehand["kind"] == "freehand"
        assert len(freehand["points"]) >= 2
        for x, y in freehand["points"]:
            assert 0 <= x <= 1 and 0 <= y <= 1
        assert items[0]["time"] == 0
        assert items[3]["time_range"] == [1.0, 2.0]
        assert items[3]["text"] == "需要复核这一帧"
        assert items[4]["time_range"] == [2.5, 3.5]

        persisted = _get_review_state(port, "review-a")
        assert persisted["revision"] == revision
        assert len(persisted["state"]["items"]) == 5
        assert _film_bytes(project) == film_before
        assert fd.read_project_film("review-a")["rev"] == revision
        assert not (project / "assets" / "manifest.json").exists()

        await page.reload(wait_until="domcontentloaded")
        await _open_studio_async(page, port, "review-a")
        runtime = _runtime_frame(page)
        overlay = runtime.locator("#fs-review-overlay")
        await overlay.wait_for(state="attached", timeout=15000)
        await page.wait_for_function(
            "() => window.filmStudioReviewState().items.length === 5")
        assert await runtime.locator("#fs-review-overlay rect").count() == 1
        assert await runtime.locator("#fs-review-overlay polyline").count() == 1
        assert await runtime.locator("#fs-review-overlay line").count() == 2
        review_list = await page.locator("#fs-review-list").inner_text()
        assert "需要复核这一帧" in review_list
        assert "这个镜头是否符合脚本？" in review_list
        assert "评论" in review_list and "问题" in review_list
        assert "clip i1" in review_list
        assert "历史" not in review_list

    _run_async_studio(tmp_path, monkeypatch, {"review-a": FILM_IMAGE}, scenario)


def _matrix_translation(text):
    """Return the (tx, ty) translation of a computed CSS matrix transform."""
    if not text or text == "none":
        return (0.0, 0.0)
    match = re.search(r"matrix\(([^)]*)\)", text)
    if not match:
        return (0.0, 0.0)
    values = [float(part) for part in match.group(1).split(",")]
    return (values[4], values[5])


async def _review_view_snapshot(runtime):
    """Read stage, overlay, rect bbox and rect CTM inside ONE JavaScript task.

    Two separate Playwright bounding_box() round-trips can observe different
    animation states, so every measurement used by the fraction assertions is
    captured here from the same frame.
    """
    return await runtime.evaluate("""() => {
      const stage = document.getElementById('stage');
      const viewport = document.getElementById('viewport');
      const overlay = document.getElementById('fs-review-overlay');
      const box = (el) => {
        const b = el.getBoundingClientRect();
        return [b.x, b.y, b.width, b.height];
      };
      const stageBox = stage ? box(stage) : null;
      const fraction = (clientX, clientY) => [
        stageBox ? (clientX - stageBox[0]) / Math.max(1e-9, stageBox[2]) : null,
        stageBox ? (clientY - stageBox[1]) / Math.max(1e-9, stageBox[3]) : null,
      ];
      const rects = overlay ? Array.from(overlay.querySelectorAll('rect')) : [];
      const first = rects[0] || null;
      let ctm = null;
      let ctmCenter = null;
      let ctmFraction = null;
      if (first) {
        const matrix = first.getScreenCTM();
        if (matrix) {
          ctm = [matrix.a, matrix.b, matrix.c, matrix.d, matrix.e, matrix.f];
          const cx = Number(first.getAttribute('x') || 0) +
            Number(first.getAttribute('width') || 0) / 2;
          const cy = Number(first.getAttribute('y') || 0) +
            Number(first.getAttribute('height') || 0) / 2;
          const point = new DOMPoint(cx, cy).matrixTransform(matrix);
          ctmCenter = [point.x, point.y];
          ctmFraction = fraction(point.x, point.y);
        }
      }
      let bboxFraction = null;
      let firstBox = null;
      if (first) {
        firstBox = box(first);
        bboxFraction = fraction(
          firstBox[0] + firstBox[2] / 2, firstBox[1] + firstBox[3] / 2);
      }
      const stageStyle = stage ? getComputedStyle(stage) : null;
      return {
        stage: stageBox,
        viewport: viewport ? box(viewport) : null,
        svg: overlay ? box(overlay) : null,
        svgConnected: overlay ? overlay.isConnected : false,
        svgParentId: overlay && overlay.parentElement ? overlay.parentElement.id : null,
        rectCount: rects.length,
        rectIds: rects.map((node) => node.getAttribute('data-review-id')),
        firstRect: firstBox,
        ctm: ctm,
        ctmCenter: ctmCenter,
        ctmFraction: ctmFraction,
        bboxFraction: bboxFraction,
        view: window.filmRuntimeViewState ? window.filmRuntimeViewState() : null,
        stageStyle: stageStyle ? {
          transform: stageStyle.transform,
          width: stageStyle.width,
          height: stageStyle.height,
        } : null,
      };
    }""")


async def _review_shape_fraction(runtime):
    snapshot = await _review_view_snapshot(runtime)
    stage = snapshot["stage"]
    viewport = snapshot["viewport"]
    assert stage and stage[2] > 0 and stage[3] > 0, snapshot
    assert viewport and viewport[2] > 0 and viewport[3] > 0, snapshot
    assert snapshot["bboxFraction"], snapshot
    return (snapshot["bboxFraction"][0], snapshot["bboxFraction"][1])


async def _wait_review_view_geometry(
        runtime, *, zoom=None, pan_nonzero=False, viewport_changed_from=None,
        pan_x=None, pan_y=None, overlay_parent_stage=False, timeout_ms=5000):
    """Wait for the runtime stage/overlay geometry to settle across animation frames.

    The zoom message, the pan pointer events and the fullscreen resize all reach the
    runtime iframe asynchronously, so the parent-side label and document.fullscreenElement
    can update before the iframe has re-laid out. Sample the stage, review overlay and
    first overlay rect bounding boxes (plus filmRuntimeViewState) every
    requestAnimationFrame and only accept the view when they move less than 0.25px for
    three consecutive frames. When pan_x/pan_y are provided the settled view must also
    match the requested pan within 1px; overlay_parent_stage requires the overlay SVG to
    be connected under #stage.
    """
    result = await runtime.evaluate("""(options) => new Promise((resolve) => {
      const stage = document.getElementById('stage');
      const viewport = document.getElementById('viewport');
      const startedAt = performance.now();
      const rect = (el) => {
        const box = el.getBoundingClientRect();
        return [box.x, box.y, box.width, box.height];
      };
      const same = (a, b) => Math.abs(a[0] - b[0]) < 0.25 &&
        Math.abs(a[1] - b[1]) < 0.25 &&
        Math.abs(a[2] - b[2]) < 0.25 &&
        Math.abs(a[3] - b[3]) < 0.25;
      const pairSame = (a, b) => (a === null && b === null) ||
        (a !== null && b !== null && same(a, b));
      const read = () => {
        const overlay = document.getElementById('fs-review-overlay');
        const firstRect = overlay ? overlay.querySelector('rect') : null;
        return {
          stage: rect(stage),
          overlay: overlay ? rect(overlay) : null,
          rect: firstRect ? rect(firstRect) : null,
          viewport: rect(viewport),
          svgConnected: overlay ? overlay.isConnected : false,
          svgParentId: overlay && overlay.parentElement ? overlay.parentElement.id : null,
          view: window.filmRuntimeViewState ? window.filmRuntimeViewState() : null,
        };
      };
      const matches = (state) => {
        if (options.zoom !== null &&
            (!state.view || state.view.zoom !== options.zoom)) return false;
        if (options.panNonzero &&
            (!state.view || (state.view.panX === 0 && state.view.panY === 0))) return false;
        if (options.panX !== null &&
            (!state.view || Math.abs(state.view.panX - options.panX) > 1.0)) return false;
        if (options.panY !== null &&
            (!state.view || Math.abs(state.view.panY - options.panY) > 1.0)) return false;
        if (options.overlayParentStage &&
            (!state.svgConnected || state.svgParentId !== 'stage')) return false;
        if (options.viewportChangedFrom &&
            same(state.viewport, options.viewportChangedFrom)) return false;
        return true;
      };
      let previous = null;
      let stableFrames = 0;
      const tick = () => {
        const current = read();
        const unchanged = !!previous && same(current.stage, previous.stage) &&
          pairSame(current.overlay, previous.overlay) &&
          pairSame(current.rect, previous.rect);
        stableFrames = matches(current) && unchanged ? stableFrames + 1 : 0;
        previous = current;
        if (stableFrames >= 3) {
          resolve({stable: true, state: current});
          return;
        }
        if (performance.now() - startedAt >= options.timeoutMs) {
          resolve({stable: false, state: current});
          return;
        }
        requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    })""", {
        "zoom": zoom,
        "panNonzero": pan_nonzero,
        "panX": pan_x,
        "panY": pan_y,
        "overlayParentStage": overlay_parent_stage,
        "viewportChangedFrom": viewport_changed_from,
        "timeoutMs": timeout_ms,
    })
    if not result["stable"]:
        raise AssertionError(
            f"runtime view geometry did not stabilize within {timeout_ms}ms: "
            f"{result['state']}")
    return result["state"]


def test_review_ui_revision_expiry_project_switch_and_view_transform(tmp_path, monkeypatch):
    films = {
        "review-a": FILM_IMAGE,
        "review-b": FILM_IMAGE.replace('id="i1"', 'id="b1"'),
    }

    async def scenario(page, storage, port):
        project = storage / "review-a"
        film_before = _film_bytes(project)
        revision = fd.read_project_film("review-a")["rev"]
        await _open_studio_async(page, port, "review-a")
        runtime = _runtime_frame(page)
        overlay = runtime.locator("#fs-review-overlay")
        await overlay.wait_for(state="attached", timeout=15000)
        await _draw_annotation(page, overlay, "rect", (0.25, 0.25), (0.55, 0.6), 1, runtime=runtime)
        await page.evaluate("window.filmStudioSeek(1)")
        await page.locator("#fs-review-range-start").click()
        await page.evaluate("window.filmStudioSeek(2)")
        await page.locator("#fs-review-range-end").click()
        await page.locator("#fs-review-text").fill("历史评论")
        await page.locator('[data-review-add="comment"]').click()
        await page.wait_for_function(
            "() => window.filmStudioReviewState().items.length === 2")
        await _wait_review_draw_geometry_or_fail(runtime)

        baseline_fraction = await _review_shape_fraction(runtime)
        baseline_geometry = await runtime.evaluate("""() => {
          const rect = (el) => {
            const box = el.getBoundingClientRect();
            return [box.x, box.y, box.width, box.height];
          };
          const stage = document.getElementById('stage');
          const stageStyle = stage ? getComputedStyle(stage) : null;
          const overlay = document.getElementById('fs-review-overlay');
          const first = overlay ? overlay.querySelector('rect') : null;
          return {
            outerFrame: window.frameElement ? rect(window.frameElement) : null,
            viewport: document.getElementById('viewport')
              ? rect(document.getElementById('viewport')) : null,
            stage: stage ? rect(stage) : null,
            stageTransform: stageStyle ? stageStyle.transform : null,
            overlay: overlay ? rect(overlay) : null,
            svgRect: first ? rect(first) : null,
            svgRectAttrs: first ? {
              x: first.getAttribute('x'), y: first.getAttribute('y'),
              width: first.getAttribute('width'), height: first.getAttribute('height'),
            } : null,
            devicePixelRatio: window.devicePixelRatio,
            innerViewport: [window.innerWidth, window.innerHeight],
          };
        }""")
        pointer = await page.evaluate(
            "() => [window.filmStudioReviewState().draft?.x ?? null,"
            " window.filmStudioReviewState().draft?.y ?? null]")
        assert baseline_fraction[0] >= 0.0 and baseline_fraction[1] >= 0.0, (
            "review annotation fraction must be measurable inside the stage",
            baseline_fraction, baseline_geometry, pointer)
        assert abs(baseline_fraction[0] - 0.4) < 0.03, (
            baseline_fraction, baseline_geometry, pointer)
        assert abs(baseline_fraction[1] - 0.425) < 0.03, (
            baseline_fraction, baseline_geometry, pointer)

        await page.locator('[data-monitor-view="in"]').click()
        await page.wait_for_function(
            "() => document.querySelector('#fs-monitor-zoom-label').textContent === '125%'")
        await _wait_review_view_geometry(runtime, zoom=1.25)
        zoomed_fraction = await _review_shape_fraction(runtime)
        assert abs(zoomed_fraction[0] - baseline_fraction[0]) < 0.02
        assert abs(zoomed_fraction[1] - baseline_fraction[1]) < 0.02

        await page.locator('[data-monitor-view="reset"]').click()
        await page.wait_for_function(
            "() => document.querySelector('#fs-monitor-zoom-label').textContent === '100%'")
        await _wait_review_view_geometry(runtime, zoom=1, pan_x=0, pan_y=0)
        review_state = await page.evaluate("window.filmStudioReviewState()")
        if review_state["tool"]:
            await page.locator(
                f'[data-review-tool="{review_state["tool"]}"]').click()
        await page.wait_for_function(
            "() => window.filmStudioReviewState().tool === ''")
        assert await page.evaluate("window.filmStudioReviewState().draft") is None
        pre_pan_snapshot = await _review_view_snapshot(runtime)
        viewport_box = await runtime.locator("#viewport").bounding_box()
        assert viewport_box
        await page.mouse.move(viewport_box["x"] + viewport_box["width"] / 2,
                              viewport_box["y"] + viewport_box["height"] / 2)
        await page.mouse.down()
        await page.mouse.move(viewport_box["x"] + viewport_box["width"] / 2 + 24,
                              viewport_box["y"] + viewport_box["height"] / 2 + 16, steps=4)
        await page.mouse.up()
        panned_state = await _wait_review_view_geometry(
            runtime, zoom=1, pan_x=24, pan_y=16, overlay_parent_stage=True)
        snapshot = await _review_view_snapshot(runtime)
        assert snapshot["rectCount"] == 1, snapshot
        assert snapshot["ctmFraction"], snapshot
        pre_matrix = _matrix_translation(
            pre_pan_snapshot["stageStyle"]["transform"])
        post_matrix = _matrix_translation(snapshot["stageStyle"]["transform"])
        rendered_delta = (post_matrix[0] - pre_matrix[0],
                          post_matrix[1] - pre_matrix[1])
        assert abs(rendered_delta[0] - 24) <= 1.0, (
            rendered_delta, pre_matrix, post_matrix, snapshot)
        assert abs(rendered_delta[1] - 16) <= 1.0, (
            rendered_delta, pre_matrix, post_matrix, snapshot)
        for index in range(4):
            assert abs(snapshot["svg"][index] - snapshot["stage"][index]) <= 0.5, snapshot
        rect_items = [item for item in review_state["items"]
                      if (item.get("geometry") or {}).get("kind") == "rect"]
        assert len(rect_items) == 1, review_state
        assert snapshot["rectIds"] == [rect_items[0]["id"]], snapshot
        panned_fraction = (snapshot["bboxFraction"][0], snapshot["bboxFraction"][1])
        assert abs(panned_fraction[0] - baseline_fraction[0]) < 0.02, snapshot
        assert abs(panned_fraction[1] - baseline_fraction[1]) < 0.02, snapshot
        assert snapshot["svgParentId"] == "stage" and snapshot["svgConnected"], snapshot
        assert abs(snapshot["ctmFraction"][0] - baseline_fraction[0]) < 0.02, snapshot
        assert abs(snapshot["ctmFraction"][1] - baseline_fraction[1]) < 0.02, snapshot
        assert abs(snapshot["bboxFraction"][0] - snapshot["ctmFraction"][0]) < 0.001, snapshot
        assert abs(snapshot["bboxFraction"][1] - snapshot["ctmFraction"][1]) < 0.001, snapshot

        await page.locator('[data-film-action="monitor-fullscreen"]').click()
        await page.wait_for_function(
            "() => !!document.fullscreenElement", timeout=5000)
        fullscreen_state = await _wait_review_view_geometry(
            runtime, zoom=1, viewport_changed_from=panned_state["viewport"])
        fullscreen_fraction = await _review_shape_fraction(runtime)
        assert abs(fullscreen_fraction[0] - baseline_fraction[0]) < 0.02
        assert abs(fullscreen_fraction[1] - baseline_fraction[1]) < 0.02
        await page.evaluate("document.exitFullscreen()")
        await page.wait_for_function(
            "() => !document.fullscreenElement", timeout=5000)
        await _wait_review_view_geometry(
            runtime, zoom=1, viewport_changed_from=fullscreen_state["viewport"])

        await _switch_project_async(page, "review-b")
        await page.wait_for_function(
            "() => window.filmStudioReviewState().projectId === 'review-b'")
        await page.wait_for_function(
            "() => window.filmStudioReviewState().items.length === 0")
        runtime = _runtime_frame(page)
        await runtime.locator("#fs-review-overlay").wait_for(
            state="attached", timeout=15000)
        assert await runtime.locator("#fs-review-overlay rect").count() == 0

        await _switch_project_async(page, "review-a")
        await page.wait_for_function(
            "() => window.filmStudioReviewState().projectId === 'review-a'")
        await page.wait_for_function(
            "() => window.filmStudioReviewState().items.length === 2")
        runtime = _runtime_frame(page)
        await runtime.locator("#fs-review-overlay").wait_for(
            state="attached", timeout=15000)
        assert await runtime.locator("#fs-review-overlay rect").count() == 1
        assert _film_bytes(project) == film_before

        changed = fd.edit_project_film(
            "review-a", revision,
            [{"op": "set", "clip": "i1", "field": "at", "value": "0.5"}],
            require_base=True, source="w2-review-browser-test",
        )
        assert changed.get("ok") is True
        film_after_edit = _film_bytes(project)
        assert film_after_edit != film_before
        await page.evaluate("window.filmStudioLoad(true)")
        await page.wait_for_function(
            "(rev) => window.filmStudioReviewState().revision === rev",
            arg=changed["rev"])
        await page.wait_for_function(
            "() => window.filmStudioReviewState().items.length === 2")
        runtime = _runtime_frame(page)
        await runtime.locator("#fs-review-overlay").wait_for(
            state="attached", timeout=15000)
        assert await runtime.locator("#fs-review-overlay rect").count() == 0
        history_list = await page.locator("#fs-review-list").inner_text()
        assert "历史评论" in history_list
        assert "历史" in history_list

        stale_status, stale_payload = _post_review_item(
            port, "review-a", revision,
            {"id": "stale-item", "type": "annotation", "film_revision": revision,
             "time": 0, "geometry": {"kind": "point", "x": 0.5, "y": 0.5}},
        )
        assert stale_status == 409
        assert stale_payload["code"] == "REVISION_CONFLICT"
        unchanged = _get_review_state(port, "review-a")
        assert len(unchanged["state"]["items"]) == 2

        mismatch_status, mismatch_payload = _post_review_item(
            port, "review-a", changed["rev"],
            {"id": "mismatch-item", "type": "annotation", "film_revision": revision,
             "time": 0, "geometry": {"kind": "point", "x": 0.4, "y": 0.4}},
        )
        assert mismatch_status == 422
        assert mismatch_payload["code"] == "ITEM_REVISION_MISMATCH"
        assert len(_get_review_state(port, "review-a")["state"]["items"]) == 2

        saved_status, saved_payload = _post_review_item(
            port, "review-a", changed["rev"],
            {"id": "current-item", "type": "annotation",
             "film_revision": changed["rev"], "time": 0.5,
             "geometry": {"kind": "point", "x": 0.25, "y": 0.75}},
        )
        assert saved_status == 200
        assert len(saved_payload["items"]) == 3
        assert _film_bytes(project) == film_after_edit

    _run_async_studio(tmp_path, monkeypatch, films, scenario)


def test_review_ui_freehand_over_limit_is_simplified_and_saved(tmp_path, monkeypatch):
    async def scenario(page, storage, port):
        revision = fd.read_project_film("review-a")["rev"]
        await _open_studio_async(page, port, "review-a")
        runtime = _runtime_frame(page)
        overlay = runtime.locator("#fs-review-overlay")
        await overlay.wait_for(state="attached", timeout=15000)
        await page.locator('[data-review-tool="freehand"]').click()
        await runtime.evaluate("""() => {
          const svg=document.querySelector('#fs-review-overlay');
          const rect=svg.getBoundingClientRect();
          const fire=(type,x,y)=>svg.dispatchEvent(new PointerEvent(type,{
            bubbles:true,cancelable:true,clientX:rect.left+x*rect.width,
            clientY:rect.top+y*rect.height,pointerId:1,pointerType:'mouse',
            button:0,buttons:type==='pointerup'?0:1}));
          fire('pointerdown',0.1,0.5);
          for(let i=0;i<1200;i++){
            fire('pointermove',0.1+0.8*i/1199,(i%2===0)?0.2:0.8);
          }
          fire('pointerup',0.9,0.5);
        }""")
        await page.locator("#fs-review-save").click()
        await page.wait_for_function(
            "() => window.filmStudioReviewState().items.length === 1")
        state = await page.evaluate("window.filmStudioReviewState()")
        item = state["items"][0]
        assert item["film_revision"] == revision
        assert item["clip_id"] == "i1"
        points = item["geometry"]["points"]
        assert len(points) == 1000
        assert points[0] == [0.1, 0.5]
        assert points[-1] == [0.9, 0.8]
        persisted = _get_review_state(port, "review-a")
        assert len(persisted["state"]["items"][0]["geometry"]["points"]) == 1000

    _run_async_studio(tmp_path, monkeypatch, {"review-a": FILM_IMAGE}, scenario)


def test_review_ui_rejects_mismatched_get_revision(tmp_path, monkeypatch):
    async def scenario(page, storage, port):
        old_revision = fd.read_project_film("review-a")["rev"]
        await _open_studio_async(page, port, "review-a")
        runtime = _runtime_frame(page)
        await runtime.locator("#fs-review-overlay").wait_for(
            state="attached", timeout=15000)
        await page.wait_for_function(
            "(rev) => window.filmStudioReviewState().loadedRevision === rev",
            arg=old_revision)
        calls = {"count": 0}

        async def handler(route):
            calls["count"] += 1
            if calls["count"] == 1:
                await route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({
                        "ok": True,
                        "project_id": "review-a",
                        "revision": old_revision,
                        "state": {
                            "schema": "video-director-review-state/1",
                            "items": [{
                                "id": "stale-render",
                                "type": "comment",
                                "film_revision": old_revision,
                                "time": 1,
                                "time_range": [1, 2],
                                "text": "STALE-RENDER",
                            }],
                        },
                    }))
            else:
                await route.continue_()

        # Install the route before the edit so any load triggered by the edit
        # (including the external watcher) is counted; otherwise a GET issued
        # before installation can win the generation race and calls stays 1.
        await page.route("**/api/editor/film/review-state*", handler)
        changed = fd.edit_project_film(
            "review-a", old_revision,
            [{"op": "set", "clip": "i1", "field": "at", "value": "0.5"}],
            require_base=True, source="w2-review-guard-test",
        )
        assert changed.get("ok") is True
        await page.evaluate("window.filmStudioLoad(true)")
        # filmStudioLoad clears review state and exposes the new film revision
        # immediately; wait for the successful review GET to be processed.
        await page.wait_for_function(
            "(rev) => { const s=window.filmStudioReviewState(); "
            "return s.revision === rev && s.loadedRevision === rev && s.error === ''; }",
            arg=changed["rev"])
        assert calls["count"] >= 2, await page.evaluate(
            "window.filmStudioReviewState()")
        state = await page.evaluate("window.filmStudioReviewState()")
        assert all(item.get("text") != "STALE-RENDER" for item in state["items"])
        assert "STALE-RENDER" not in await page.locator("#fs-review-list").inner_text()
        assert await runtime.locator("#fs-review-overlay rect").count() == 0
        await page.unroute("**/api/editor/film/review-state*")

    _run_async_studio(tmp_path, monkeypatch, {"review-a": FILM_IMAGE}, scenario)


def _film_with_fps(fps: int, film: str = FILM_IMAGE) -> str:
    return film.replace(
        '<meta charset="utf-8">',
        f'<meta charset="utf-8"><meta name="film-fps" content="{fps}">',
        1,
    )


def _fmt_time(seconds: float) -> str:
    minutes = int(seconds // 60)
    remain = seconds - minutes * 60
    return f"{minutes:02d}:{remain:06.3f}"


async def _wait_studio_film(page, project_id: str, fps: int) -> None:
    await page.wait_for_function(
        """({pid, fps}) => {
          const s = window.filmStudioStore?.getSnapshot?.();
          return !!s && s.projectId === pid && !!s.film && s.film.exists === true &&
            s.film.fps === fps && !!s.revision && s.revision === s.film.rev &&
            Number(s.duration) >= 4;
        }""",
        arg={"pid": project_id, "fps": fps},
        timeout=15000,
    )


async def _switch_film_project(page, project_id: str, fps: int) -> None:
    await page.evaluate("""(pid) => {
      const select = document.querySelector('#editor-project');
      if (![...select.options].find(item => item.value === pid)) {
        select.add(new Option(pid, pid));
      }
      select.value = pid;
    }""", project_id)
    await page.evaluate("window.filmStudioLoad(true)")
    await _wait_studio_film(page, project_id, fps)
    await page.evaluate("window.filmStudioSeek(0)")
    await page.wait_for_function(
        "() => document.querySelector('#fs-monitor-time')?.textContent === '00:00.000'"
    )


async def _frame_position_state(page) -> dict:
    return await page.evaluate("""() => {
      const s = window.filmStudioStore.getSnapshot();
      return {
        playhead: Number(s.playhead),
        playing: s.playing === true,
        duration: Number(s.duration),
        revision: s.revision,
        monitor: document.querySelector('#fs-monitor-time')?.textContent || '',
        label: document.querySelector('#fs-playhead-value')?.textContent || '',
        slider: Number(document.querySelector('#fs-playhead')?.value),
        sliderStep: document.querySelector('#fs-playhead')?.getAttribute('step') || '',
        sliderMax: Number(document.querySelector('#fs-playhead')?.getAttribute('max')),
      };
    }""")


async def _wait_frame_position(page, fps: int, frame: int) -> dict:
    expected_time = frame / fps
    expected_text = _fmt_time(expected_time)
    await page.wait_for_function(
        """({fps, frame, text}) => {
          const s = window.filmStudioStore?.getSnapshot?.();
          if (!s) return false;
          const monitor = document.querySelector('#fs-monitor-time');
          const label = document.querySelector('#fs-playhead-value');
          const slider = document.querySelector('#fs-playhead');
          return Math.abs(Number(s.playhead) * fps - frame) < 1e-6 &&
            monitor?.textContent === text &&
            label?.textContent === text &&
            !!slider && Math.abs(Number(slider.value) - frame / fps) < 1e-6;
        }""",
        arg={"fps": fps, "frame": frame, "text": expected_text},
        timeout=5000,
    )
    state = await _frame_position_state(page)
    assert abs(state["playhead"] * fps - frame) < 1e-6, state
    assert state["monitor"] == expected_text, state
    assert state["label"] == expected_text, state
    assert abs(state["slider"] - expected_time) < 1e-6, state
    assert abs(float(state["sliderStep"]) - 1 / fps) < 1e-12, state
    return state


def test_program_monitor_frame_step_uses_document_fps_24_25_30_60(tmp_path, monkeypatch):
    rates = (24, 25, 30, 60)
    films = {f"fps-{fps}": _film_with_fps(fps) for fps in rates}

    async def scenario(page, storage, port):
        await _open_studio_async(page, port, "fps-24")
        for fps in rates:
            project_id = f"fps-{fps}"
            if fps == 24:
                await _wait_studio_film(page, project_id, fps)
                await page.evaluate("window.filmStudioSeek(0)")
            else:
                await _switch_film_project(page, project_id, fps)
            project = storage / project_id
            before_bytes = _film_bytes(project)
            before_rev = fd.read_project_film(project_id)["rev"]
            await _wait_frame_position(page, fps, 0)
            next_button = page.locator('[data-film-action="frame-next"]:visible')
            prev_button = page.locator('[data-film-action="frame-prev"]:visible')
            await next_button.wait_for(state="visible", timeout=5000)
            await prev_button.wait_for(state="visible", timeout=5000)

            await next_button.click()
            await _wait_frame_position(page, fps, 1)
            await next_button.click()
            await _wait_frame_position(page, fps, 2)
            await prev_button.click()
            await _wait_frame_position(page, fps, 1)
            await prev_button.click()
            await _wait_frame_position(page, fps, 0)

            await page.keyboard.press("ArrowRight")
            await _wait_frame_position(page, fps, 1)
            await page.keyboard.press("ArrowRight")
            await _wait_frame_position(page, fps, 2)
            await page.keyboard.press("ArrowLeft")
            await _wait_frame_position(page, fps, 1)
            await page.keyboard.press("Shift+ArrowRight")
            await _wait_frame_position(page, fps, 11)
            await page.keyboard.press("Shift+ArrowLeft")
            state = await _wait_frame_position(page, fps, 1)
            assert state["sliderMax"] >= 3.999, state
            assert state["revision"] == before_rev, state
            assert _film_bytes(project) == before_bytes
            assert fd.read_project_film(project_id)["rev"] == before_rev

    _run_async_studio(tmp_path, monkeypatch, films, scenario)


def test_program_monitor_timecode_seek_validates_format_range_and_revision(
        tmp_path, monkeypatch):
    films = {"tc-24": _film_with_fps(24), "tc-30": _film_with_fps(30)}

    async def scenario(page, storage, port):
        writes: list[str] = []

        def record_write(request):
            if request.method == "POST" and (
                    "/api/editor/film/edit" in request.url or
                    "/api/editor/film/apply-proposal" in request.url):
                writes.append(request.url)

        page.on("request", record_write)
        await _open_studio_async(page, port, "tc-24")
        await _wait_studio_film(page, "tc-24", 24)
        await page.evaluate("window.filmStudioSeek(0)")
        bytes_24 = _film_bytes(storage / "tc-24")
        rev_24 = fd.read_project_film("tc-24")["rev"]

        async def submit_timecode(text: str, *, enter: bool = True) -> None:
            field = page.locator("#fs-timecode-input")
            await field.fill(text)
            if enter:
                await field.press("Enter")
            else:
                await page.locator('[data-film-action="timecode-seek"]').click()

        async def expect_time(value: float) -> None:
            text = _fmt_time(value)
            await page.wait_for_function(
                """({time, text}) => {
                  const s = window.filmStudioStore?.getSnapshot?.();
                  return Math.abs(Number(s?.playhead) - time) < 1e-6 &&
                    document.querySelector('#fs-monitor-time')?.textContent === text &&
                    document.querySelector('#fs-playhead-value')?.textContent === text;
                }""",
                arg={"time": value, "text": text},
                timeout=5000,
            )
            assert await page.locator("#fs-monitor-time").text_content() == text
            assert await page.locator("#fs-playhead-value").text_content() == text
            assert await page.locator("#fs-timecode-error").text_content() == ""
            assert await page.locator("#fs-timecode-input").get_attribute(
                "aria-invalid") == "false"

        async def expect_rejected(part: str, expected_time: float) -> None:
            await page.wait_for_function(
                """(part) => {
                  const inline = document.querySelector('#fs-timecode-error')?.textContent || '';
                  const banner = document.querySelector('#film-studio-alert-text')?.textContent || '';
                  return inline.includes(part) && banner.includes(part) &&
                    document.querySelector('#fs-timecode-input')?.getAttribute('aria-invalid') === 'true';
                }""",
                arg=part,
                timeout=5000,
            )
            playhead = await page.evaluate(
                "() => Number(window.filmStudioStore.getSnapshot().playhead)")
            assert abs(playhead - expected_time) < 1e-6, (part, playhead, expected_time)
            assert await page.locator("#fs-monitor-time").text_content() == _fmt_time(expected_time)
            assert await page.locator("#fs-playhead-value").text_content() == _fmt_time(expected_time)
            feedback = await page.locator("#fs-timecode-error").text_content()
            banner = await page.locator("#film-studio-alert-text").text_content()
            assert part in feedback and part in banner, (feedback, banner)

        await submit_timecode("00:02.500")
        await expect_time(2.5)
        assert await page.locator("#fs-timecode-input").input_value() == "00:02.500"

        await submit_timecode("00:01:06", enter=False)
        await expect_time(1.25)
        assert await page.locator("#fs-timecode-input").input_value() == "00:01.250"

        await submit_timecode("1.25")
        await expect_rejected("格式无效", 1.25)
        await submit_timecode("00:60.000")
        await expect_rejected("格式无效", 1.25)
        await submit_timecode("00:00:24")
        await expect_rejected("帧号超出", 1.25)
        assert "24 FPS" in await page.locator("#fs-timecode-error").text_content()
        await submit_timecode("00:04.000")
        await expect_rejected("超出有效范围", 1.25)
        await submit_timecode("00:05.000")
        await expect_rejected("超出有效范围", 1.25)

        await submit_timecode("00:00:12")
        await expect_time(0.5)
        assert await page.locator("#fs-timecode-input").input_value() == "00:00.500"

        await page.evaluate(
            "window.filmStudioStore.setField('pendingExternalRevision', 'stale-revision-probe')")
        await submit_timecode("00:01.000")
        await expect_rejected("revision 已过期", 0.5)
        await page.evaluate("window.filmStudioStore.setField('pendingExternalRevision', '')")
        await submit_timecode("00:01.000")
        await expect_time(1.0)

        assert _film_bytes(storage / "tc-24") == bytes_24
        assert fd.read_project_film("tc-24")["rev"] == rev_24

        await _switch_film_project(page, "tc-30", 30)
        bytes_30 = _film_bytes(storage / "tc-30")
        rev_30 = fd.read_project_film("tc-30")["rev"]
        await submit_timecode("00:00:24")
        await expect_time(0.8)
        assert await page.locator("#fs-timecode-input").input_value() == "00:00.800"
        await submit_timecode("00:00:30")
        await expect_rejected("帧号超出", 0.8)
        assert "30 FPS" in await page.locator("#fs-timecode-error").text_content()
        assert _film_bytes(storage / "tc-30") == bytes_30
        assert fd.read_project_film("tc-30")["rev"] == rev_30
        assert writes == [], writes

    _run_async_studio(tmp_path, monkeypatch, films, scenario)


def test_fullscreen_program_monitor_controls_play_pause_step_and_seek(
        tmp_path, monkeypatch):
    films = {"fs-full": _film_with_fps(25)}

    async def scenario(page, storage, port):
        writes: list[str] = []

        def record_write(request):
            if request.method == "POST" and (
                    "/api/editor/film/edit" in request.url or
                    "/api/editor/film/apply-proposal" in request.url):
                writes.append(request.url)

        page.on("request", record_write)
        await _open_studio_async(page, port, "fs-full")
        await _wait_studio_film(page, "fs-full", 25)
        await page.evaluate("window.filmStudioSeek(0)")
        await _wait_frame_position(page, 25, 0)
        project = storage / "fs-full"
        before_bytes = _film_bytes(project)
        before_rev = fd.read_project_film("fs-full")["rev"]
        runtime = _runtime_frame(page)
        await runtime.evaluate("""() => {
          window.__parentMessages = [];
          window.addEventListener('message', (event) => {
            if (event.source === parent) window.__parentMessages.push(event.data || {});
          });
        }""")

        async def wait_runtime_message(message_type: str, time: float | None = None) -> None:
            predicate = """({type, time}) => (window.__parentMessages || []).some((message) =>
              message && message.type === type &&
              (time === null || Math.abs(Number(message.time) - time) < 1e-6))"""
            await runtime.wait_for_function(
                predicate, arg={"type": message_type, "time": time}, timeout=5000)

        await page.locator('[data-film-action="monitor-fullscreen"]').click()
        await page.wait_for_function("() => !!document.fullscreenElement", timeout=5000)
        assert await page.evaluate(
            "() => document.fullscreenElement?.classList.contains('fs-monitor-pane')")
        assert (await page.locator(
            '[data-film-action="monitor-fullscreen"]').inner_text()).strip() == "退出全屏"

        next_button = page.locator('[data-film-action="frame-next"]:visible')
        prev_button = page.locator('[data-film-action="frame-prev"]:visible')
        await next_button.click()
        await _wait_frame_position(page, 25, 1)
        await next_button.click()
        await _wait_frame_position(page, 25, 2)
        await prev_button.click()
        state = await _wait_frame_position(page, 25, 1)
        assert abs(float(state["sliderStep"]) - 1 / 25) < 1e-12
        assert await page.evaluate("() => !!document.fullscreenElement")

        await page.evaluate("() => document.activeElement?.blur?.()")
        await page.keyboard.press("ArrowRight")
        await _wait_frame_position(page, 25, 2)
        assert await page.evaluate("() => !!document.fullscreenElement")

        play_button = page.locator('[data-film-action="play-toggle"]:visible')
        await play_button.click()
        await page.wait_for_function("""() => {
          const state = window.filmStudioStore.getSnapshot();
          const button = document.querySelector('#fs-play-toggle');
          return state.playing === true && button?.getAttribute('aria-pressed') === 'true' &&
            button?.textContent.trim() === '暂停';
        }""", timeout=5000)
        await wait_runtime_message("film-runtime:play")
        assert await page.evaluate(
            "() => document.fullscreenElement?.classList.contains('fs-monitor-pane')")

        await play_button.click()
        await page.wait_for_function("""() => {
          const state = window.filmStudioStore.getSnapshot();
          const button = document.querySelector('#fs-play-toggle');
          return state.playing === false && button?.getAttribute('aria-pressed') === 'false' &&
            button?.textContent.trim() === '播放';
        }""", timeout=5000)
        await wait_runtime_message("film-runtime:pause")

        await play_button.click()
        await page.wait_for_function(
            "() => window.filmStudioStore.getSnapshot().playing === true", timeout=5000)
        field = page.locator("#fs-timecode-input")
        await field.fill("00:01.000")
        await field.press("Enter")
        await page.wait_for_function("""() => {
          const state = window.filmStudioStore.getSnapshot();
          return state.playing === false && Math.abs(Number(state.playhead) - 1) < 1e-6 &&
            document.querySelector('#fs-monitor-time')?.textContent === '00:01.000' &&
            document.querySelector('#fs-playhead-value')?.textContent === '00:01.000';
        }""", timeout=5000)
        await wait_runtime_message("film-runtime:seek-pause", 1.0)
        assert await page.evaluate("() => !!document.fullscreenElement")

        await field.fill("00:09.000")
        await field.press("Enter")
        await page.wait_for_function(
            "() => (document.querySelector('#fs-timecode-error')?.textContent || '').includes('超出有效范围')",
            timeout=5000)
        assert await page.evaluate(
            "() => Number(window.filmStudioStore.getSnapshot().playhead)") == 1.0
        assert await page.locator("#fs-monitor-time").text_content() == "00:01.000"
        await page.wait_for_timeout(50)
        seek_messages = await runtime.evaluate(
            "() => (window.__parentMessages || []).filter(m => m && m.type === 'film-runtime:seek' && Math.abs(Number(m.time) - 9) < 1e-6).length")
        assert seek_messages == 0

        await page.evaluate("() => document.activeElement?.blur?.()")
        await page.keyboard.press("ArrowLeft")
        await _wait_frame_position(page, 25, 24)
        await wait_runtime_message("film-runtime:seek", 0.96)

        await field.fill("00:02:05")
        await field.press("Enter")
        await _wait_frame_position(page, 25, 55)
        await wait_runtime_message("film-runtime:seek", 2.2)

        await page.locator('[data-film-action="monitor-fullscreen"]').click()
        await page.wait_for_function("() => !document.fullscreenElement", timeout=5000)
        assert (await page.locator(
            '[data-film-action="monitor-fullscreen"]').inner_text()).strip() == "全屏"
        assert _film_bytes(project) == before_bytes
        assert fd.read_project_film("fs-full")["rev"] == before_rev
        assert writes == [], writes

    _run_async_studio(tmp_path, monkeypatch, films, scenario)


def test_static_fallback_frame_step_and_timecode_use_document_fps(tmp_path, monkeypatch):
    films = {"static-fps": _film_with_fps(24)}

    async def scenario(page, storage, port):
        await page.route("**/static/js/film-studio-react.js", lambda route: route.abort())
        await _open_studio_async(page, port, "static-fps")
        await page.wait_for_function("""() => {
          const slider = document.querySelector('#fs-static-scrub-row #fs-playhead');
          const row = document.querySelector('#fs-static-scrub-row');
          return !!slider && !!row && row.style.display !== 'none' &&
            document.querySelector('#fs-monitor-time')?.textContent === '00:00.000' &&
            document.querySelector('#fs-playhead-value')?.textContent === '00:00.000';
        }""", timeout=15000)

        async def expect_static_time(value: float) -> None:
            text = _fmt_time(value)
            await page.wait_for_function("""({value, text}) => {
              const slider = document.querySelector('#fs-static-scrub-row #fs-playhead');
              return !!slider && Math.abs(Number(slider.value) - value) < 1e-6 &&
                document.querySelector('#fs-monitor-time')?.textContent === text &&
                document.querySelector('#fs-playhead-value')?.textContent === text;
            }""", arg={"value": value, "text": text}, timeout=5000)

        next_button = page.locator('#fs-static-scrub-row [data-film-action="frame-next"]')
        prev_button = page.locator('#fs-static-scrub-row [data-film-action="frame-prev"]')
        await next_button.click()
        await expect_static_time(1 / 24)
        assert abs(float(await page.locator(
            "#fs-static-scrub-row #fs-playhead").get_attribute("step")) - 1 / 24) < 1e-12
        await prev_button.click()
        await expect_static_time(0)
        await page.keyboard.press("ArrowRight")
        await expect_static_time(1 / 24)

        field = page.locator("#fs-timecode-input")
        await field.fill("00:01:06")
        await field.press("Enter")
        await expect_static_time(1.25)
        await field.fill("abc")
        await field.press("Enter")
        await page.wait_for_function(
            "() => (document.querySelector('#fs-timecode-error')?.textContent || '').includes('格式无效')",
            timeout=5000)
        await expect_static_time(1.25)

        play_button = page.locator("#fs-static-scrub-row #fs-play-toggle")
        await play_button.click()
        await page.wait_for_function("""() => {
          const button = document.querySelector('#fs-static-scrub-row #fs-play-toggle');
          return window.filmStudioPlaying === true && button?.textContent.trim() === '暂停';
        }""", timeout=5000)
        await play_button.click()
        await page.wait_for_function("""() => {
          const button = document.querySelector('#fs-static-scrub-row #fs-play-toggle');
          return window.filmStudioPlaying === false && button?.textContent.trim() === '播放';
        }""", timeout=5000)

    _run_async_studio(tmp_path, monkeypatch, films, scenario)


def test_review_ui_ai_command_uses_selected_annotation_evidence(tmp_path, monkeypatch):
    async def scenario(page, storage, port):
        project = storage / "review-a"
        film_before = _film_bytes(project)
        revision = fd.read_project_film("review-a")["rev"]
        await _open_studio_async(page, port, "review-a")
        runtime = _runtime_frame(page)
        overlay = runtime.locator("#fs-review-overlay")
        await overlay.wait_for(state="attached", timeout=15000)
        await _draw_annotation(page, overlay, "rect", (0.25, 0.25), (0.55, 0.6), 1, runtime=runtime)
        state = await page.evaluate("window.filmStudioReviewState()")
        item = state["items"][0]
        assert item["type"] == "annotation"
        assert item["film_revision"] == revision
        assert item["screenshot"]["sha256"]
        assert item["resource_snapshot"]

        await page.locator(f'[data-review-ai="{item["id"]}"]').click()
        await page.wait_for_function(
            "(id) => window.filmStudioReviewState().aiReviewItemId === id",
            arg=item["id"])

        # Project switch clears the selected AI evidence.
        await _switch_project_async(page, "review-b")
        await page.wait_for_function(
            "() => window.filmStudioReviewState().projectId === 'review-b'")
        assert await page.evaluate(
            "window.filmStudioReviewState().aiReviewItemId") == ""
        await _switch_project_async(page, "review-a")
        await page.wait_for_function(
            "() => window.filmStudioReviewState().projectId === 'review-a'")
        await page.wait_for_function(
            "() => window.filmStudioReviewState().items.length === 1")
        await page.locator(f'[data-review-ai="{item["id"]}"]').click()
        await page.wait_for_function(
            "(id) => window.filmStudioReviewState().aiReviewItemId === id",
            arg=item["id"])

        captured = {}

        async def capture_command(route):
            captured["body"] = route.request.post_data_json
            await route.fulfill(
                status=422,
                content_type="application/json",
                body=json.dumps({
                    "ok": False,
                    "code": "TEST_REQUEST_CAPTURED",
                    "error": "request captured by browser regression",
                }),
            )

        await page.route("**/api/editor/film/command", capture_command)
        await page.evaluate(
            "window.filmStudioAsk('根据选中的画面标注调整当前片段', false)")
        assert captured["body"]["review_item_id"] == item["id"]
        assert captured["body"]["selected_clip_id"] == item["clip_id"]
        assert captured["body"]["base"] == revision
        assert _film_bytes(project) == film_before

        await page.locator(f'[data-review-ai="{item["id"]}"]').click()
        await page.wait_for_function(
            "() => window.filmStudioReviewState().aiReviewItemId === ''")
        captured.clear()
        await page.evaluate("window.filmStudioAsk('执行普通文本修改', false)")
        assert "review_item_id" not in captured["body"]
        # Studio auto-selects the first visual clip; legacy requests preserve that selection.
        assert captured["body"]["selected_clip_id"] == "i1"
        assert _film_bytes(project) == film_before
        await page.unroute("**/api/editor/film/command")

        # Revision change clears the selected AI evidence.
        await page.locator(f'[data-review-ai="{item["id"]}"]').click()
        await page.wait_for_function(
            "(id) => window.filmStudioReviewState().aiReviewItemId === id",
            arg=item["id"])
        changed = fd.edit_project_film(
            "review-a", revision,
            [{"op": "set", "clip": "i1", "field": "at", "value": "0.5"}],
            require_base=True, source="w2-review-evidence-browser-test",
        )
        assert changed.get("ok") is True
        await page.evaluate("window.filmStudioLoad(true)")
        await page.wait_for_function(
            "(rev) => window.filmStudioReviewState().revision === rev",
            arg=changed["rev"])
        await page.wait_for_function(
            "() => window.filmStudioReviewState().aiReviewItemId === ''")
        assert _film_bytes(project) != film_before

    _run_async_studio(tmp_path, monkeypatch,
                       {"review-a": FILM_IMAGE, "review-b": FILM_IMAGE}, scenario)


@pytest.mark.parametrize("viewport", [
    {"width": 1440, "height": 1000},
    {"width": 1100, "height": 820},
])
def test_review_ui_monitor_stage_keeps_usable_height_after_review_growth(
        tmp_path, monkeypatch, viewport):
    async def scenario(page, storage, port):
        await _open_studio_async(page, port, "review-a")
        runtime = _runtime_frame(page)
        overlay = runtime.locator("#fs-review-overlay")
        await overlay.wait_for(state="attached", timeout=15000)
        await _draw_annotation(
            page, overlay, "rect", (0.25, 0.25), (0.55, 0.6), 1, runtime=runtime)
        await page.evaluate("window.filmStudioSeek(1)")
        await page.locator("#fs-review-range-start").click()
        await page.evaluate("window.filmStudioSeek(2)")
        await page.locator("#fs-review-range-end").click()
        await page.locator("#fs-review-text").fill("布局回归")
        await page.locator('[data-review-add="comment"]').click()
        await page.wait_for_function(
            "() => window.filmStudioReviewState().items.length === 2")
        geometry = await _wait_review_draw_geometry_or_fail(runtime)
        for key in ("outerFrame", "viewport", "stage"):
            assert geometry[key][2] > 0 and geometry[key][3] >= 120, (
                key, geometry)
        layout = await page.evaluate("""() => {
          const rect = (selector) => {
            const el = document.querySelector(selector);
            if (!el) return null;
            const box = el.getBoundingClientRect();
            return [box.x, box.y, box.width, box.height];
          };
          return {
            assets: rect('.fs-assets-pane'),
            inspector: rect('.fs-inspector-pane'),
            timeline: rect('.fs-timeline-pane'),
          };
        }""")
        for name in ("assets", "inspector", "timeline"):
            box = layout[name]
            assert box and box[2] > 0 and box[3] > 0, (name, layout, geometry)
        fraction = await _review_shape_fraction(runtime)
        assert abs(fraction[0] - 0.4) < 0.03, (fraction, geometry)
        assert abs(fraction[1] - 0.425) < 0.03, (fraction, geometry)

    _run_async_studio(tmp_path, monkeypatch, {"review-a": FILM_IMAGE}, scenario,
                      viewport=viewport)
