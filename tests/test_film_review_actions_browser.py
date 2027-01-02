"""Real Chromium contract for Studio review-item resolve/reopen/edit/delete actions."""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import io
import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image
from playwright.async_api import async_playwright

from video_director import film_document as fd
from video_director import project_review_state as review_state

PROJECT_ID = "review-actions"
STALE_PROJECT_ID = "review-stale"
ERROR_PROJECT_ID = "review-errors"
HISTORY_REV = "rev-history-0000000000000000000000"

FILM_IMAGE = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#111}</style></head>
<body>
<section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,4" at="0"
 style="left:0px;top:0px;width:160px;height:90px">
</section>
</body></html>'''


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


def _png_bytes(color=(30, 120, 200)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 18), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _capture_factory(png_bytes: bytes):
    digest = hashlib.sha256(png_bytes).hexdigest()

    def capture(project_id, expected_revision, time, *, clip_id=None):
        return {
            "ok": True,
            "project_id": project_id,
            "revision": expected_revision,
            "time": time,
            "duration": 4.0,
            "png_bytes": png_bytes,
            "sha256": digest,
            "resource_snapshot": {
                "resource_count": 1,
                "resources": [{"asset_id": "img/p.png"}],
            },
            "active_clip_id": clip_id or "i1",
            "active_clip_kind": "img",
            "active_clip_title": None,
            "active_clips": [],
            "sample_times": [time],
            "determinism_status": "PASS",
        }

    return capture


def _preseed_review_items(project_id: str, revision: str) -> bytes:
    """Create real current-revision annotation/comment/question plus one historical item."""
    png = _png_bytes()
    capture = _capture_factory(png)
    review_state.create_review_item_for_revision(
        project_id, revision,
        {
            "id": "ann-1", "type": "annotation", "film_revision": revision,
            "clip_id": "i1", "time": 0.0,
            "geometry": {"kind": "rect", "x": 0.25, "y": 0.25,
                         "width": 0.3, "height": 0.3},
        },
        capture_frame=capture,
    )
    review_state.create_review_item_for_revision(
        project_id, revision,
        {
            "id": "comment-1", "type": "comment", "film_revision": revision,
            "clip_id": "i1", "time": 1.5, "time_range": [1.0, 2.0],
            "text": "需要复核这一帧",
        },
    )
    review_state.create_review_item_for_revision(
        project_id, revision,
        {
            "id": "question-1", "type": "question", "film_revision": revision,
            "clip_id": "i1", "time": 2.5, "time_range": [2.0, 3.0],
            "text": "这个镜头是否符合脚本？",
        },
    )
    state = review_state.read_review_state(project_id)
    items = list(state["items"]) + [{
        "id": "hist-1", "type": "comment", "film_revision": HISTORY_REV,
        "clip_id": "i1", "time": 0.5, "time_range": [0.0, 1.0],
        "text": "旧版本意见",
    }]
    review_state.save_review_state(
        project_id, {"schema": state["schema"], "items": items})
    return png


def _state_file(project: Path) -> Path:
    return project / review_state.REVIEW_STATE_REF


def _state_bytes(project: Path) -> bytes:
    return _state_file(project).read_bytes()


def _persisted_items(project: Path) -> list[dict]:
    return json.loads(_state_file(project).read_text(encoding="utf-8"))["items"]


def _persisted_item(project: Path, item_id: str) -> dict:
    return next(entry for entry in _persisted_items(project)
                if entry["id"] == item_id)


def _film_bytes(project: Path) -> bytes:
    return (project / "film.html").read_bytes()


def _screenshot_path(project: Path, png: bytes) -> Path:
    return (project / ".video-director" / "reviews" / "screenshots" /
            f"{hashlib.sha256(png).hexdigest()}.png")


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


def _runtime_frame(page):
    return next(
        frame for frame in page.frames if frame.url.endswith("/static/film-runtime.html"))


async def _wait_review_items(page, count: int) -> None:
    await page.wait_for_function(
        "(count) => window.filmStudioReviewState().items.length === count",
        arg=count, timeout=15000)


async def _wait_item_status(page, item_id: str, status: str) -> None:
    await page.wait_for_function(
        """([id, status]) => {
          const state = window.filmStudioReviewState();
          const item = state.items.find((entry) => entry.id === id);
          const row = document.querySelector(
            `#fs-review-list [data-review-id="${id}"]`);
          return !!item && item.status === status &&
            !!row && row.getAttribute('data-review-status') === status;
        }""", arg=[item_id, status], timeout=15000)


async def _wait_notice(page, text: str) -> None:
    await page.wait_for_function(
        "(text) => (document.querySelector('#fs-review-status')?.textContent || '').includes(text)",
        arg=text, timeout=15000)


async def _wait_error(page, text: str) -> None:
    await page.wait_for_function(
        """(text) => {
          const state = window.filmStudioReviewState();
          const status = document.querySelector('#fs-review-status')?.textContent || '';
          return !!state && state.error.includes(text) && status.includes(text);
        }""", arg=text, timeout=15000)


def _track_review_requests(page) -> list[dict]:
    requests: list[dict] = []

    def track(request):
        if request.method == "POST" and request.url.endswith(
                "/api/editor/film/review-item"):
            requests.append(request.post_data_json)

    page.on("request", track)
    return requests


def _run_async_studio(tmp_path, monkeypatch, films: dict[str, str], scenario) -> None:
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
        Image.new("RGB", (32, 32), (120, 160, 200)).save(
            project / "img" / "p.png", format="PNG")
        (project / "film.html").write_text(film, encoding="utf-8")
    server = _DrainingThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    baseline = _server_threads()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def run():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            context = await browser.new_context(viewport={"width": 1440, "height": 1000})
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


def test_review_item_actions_ui_roundtrip(tmp_path, monkeypatch):
    async def scenario(page, storage, port):
        project = storage / PROJECT_ID
        film_before = _film_bytes(project)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        png = _preseed_review_items(PROJECT_ID, revision)
        screenshot_path = _screenshot_path(project, png)
        assert screenshot_path.is_file()
        screenshot_before = screenshot_path.read_bytes()
        requests = _track_review_requests(page)

        await _open_studio_async(page, port, PROJECT_ID)
        await _wait_review_items(page, 4)
        await page.locator('#fs-review-list [data-review-id="comment-1"]').wait_for(
            state="visible", timeout=15000)

        # Open current items expose status-aware action buttons; historical item is read-only.
        assert await page.locator(
            '#fs-review-list [data-review-current="true"]').count() == 3
        assert await page.locator(
            '#fs-review-list [data-review-current="false"]').count() == 1
        for item_id in ("ann-1", "comment-1", "question-1"):
            row = page.locator(f'#fs-review-list [data-review-id="{item_id}"]')
            assert await row.get_attribute("data-review-status") == "open"
            assert await row.locator('[data-review-action="resolve"]').count() == 1
            assert await row.locator('[data-review-action="reopen"]').count() == 0
            assert await row.locator('[data-review-action="delete"]').count() == 1
            resolve_button = row.locator('[data-review-action="resolve"]')
            assert await resolve_button.inner_text() == "解决"
            assert item_id in (await resolve_button.get_attribute("aria-label") or "")
            delete_button = row.locator('[data-review-action="delete"]')
            assert await delete_button.inner_text() == "删除"
            assert item_id in (await delete_button.get_attribute("aria-label") or "")
        assert await page.locator(
            '#fs-review-list [data-review-id="ann-1"] [data-review-action="update-text"]'
        ).count() == 0
        for item_id in ("comment-1", "question-1"):
            edit_button = page.locator(
                f'#fs-review-list [data-review-id="{item_id}"] [data-review-action="update-text"]')
            assert await edit_button.count() == 1
            assert await edit_button.inner_text() == "编辑文本"
        hist = page.locator('#fs-review-list [data-review-id="hist-1"]')
        assert await hist.get_attribute("data-review-current") == "false"
        assert await hist.locator('[data-review-action]').count() == 0
        hist_text = await hist.inner_text()
        assert "旧版本意见" in hist_text and "历史" in hist_text
        assert "已解决" not in await page.locator("#fs-review-list").inner_text()
        assert _film_bytes(project) == film_before

        # Resolve through the real UI button; status persists to review-state.json.
        await page.locator(
            '#fs-review-list [data-review-id="comment-1"] [data-review-action="resolve"]'
        ).click()
        await _wait_item_status(page, "comment-1", "resolved")
        await _wait_notice(page, "已标记为已解决")
        row = page.locator('#fs-review-list [data-review-id="comment-1"]')
        assert "已解决" in await row.inner_text()
        assert "fs-review-entry-resolved" in (await row.get_attribute("class") or "")
        assert await row.evaluate("el => el.style.opacity") == "0.75"
        assert await row.evaluate("el => el.style.borderLeftColor") != ""
        assert await row.locator('[data-review-action="reopen"]').count() == 1
        assert await row.locator('[data-review-action="reopen"]').inner_text() == "重新打开"
        assert await row.locator('[data-review-action="resolve"]').count() == 0
        assert requests[-1] == {
            "project_id": PROJECT_ID, "expected_revision": revision,
            "action": "resolve", "item_id": "comment-1",
        }
        assert _persisted_item(project, "comment-1")["status"] == "resolved"
        assert _persisted_item(project, "question-1")["status"] == "open"
        assert _persisted_item(project, "ann-1")["status"] == "open"
        assert _persisted_item(project, "hist-1")["film_revision"] == HISTORY_REV
        state = await page.evaluate("window.filmStudioReviewState()")
        assert state["tool"] == "" and state["draft"] is None
        assert state["revision"] == revision
        assert _film_bytes(project) == film_before
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision

        # Reload: resolved state is rendered from the persisted review state file.
        await page.reload(wait_until="domcontentloaded")
        await _open_studio_async(page, port, PROJECT_ID)
        await _wait_review_items(page, 4)
        await _wait_item_status(page, "comment-1", "resolved")
        row = page.locator('#fs-review-list [data-review-id="comment-1"]')
        assert "已解决" in await row.inner_text()
        assert await row.locator('[data-review-action="reopen"]').count() == 1
        assert await page.locator(
            '#fs-review-list [data-review-id="hist-1"] [data-review-action]'
        ).count() == 0

        # Reopen through the UI; returns to open and persists.
        await row.locator('[data-review-action="reopen"]').click()
        await _wait_item_status(page, "comment-1", "open")
        await _wait_notice(page, "已重新打开")
        row = page.locator('#fs-review-list [data-review-id="comment-1"]')
        assert "已解决" not in await row.inner_text()
        assert await row.locator('[data-review-action="resolve"]').count() == 1
        assert requests[-1] == {
            "project_id": PROJECT_ID, "expected_revision": revision,
            "action": "reopen", "item_id": "comment-1",
        }
        assert _persisted_item(project, "comment-1")["status"] == "open"

        # Edit text through the real prompt; backend trims and persists the text.
        prompts: list[dict] = []

        async def accept_edit(dialog):
            assert dialog.type == "prompt"
            prompts.append({
                "message": dialog.message, "default": dialog.default_value,
            })
            await dialog.accept("修改后的评论")

        page.once("dialog", accept_edit)
        await page.locator(
            '#fs-review-list [data-review-id="comment-1"] [data-review-action="update-text"]'
        ).click()
        await page.wait_for_function(
            "(text) => window.filmStudioReviewState().items.some("
            "item => item.id === 'comment-1' && item.text === text)",
            arg="修改后的评论", timeout=15000)
        await _wait_notice(page, "已更新审看记录文本")
        assert len(prompts) == 1
        assert prompts[0]["default"] == "需要复核这一帧"
        assert "编辑审看记录文本" in prompts[0]["message"]
        assert requests[-1] == {
            "project_id": PROJECT_ID, "expected_revision": revision,
            "action": "update_text", "item_id": "comment-1", "text": "修改后的评论",
        }
        assert _persisted_item(project, "comment-1")["text"] == "修改后的评论"
        assert _persisted_item(project, "comment-1")["status"] == "open"
        row_text = await page.locator(
            '#fs-review-list [data-review-id="comment-1"]').inner_text()
        assert "修改后的评论" in row_text and "需要复核这一帧" not in row_text
        assert _film_bytes(project) == film_before

        # Accepting the prompt with the unchanged text must not send an API request.
        same_prompts: list[str] = []

        async def accept_same_edit(dialog):
            same_prompts.append(dialog.default_value)
            await dialog.accept("修改后的评论")

        page.once("dialog", accept_same_edit)
        before_requests = len(requests)
        await page.locator(
            '#fs-review-list [data-review-id="comment-1"] [data-review-action="update-text"]'
        ).click()
        await page.evaluate("() => new Promise(resolve => setTimeout(resolve, 150))")
        assert same_prompts == ["修改后的评论"]
        assert len(requests) == before_requests
        assert _persisted_item(project, "comment-1")["text"] == "修改后的评论"

        # Cancelling the delete confirmation does nothing and sends no request.
        cancels: list[str] = []

        async def cancel_delete(dialog):
            assert dialog.type == "confirm"
            cancels.append(dialog.message)
            await dialog.dismiss()

        page.once("dialog", cancel_delete)
        before_requests = len(requests)
        before_state = _state_bytes(project)
        await page.locator(
            '#fs-review-list [data-review-id="question-1"] [data-review-action="delete"]'
        ).click()
        await page.evaluate("() => new Promise(resolve => setTimeout(resolve, 150))")
        assert len(cancels) == 1 and "确定删除" in cancels[0]
        assert len(requests) == before_requests
        assert _state_bytes(project) == before_state
        assert await page.locator(
            '#fs-review-list [data-review-id="question-1"]').count() == 1

        # Confirm delete of the selected annotation: AI selection clears, the
        # screenshot file and unrelated items remain untouched.
        await page.locator('[data-review-ai="ann-1"]').click()
        await page.wait_for_function(
            "() => window.filmStudioReviewState().aiReviewItemId === 'ann-1'")
        runtime = _runtime_frame(page)
        overlay = runtime.locator("#fs-review-overlay")
        await overlay.wait_for(state="attached", timeout=15000)
        assert await overlay.locator("rect").count() == 1
        confirms: list[str] = []

        async def accept_delete(dialog):
            assert dialog.type == "confirm"
            confirms.append(dialog.message)
            await dialog.accept()

        page.once("dialog", accept_delete)
        await page.locator(
            '#fs-review-list [data-review-id="ann-1"] [data-review-action="delete"]'
        ).click()
        await page.wait_for_function(
            "() => { const state=window.filmStudioReviewState();"
            "return !state.items.some(item => item.id === 'ann-1') &&"
            " state.aiReviewItemId === ''; }", timeout=15000)
        await _wait_notice(page, "已删除审看记录")
        assert len(confirms) == 1 and "确定删除" in confirms[0]
        assert requests[-1] == {
            "project_id": PROJECT_ID, "expected_revision": revision,
            "action": "delete", "item_id": "ann-1",
        }
        assert await page.locator('#fs-review-list [data-review-id="ann-1"]').count() == 0
        await overlay.locator("rect").wait_for(state="detached", timeout=15000)
        assert await overlay.locator("rect").count() == 0
        persisted_ids = [entry["id"] for entry in _persisted_items(project)]
        assert persisted_ids == ["comment-1", "question-1", "hist-1"]
        assert _persisted_item(project, "comment-1")["text"] == "修改后的评论"
        assert screenshot_path.is_file()
        assert screenshot_path.read_bytes() == screenshot_before
        assert hashlib.sha256(screenshot_path.read_bytes()).hexdigest() == (
            hashlib.sha256(png).hexdigest())
        assert await page.locator(
            '#fs-review-list [data-review-id="hist-1"] [data-review-action]'
        ).count() == 0
        assert "旧版本意见" in await page.locator(
            '#fs-review-list [data-review-id="hist-1"]').inner_text()
        assert _film_bytes(project) == film_before
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision
        assert not (project / "assets" / "manifest.json").exists()

    _run_async_studio(tmp_path, monkeypatch, {PROJECT_ID: FILM_IMAGE}, scenario)


def test_review_item_actions_ui_stale_revision_rejected(tmp_path, monkeypatch):
    async def scenario(page, storage, port):
        project = storage / STALE_PROJECT_ID
        revision = fd.read_project_film(STALE_PROJECT_ID)["rev"]
        _preseed_review_items(STALE_PROJECT_ID, revision)
        state_before = _state_bytes(project)
        film_before = _film_bytes(project)
        requests = _track_review_requests(page)

        await _open_studio_async(page, port, STALE_PROJECT_ID)
        await _wait_review_items(page, 4)
        await _wait_item_status(page, "comment-1", "open")

        changed = fd.edit_project_film(
            STALE_PROJECT_ID, revision,
            [{"op": "set", "clip": "i1", "field": "at", "value": "0.5"}],
            require_base=True, source="review-actions-stale-browser-test",
        )
        assert changed.get("ok") is True
        new_revision = fd.read_project_film(STALE_PROJECT_ID)["rev"]
        assert new_revision != revision
        edited_film = _film_bytes(project)
        assert edited_film != film_before
        assert _state_bytes(project) == state_before

        # Studio still holds the old revision; clicking resolve must fail with
        # REVISION_CONFLICT and leave both local state and review-state.json intact.
        await page.locator(
            '#fs-review-list [data-review-id="comment-1"] [data-review-action="resolve"]'
        ).click()
        await _wait_error(page, "请重新载入")
        assert "revision" in await page.locator("#fs-review-status").inner_text()
        banner = await page.locator("#film-studio-alert-text").inner_text()
        assert "revision" in banner and "未变更" in banner
        assert requests[-1] == {
            "project_id": STALE_PROJECT_ID, "expected_revision": revision,
            "action": "resolve", "item_id": "comment-1",
        }
        state = await page.evaluate("window.filmStudioReviewState()")
        assert state["revision"] == revision
        assert state["loadedRevision"] == revision
        assert state["error"]
        assert state["notice"] == ""
        assert state["mutating"] is False
        assert next(entry for entry in state["items"]
                    if entry["id"] == "comment-1")["status"] == "open"
        row = page.locator('#fs-review-list [data-review-id="comment-1"]')
        assert await row.get_attribute("data-review-status") == "open"
        assert await row.locator('[data-review-action="resolve"]').count() == 1
        assert "已解决" not in await page.locator("#fs-review-list").inner_text()
        assert _state_bytes(project) == state_before
        assert _persisted_item(project, "comment-1")["status"] == "open"
        assert _film_bytes(project) == edited_film
        assert fd.read_project_film(STALE_PROJECT_ID)["rev"] == new_revision

    _run_async_studio(tmp_path, monkeypatch, {STALE_PROJECT_ID: FILM_IMAGE}, scenario)


def test_review_item_actions_error_codes_and_network_failure(tmp_path, monkeypatch):
    async def scenario(page, storage, port):
        project = storage / ERROR_PROJECT_ID
        revision = fd.read_project_film(ERROR_PROJECT_ID)["rev"]
        _preseed_review_items(ERROR_PROJECT_ID, revision)
        state_before = _state_bytes(project)
        film_before = _film_bytes(project)
        requests = _track_review_requests(page)
        mode = {"value": "readonly"}

        async def handle_action(route):
            assert route.request.method == "POST"
            if mode["value"] == "network":
                await route.abort()
                return
            if mode["value"] == "bad-json":
                await route.fulfill(status=500, content_type="text/plain",
                                    body="not-json")
                return
            responses = {
                "readonly": (409, "REVIEW_ITEM_READ_ONLY",
                             "历史版本的审看记录为只读，不能修改或删除。"),
                "not-found": (404, "REVIEW_ITEM_NOT_FOUND", "审看记录不存在。"),
                "invalid": (422, "INVALID_REVIEW_STATE", "text 不合法"),
                "unsafe": (409, "REVIEW_STATE_UNSAFE", "审看状态类型不安全"),
            }
            status, code, message = responses[mode["value"]]
            await route.fulfill(
                status=status, content_type="application/json",
                body=json.dumps({"ok": False, "code": code, "error": message},
                                ensure_ascii=False),
            )

        await page.route("**/api/editor/film/review-item", handle_action)
        await _open_studio_async(page, port, ERROR_PROJECT_ID)
        await _wait_review_items(page, 4)
        await _wait_item_status(page, "comment-1", "open")
        button = page.locator(
            '#fs-review-list [data-review-id="comment-1"] [data-review-action="resolve"]')

        checks = [
            ("readonly", "只读"),
            ("not-found", "审看记录不存在"),
            ("invalid", "text 不合法"),
            ("unsafe", "状态或目录不安全"),
            ("bad-json", "响应解析失败"),
            ("network", "审看操作失败"),
        ]
        for mode_value, expected in checks:
            mode["value"] = mode_value
            await button.click()
            await _wait_error(page, expected)
            state = await page.evaluate("window.filmStudioReviewState()")
            assert state["notice"] == ""
            assert state["mutating"] is False
            assert state["revision"] == revision
            assert next(entry for entry in state["items"]
                        if entry["id"] == "comment-1")["status"] == "open"
            assert _state_bytes(project) == state_before
            assert _film_bytes(project) == film_before
            assert requests[-1] == {
                "project_id": ERROR_PROJECT_ID, "expected_revision": revision,
                "action": "resolve", "item_id": "comment-1",
            }
            row = page.locator('#fs-review-list [data-review-id="comment-1"]')
            assert await row.get_attribute("data-review-status") == "open"
        await page.unroute("**/api/editor/film/review-item")

    _run_async_studio(tmp_path, monkeypatch, {ERROR_PROJECT_ID: FILM_IMAGE}, scenario)
