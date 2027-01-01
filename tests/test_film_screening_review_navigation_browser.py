"""Real Chromium contract for Screening review-item navigation in the Studio UI."""
from __future__ import annotations

import asyncio
import importlib
import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen

from PIL import Image
from playwright.async_api import async_playwright

from video_director import film_document as fd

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

FILM_IMAGE = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#111}</style></head>
<body>
<section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,4" at="0"
 style="left:0px;top:0px;width:160px;height:90px">
</section>
</body></html>'''


def _film_bytes(project: Path) -> bytes:
    return (project / "film.html").read_bytes()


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
    """Wait until the runtime stage, overlay and frame are stable before drawing."""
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
    return state


async def _draw_annotation(page, overlay, tool: str, start, end, expected_count: int,
                           runtime=None) -> None:
    active_tool = await page.evaluate("window.filmStudioReviewState().tool")
    if active_tool != tool:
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


async def _wait_nav_buttons(page, expected: int) -> None:
    await page.wait_for_function("""(count) => {
      const rows = Array.from(document.querySelectorAll('#fs-review-list .fs-review-entry[data-review-id]'));
      return rows.length === count && rows.every((row) =>
        row.querySelectorAll('[data-review-locate]').length === 1 &&
        row.hasAttribute('data-review-time') &&
        row.hasAttribute('data-review-clip') &&
        row.hasAttribute('data-review-revision') &&
        row.hasAttribute('data-review-current'));
    }""", arg=expected)


async def _list_entries(page) -> list[dict]:
    return await page.evaluate("""() => Array.from(
      document.querySelectorAll('#fs-review-list .fs-review-entry[data-review-id]')
    ).map((row) => {
      const button = row.querySelector('[data-review-locate]');
      const ai = row.querySelector('[data-review-ai]');
      return {
        id: row.getAttribute('data-review-id'),
        time: row.getAttribute('data-review-time'),
        clip: row.getAttribute('data-review-clip'),
        revision: row.getAttribute('data-review-revision'),
        current: row.getAttribute('data-review-current'),
        ariaCurrent: row.getAttribute('aria-current'),
        locateCount: row.querySelectorAll('[data-review-locate]').length,
        aiCount: row.querySelectorAll('[data-review-ai]').length,
        button: button ? {
          tag: button.tagName,
          type: button.getAttribute('type'),
          ariaLabel: button.getAttribute('aria-label'),
          title: button.title,
          text: button.textContent,
        } : null,
        ai: ai ? {text: ai.textContent, disabled: ai.disabled} : null,
      };
    })""")


async def _wait_active(page, item_id: str, *, active: bool = True) -> None:
    await page.wait_for_function("""([id, on]) => {
      const rows = Array.from(document.querySelectorAll('#fs-review-list .fs-review-entry[data-review-id]'));
      const marked = rows.filter((row) => row.getAttribute('aria-current') === 'true');
      if (!on) return marked.length === 0;
      return marked.length === 1 &&
        marked[0].getAttribute('data-review-id') === id &&
        !!marked[0].querySelector('[data-review-locate]');
    }""", arg=[item_id, active])


async def _click_locate(page, item_id: str) -> None:
    await page.locator(
        f'#fs-review-list .fs-review-entry[data-review-id="{item_id}"] [data-review-locate]'
    ).click()


async def _store_state(page) -> dict:
    return await page.evaluate("""() => {
      const s = window.filmStudioStore.getSnapshot();
      return {
        projectId: s.projectId,
        revision: s.revision,
        selectedId: s.selectedId,
        playhead: s.playhead,
        duration: s.duration,
      };
    }""")


def _track_writes(page) -> list[tuple[str, str]]:
    writes: list[tuple[str, str]] = []

    def on_request(request):
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and \
                "/api/editor/film/" in request.url:
            writes.append((request.method, request.url))

    page.on("request", on_request)
    return writes


def test_review_navigation_current_items_locate_exact_and_keep_files(tmp_path, monkeypatch):
    async def scenario(page, storage, port):
        js_errors: list[str] = []
        page.on("pageerror", lambda error: js_errors.append(str(error)))
        writes = _track_writes(page)
        project = storage / "review-nav-a"
        project_id = "review-nav-a"
        review_state_path = project / ".video-director" / "reviews" / "review-state.json"
        film_before = _film_bytes(project)
        revision = fd.read_project_film(project_id)["rev"]

        await _open_studio_async(page, port, project_id)
        runtime = _runtime_frame(page)
        await runtime.wait_for_function("() => !!document.querySelector('#stage')")
        overlay = runtime.locator("#fs-review-overlay")
        await overlay.wait_for(state="attached", timeout=15000)

        # Annotation on clip i2 at 5.5 while i2 starts at 4.0.
        await page.evaluate("window.filmStudioSelectClip('i2')")
        await page.evaluate("window.filmStudioSeek(5.5)")
        await _draw_annotation(
            page, overlay, "point", (0.4, 0.4), None, 1, runtime=runtime)

        # Timed comment on clip i1 with range [1, 2]; saved playhead is 2.
        await page.evaluate("window.filmStudioSelectClip('i1')")
        await page.evaluate("window.filmStudioSeek(1)")
        await page.locator("#fs-review-range-start").click()
        await page.evaluate("window.filmStudioSeek(2)")
        await page.locator("#fs-review-range-end").click()
        await page.locator("#fs-review-text").fill("导航评论")
        await page.locator('[data-review-add="comment"]').click()
        await page.wait_for_function(
            "() => window.filmStudioReviewState().items.length === 2")

        # Timed question with range [2.5, 3.5]; saved playhead is 3.5.
        await page.evaluate("window.filmStudioSeek(2.5)")
        await page.locator("#fs-review-range-start").click()
        await page.evaluate("window.filmStudioSeek(3.5)")
        await page.locator("#fs-review-range-end").click()
        await page.locator("#fs-review-text").fill("导航问题")
        await page.locator('[data-review-add="question"]').click()
        await page.wait_for_function(
            "() => window.filmStudioReviewState().items.length === 3")

        state = await page.evaluate("window.filmStudioReviewState()")
        items = state["items"]
        assert [item["type"] for item in items] == ["annotation", "comment", "question"]
        assert all(item["film_revision"] == revision for item in items)
        annotation, comment, question = items
        assert annotation["time"] == 5.5 and annotation["clip_id"] == "i2"
        assert comment["time"] == 2.0 and comment["time_range"] == [1.0, 2.0]
        assert comment["clip_id"] == "i1"
        assert question["time"] == 3.5 and question["time_range"] == [2.5, 3.5]
        assert question["clip_id"] == "i1"

        await _wait_nav_buttons(page, 3)
        entries = {entry["id"]: entry for entry in await _list_entries(page)}
        assert list(entries) == [annotation["id"], comment["id"], question["id"]]
        for entry in entries.values():
            assert entry["button"] and entry["button"]["tag"] == "BUTTON"
            assert entry["button"]["type"] == "button"
            assert entry["button"]["text"] == "定位"
            assert "定位" in entry["button"]["ariaLabel"]
            assert entry["button"]["title"] == entry["button"]["ariaLabel"]
            assert entry["current"] == "true"
            assert entry["revision"] == revision
            assert entry["locateCount"] == 1
            assert entry["ariaCurrent"] is None
        annotation_entry = entries[annotation["id"]]
        assert annotation_entry["time"] == "5.5"
        assert annotation_entry["clip"] == "i2"
        assert "00:05.500" in annotation_entry["button"]["ariaLabel"]
        assert "clip i2" in annotation_entry["button"]["ariaLabel"]
        assert "当前版本" in annotation_entry["button"]["ariaLabel"]
        # Existing AI evidence button must remain present and enabled.
        assert annotation_entry["aiCount"] == 1
        assert annotation_entry["ai"] and not annotation_entry["ai"]["disabled"]
        assert annotation_entry["ai"]["text"] == "AI 按此标注修改"
        comment_entry = entries[comment["id"]]
        assert comment_entry["time"] == "1"
        assert "00:01.000" in comment_entry["button"]["ariaLabel"]
        assert "00:01.000–00:02.000" in comment_entry["button"]["ariaLabel"]
        assert comment_entry["aiCount"] == 0
        question_entry = entries[question["id"]]
        assert question_entry["time"] == "2.5"
        assert "00:02.500" in question_entry["button"]["ariaLabel"]
        assert "00:02.500–00:03.500" in question_entry["button"]["ariaLabel"]

        # Re-rendering the list (tool toggle) must not duplicate buttons.
        current_tool = await page.evaluate("window.filmStudioReviewState().tool")
        if current_tool:
            await page.locator(f'[data-review-tool="{current_tool}"]').click()
            await page.wait_for_function("() => window.filmStudioReviewState().tool === ''")
        await page.locator('[data-review-tool="rect"]').click()
        await page.wait_for_function("() => window.filmStudioReviewState().tool === 'rect'")
        await page.locator('[data-review-tool="rect"]').click()
        await page.wait_for_function("() => window.filmStudioReviewState().tool === ''")
        await _wait_nav_buttons(page, 3)
        entries = await _list_entries(page)
        assert all(entry["locateCount"] == 1 for entry in entries)
        assert sum(entry["aiCount"] for entry in entries) == 1

        review_file_before = review_state_path.read_bytes()
        review_state_before = _get_review_state(port, project_id)
        assert len(review_state_before["state"]["items"]) == 3
        writes.clear()

        # Locate annotation: selection moves to i2, playhead lands on 5.5 (not i2.at=4).
        await page.evaluate("window.filmStudioSelectClip('i1')")
        await page.wait_for_function(
            "() => { const s=window.filmStudioStore.getSnapshot();"
            "return s.selectedId==='i1' && s.playhead===0; }")
        await _wait_nav_buttons(page, 3)
        await _click_locate(page, annotation["id"])
        await page.wait_for_function("""([id, time]) => {
          const s = window.filmStudioStore.getSnapshot();
          const row = document.querySelector(
            `#fs-review-list .fs-review-entry[data-review-id="${id}"]`);
          return s.selectedId === 'i2' && s.playhead === time &&
            row && row.getAttribute('aria-current') === 'true' &&
            !!row.querySelector('[data-review-locate]');
        }""", arg=[annotation["id"], 5.5])
        await _wait_active(page, annotation["id"])
        store = await _store_state(page)
        assert store["selectedId"] == "i2"
        assert store["playhead"] == annotation["time"] == 5.5
        assert store["playhead"] != 4.0

        # Locate comment: target is time_range[0]=1.0, not saved playhead 2.0.
        await page.evaluate("window.filmStudioSelectClip('i2')")
        await page.wait_for_function(
            "() => { const s=window.filmStudioStore.getSnapshot();"
            "return s.selectedId==='i2' && s.playhead===4; }")
        await _wait_nav_buttons(page, 3)
        await _click_locate(page, comment["id"])
        await page.wait_for_function("""([id]) => {
          const s = window.filmStudioStore.getSnapshot();
          return s.selectedId === 'i1' && s.playhead === 1;
        }""", arg=[comment["id"]])
        await _wait_active(page, comment["id"])
        store = await _store_state(page)
        assert store["selectedId"] == "i1"
        assert store["playhead"] == 1.0
        assert store["playhead"] != comment["time"]

        # Locate question: target is time_range[0]=2.5, not saved playhead 3.5.
        await page.evaluate("window.filmStudioSelectClip('i2')")
        await page.wait_for_function(
            "() => { const s=window.filmStudioStore.getSnapshot();"
            "return s.selectedId==='i2'; }")
        await _wait_nav_buttons(page, 3)
        await _click_locate(page, question["id"])
        await page.wait_for_function("""([id]) => {
          const s = window.filmStudioStore.getSnapshot();
          return s.selectedId === 'i1' && s.playhead === 2.5;
        }""", arg=[question["id"]])
        await _wait_active(page, question["id"])
        store = await _store_state(page)
        assert store["selectedId"] == "i1"
        assert store["playhead"] == 2.5
        assert store["playhead"] != question["time"]

        # No API writes and no file/review-state mutation from locating.
        assert writes == []
        assert _film_bytes(project) == film_before
        assert fd.read_project_film(project_id)["rev"] == revision
        assert review_state_path.read_bytes() == review_file_before
        review_state_after = _get_review_state(port, project_id)
        assert review_state_after["revision"] == review_state_before["revision"]
        assert review_state_after["state"]["items"] == review_state_before["state"]["items"]
        assert len(review_state_after["state"]["items"]) == 3

        # Screening workbench gate hides the toolbar and the new locate buttons.
        await page.evaluate(
            "document.getElementById('film-studio-panel')"
            ".setAttribute('data-workbench-screening','disabled')")
        assert not await page.locator("#fs-review-toolbar").is_visible()
        assert not await page.locator(
            f'#fs-review-list [data-review-locate="{question["id"]}"]').is_visible()
        await page.evaluate(
            "document.getElementById('film-studio-panel')"
            ".removeAttribute('data-workbench-screening')")
        assert await page.locator(
            f'#fs-review-list [data-review-locate="{question["id"]}"]').is_visible()
        assert js_errors == []

    _run_async_studio(
        tmp_path, monkeypatch, {"review-nav-a": FILM_IMAGE_TWO}, scenario)


def test_review_navigation_historical_revision_is_time_only(tmp_path, monkeypatch):
    async def scenario(page, storage, port):
        js_errors: list[str] = []
        page.on("pageerror", lambda error: js_errors.append(str(error)))
        writes = _track_writes(page)
        project = storage / "review-nav-history"
        project_id = "review-nav-history"
        review_state_path = project / ".video-director" / "reviews" / "review-state.json"
        revision = fd.read_project_film(project_id)["rev"]

        await _open_studio_async(page, port, project_id)
        runtime = _runtime_frame(page)
        await runtime.wait_for_function("() => !!document.querySelector('#stage')")
        overlay = runtime.locator("#fs-review-overlay")
        await overlay.wait_for(state="attached", timeout=15000)

        await page.evaluate("window.filmStudioSelectClip('i1')")
        await page.evaluate("window.filmStudioSeek(1.25)")
        await _draw_annotation(
            page, overlay, "point", (0.3, 0.3), None, 1, runtime=runtime)
        await page.evaluate("window.filmStudioSelectClip('i2')")
        await page.evaluate("window.filmStudioSeek(5.5)")
        await _draw_annotation(
            page, overlay, "point", (0.4, 0.4), None, 2, runtime=runtime)
        await page.evaluate("window.filmStudioSeek(7)")
        await _draw_annotation(
            page, overlay, "point", (0.5, 0.5), None, 3, runtime=runtime)
        original = await page.evaluate("window.filmStudioReviewState()")
        items = original["items"]
        assert [item["time"] for item in items] == [1.25, 5.5, 7.0]
        assert [item.get("clip_id") for item in items] == ["i1", "i2", "i2"]
        assert all(item["film_revision"] == revision for item in items)
        valid_history, invalid_history = items[1], items[2]

        # External edit: new revision, i1 starts at 0.25, i2 starts at 4.5 and
        # lasts 2s (film ends at 6.5s). Old i2 items remain linked to i2.
        changed = fd.edit_project_film(
            project_id, revision,
            [
                {"op": "set", "clip": "i1", "field": "at", "value": "0.25"},
                {"op": "set", "clip": "i2", "field": "at", "value": "4.5"},
                {"op": "set", "clip": "i2", "field": "src", "value": "img/p.png#t=0,2"},
            ],
            require_base=True, source="w2-review-navigation-test",
        )
        assert changed.get("ok") is True, changed
        new_revision = changed["rev"]
        assert new_revision != revision
        film_after_edit = _film_bytes(project)
        review_state_before = _get_review_state(port, project_id)
        assert len(review_state_before["state"]["items"]) == 3
        review_file_before = review_state_path.read_bytes()

        await page.evaluate("window.filmStudioLoad(true)")
        await page.wait_for_function(
            "(rev) => window.filmStudioReviewState().revision === rev",
            arg=new_revision)
        await page.wait_for_function(
            "() => window.filmStudioReviewState().items.length === 3")
        await _wait_nav_buttons(page, 3)
        await page.wait_for_function(
            "() => document.querySelectorAll("
            "'#fs-review-list .fs-review-entry[data-review-current=\"false\"]').length === 3")
        store = await _store_state(page)
        assert 5.5 <= store["duration"] < 7.0, store
        assert store["revision"] == new_revision

        entries = await _list_entries(page)
        for entry in entries:
            assert entry["current"] == "false"
            assert entry["revision"] == revision
            assert entry["button"] and "历史版本" in entry["button"]["ariaLabel"]
            assert "仅定位时间，不迁移片段" in entry["button"]["ariaLabel"]
        list_text = await page.locator("#fs-review-list").inner_text()
        assert "历史" in list_text

        # Observe selection/seek bridge calls while locating historical items.
        await page.evaluate("""() => {
          window.__reviewNavCalls = {select: [], seek: []};
          const select = window.filmStudioSelectClip;
          window.filmStudioSelectClip = function (id) {
            window.__reviewNavCalls.select.push(id);
            return select.apply(this, arguments);
          };
          const seek = window.filmStudioSeek;
          window.filmStudioSeek = function (value) {
            window.__reviewNavCalls.seek.push(value);
            return seek.apply(this, arguments);
          };
        }""")
        await page.evaluate("window.filmStudioSelectClip('i1')")
        await page.wait_for_function(
            "() => { const s=window.filmStudioStore.getSnapshot();"
            "return s.selectedId==='i1' && s.playhead===0.25; }")
        await page.evaluate("window.__reviewNavCalls = {select: [], seek: []}")
        await _wait_nav_buttons(page, 3)
        writes.clear()

        # Valid historical item: only seek to 5.5, never select stale clip i2.
        await _click_locate(page, valid_history["id"])
        await page.wait_for_function("""([id]) => {
          const s = window.filmStudioStore.getSnapshot();
          const row = document.querySelector(
            `#fs-review-list .fs-review-entry[data-review-id="${id}"]`);
          return s.playhead === 5.5 && row &&
            row.getAttribute('aria-current') === 'true';
        }""", arg=[valid_history["id"]])
        await _wait_active(page, valid_history["id"])
        calls = await page.evaluate("window.__reviewNavCalls")
        assert calls["select"] == []
        assert calls["seek"] == [5.5]
        store = await _store_state(page)
        assert store["selectedId"] == "i1"
        assert store["playhead"] == 5.5
        notice = await page.locator("#film-studio-alert-text").inner_text()
        assert "历史版本记录" in notice
        assert "仅定位时间，不迁移片段" in notice
        assert "未选中或迁移" in notice
        active_rows = [entry for entry in await _list_entries(page)
                       if entry["ariaCurrent"] == "true"]
        assert [entry["id"] for entry in active_rows] == [valid_history["id"]]

        # Out-of-range historical item: zero seek, readable notice, no state change.
        await _click_locate(page, invalid_history["id"])
        await page.wait_for_function(
            "() => document.getElementById('film-studio-alert-text')"
            ".textContent.includes('超出当前影片范围')")
        notice = await page.locator("#film-studio-alert-text").inner_text()
        assert "历史版本记录" in notice
        assert "仅定位时间，不迁移片段" in notice
        assert "未定位" in notice
        calls = await page.evaluate("window.__reviewNavCalls")
        assert calls["select"] == []
        assert calls["seek"] == [5.5]
        store = await _store_state(page)
        assert store["selectedId"] == "i1"
        assert store["playhead"] == 5.5
        entries = {entry["id"]: entry for entry in await _list_entries(page)}
        assert entries[invalid_history["id"]]["ariaCurrent"] != "true"

        # Zero writes: no API mutation, film and review-state files byte-identical.
        assert writes == []
        assert _film_bytes(project) == film_after_edit
        assert fd.read_project_film(project_id)["rev"] == new_revision
        assert review_state_path.read_bytes() == review_file_before
        review_state_after = _get_review_state(port, project_id)
        assert review_state_after["revision"] == new_revision
        assert review_state_after["state"]["items"] == review_state_before["state"]["items"]
        assert [item["film_revision"] for item in review_state_after["state"]["items"]] == [
            revision, revision, revision]
        assert js_errors == []

    _run_async_studio(
        tmp_path, monkeypatch, {"review-nav-history": FILM_IMAGE_TWO}, scenario)


def test_review_navigation_clears_active_on_project_and_revision_switch(
        tmp_path, monkeypatch):
    films = {
        "review-nav-switch-a": FILM_IMAGE,
        "review-nav-switch-b": FILM_IMAGE,
    }

    async def scenario(page, storage, port):
        js_errors: list[str] = []
        page.on("pageerror", lambda error: js_errors.append(str(error)))
        project = storage / "review-nav-switch-a"
        project_id = "review-nav-switch-a"
        revision = fd.read_project_film(project_id)["rev"]

        await _open_studio_async(page, port, project_id)
        runtime = _runtime_frame(page)
        await runtime.wait_for_function("() => !!document.querySelector('#stage')")
        overlay = runtime.locator("#fs-review-overlay")
        await overlay.wait_for(state="attached", timeout=15000)

        await page.evaluate("window.filmStudioSelectClip('i1')")
        await page.evaluate("window.filmStudioSeek(1.25)")
        await _draw_annotation(
            page, overlay, "point", (0.35, 0.35), None, 1, runtime=runtime)
        state = await page.evaluate("window.filmStudioReviewState()")
        item = state["items"][0]
        await _wait_nav_buttons(page, 1)
        await _click_locate(page, item["id"])
        await _wait_active(page, item["id"])

        # Project switch clears the active row; returning must not restore it.
        await _switch_project_async(page, "review-nav-switch-b")
        await page.wait_for_function(
            "() => window.filmStudioReviewState().projectId === 'review-nav-switch-b'")
        await page.wait_for_function(
            "() => window.filmStudioReviewState().items.length === 0")
        assert await page.locator(
            "#fs-review-list .fs-review-entry[aria-current='true']").count() == 0

        await _switch_project_async(page, project_id)
        await page.wait_for_function(
            "(pid) => window.filmStudioReviewState().projectId === pid", arg=project_id)
        await page.wait_for_function(
            "() => window.filmStudioReviewState().items.length === 1")
        await _wait_nav_buttons(page, 1)
        await page.wait_for_function(
            "() => document.querySelectorAll("
            "'#fs-review-list .fs-review-entry[aria-current=\"true\"]').length === 0")
        entries = await _list_entries(page)
        assert entries[0]["id"] == item["id"]
        assert entries[0]["ariaCurrent"] is None

        # Locate again, then external revision change clears the active row.
        await _click_locate(page, item["id"])
        await _wait_active(page, item["id"])
        changed = fd.edit_project_film(
            project_id, revision,
            [{"op": "set", "clip": "i1", "field": "at", "value": "0.25"}],
            require_base=True, source="w2-review-navigation-test",
        )
        assert changed.get("ok") is True, changed
        await page.evaluate("window.filmStudioLoad(true)")
        await page.wait_for_function(
            "(rev) => window.filmStudioReviewState().revision === rev",
            arg=changed["rev"])
        await page.wait_for_function(
            "() => window.filmStudioReviewState().items.length === 1")
        await _wait_nav_buttons(page, 1)
        await page.wait_for_function(
            "() => document.querySelectorAll("
            "'#fs-review-list .fs-review-entry[aria-current=\"true\"]').length === 0")
        entries = await _list_entries(page)
        assert entries[0]["current"] == "false"
        assert entries[0]["ariaCurrent"] is None
        assert entries[0]["button"] and "历史版本" in entries[0]["button"]["ariaLabel"]
        assert js_errors == []

    _run_async_studio(tmp_path, monkeypatch, films, scenario)
