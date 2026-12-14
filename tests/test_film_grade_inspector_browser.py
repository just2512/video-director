"""Real Studio browser contract for the Grade v1 inspector controls."""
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

LUT_TEXT = "LUT_1D_SIZE 2\n0 0 0\n1 1 1\n"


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


async def _wait_revision(page, project_id: str, previous: str, timeout: float = 15.0) -> None:
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if fd.read_project_film(project_id)["rev"] != previous:
            await page.wait_for_function(
                "() => window.filmStudioStore?.getSnapshot?.().busy === false",
                timeout=10000,
            )
            return
        await asyncio.sleep(0.1)
    raise AssertionError("film revision did not advance")


async def _ensure_clip_selected(page) -> None:
    await page.evaluate("window.filmStudioSelectClip('i1')")
    await page.wait_for_function(
        "() => document.querySelector('#fs-inspector [data-clip-form-id]')"
        "?.getAttribute('data-clip-form-id') === 'i1'",
        timeout=10000,
    )
    await page.locator("#fs-apply-clip-inspector").wait_for(state="visible", timeout=10000)


def _grade(project_id: str) -> dict | None:
    state = fd.read_project_film(project_id)
    clip = next(clip for track in state["doc"]["tracks"] for clip in track["clips"] if clip["id"] == "i1")
    raw = clip["attrs"].get("data-film-grade")
    return json.loads(raw) if raw else None


def test_grade_inspector_basic_lut_import_and_remove(tmp_path, monkeypatch):
    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage
    project_id = "grade-inspector-browser"
    project = storage / project_id
    (project / "img").mkdir(parents=True)
    buffer = io.BytesIO()
    Image.new("RGB", (16, 9), (40, 80, 120)).save(buffer, format="PNG")
    (project / "img" / "p.png").write_bytes(buffer.getvalue())
    (project / fd.FILM_NAME).write_text(FILM, encoding="utf-8")

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            errors: list[str] = []
            page.on(
                "pageerror",
                lambda error: errors.append(str(getattr(error, "stack", "") or error)),
            )
            try:
                await _open_studio(page, server.server_port, project_id)
                await page.locator(
                    '#fs-timeline [data-react-timeline-surface="true"]'
                ).wait_for(state="attached", timeout=10000)
                await page.evaluate("window.filmStudioSelectClip('i1')")
                await page.wait_for_function(
                    "() => document.querySelector('#fs-inspector [data-clip-form-id]')"
                    "?.getAttribute('data-clip-form-id') === 'i1'",
                    timeout=10000,
                )
                inspector_html = await page.locator("#fs-inspector").inner_html()
                assert 'id="fs-apply-clip-inspector"' in inspector_html, inspector_html[:3000]
                assert not errors, errors
                apply_state = await page.evaluate("""() => {
                  const button = document.querySelector('#fs-apply-clip-inspector');
                  const rect = button.getBoundingClientRect();
                  const snapshot = window.filmStudioStore?.getSnapshot?.() || {};
                  return {disabled: button.disabled, visible: !!button.offsetParent,
                    rect: [rect.x, rect.y, rect.width, rect.height],
                    busy: snapshot.busy, broken: snapshot.broken};
                }""")
                assert not apply_state["disabled"] and apply_state["visible"], apply_state
                await page.locator("#fs-grade-exposure").wait_for(state="visible", timeout=10000)

                revision = fd.read_project_film(project_id)["rev"]
                await page.locator("#fs-grade-exposure").fill("0.5")
                await page.locator("#fs-grade-contrast").fill("1.2")
                try:
                    await page.locator("#fs-apply-clip-inspector").click(timeout=5000)
                except Exception as exc:  # noqa: BLE001 - diagnostic context for flaky UI
                    diagnostic = await page.evaluate("""() => ({
                      inspector: (document.querySelector('#fs-inspector') || {}).innerHTML || 'missing',
                      store: window.filmStudioStore?.getSnapshot?.() || null,
                    })""")
                    store = diagnostic.get("store") or {}
                    raise AssertionError({
                        "click": str(exc), "errors": errors,
                        "inspector": str(diagnostic["inspector"])[:2000],
                        "store": {key: store.get(key) for key in
                                  ("busy", "broken", "selectedId", "revision")},
                    }) from exc
                await _wait_revision(page, project_id, revision)
                await _ensure_clip_selected(page)
                grade = _grade(project_id)
                assert grade is not None
                assert grade["basic"]["exposure_ev"] == 0.5
                assert grade["basic"]["contrast"] == 1.2
                assert grade["lut"] is None

                revision = fd.read_project_film(project_id)["rev"]
                await page.set_input_files(
                    "#fs-grade-lut-file",
                    {"name": "look.cube", "mimeType": "text/plain",
                     "buffer": LUT_TEXT.encode("utf-8")},
                )
                await page.wait_for_function(
                    "() => [...document.querySelectorAll('#fs-grade-lut option')]"
                    ".some(option => option.value.startsWith('lut-'))",
                    timeout=10000,
                )
                option_value = await page.evaluate(
                    "() => [...document.querySelectorAll('#fs-grade-lut option')]"
                    ".find(option => option.value.startsWith('lut-')).value"
                )
                await page.select_option("#fs-grade-lut", value=option_value)
                await page.locator("#fs-grade-lut-strength").fill("0.5")
                await page.locator("#fs-apply-clip-inspector").click()
                await _wait_revision(page, project_id, revision)
                await _ensure_clip_selected(page)
                grade = _grade(project_id)
                assert grade["lut"]["asset_id"] == option_value
                assert grade["lut"]["strength"] == 0.5
                manifest = json.loads((project / "assets" / "manifest.json").read_text(encoding="utf-8"))
                entry = next(item for item in manifest if item["id"] == option_value)
                assert entry["type"] == "lut"
                assert entry["file"].startswith("assets/luts/")

                revision = fd.read_project_film(project_id)["rev"]
                await page.locator("#fs-grade-remove").click()
                await page.locator("#fs-apply-clip-inspector").click()
                await _wait_revision(page, project_id, revision)
                assert _grade(project_id) is None
                assert not errors, errors
            finally:
                await browser.close()

    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
