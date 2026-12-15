"""Real Studio browser contract for the Grade v2 inspector controls."""
from __future__ import annotations

import asyncio
import importlib
import io
import json
import shutil
import threading
from http.server import ThreadingHTTPServer

from PIL import Image
from playwright.async_api import async_playwright

from video_director import film_document as fd

V1_BASIC = {
    "exposure_ev": 0.5,
    "contrast": 1.0,
    "temperature_shift": 0.0,
    "tint_shift": 0.0,
    "saturation": 1.0,
}


def _film(i1_grade: str | None = None, i2_grade: str | None = None) -> str:
    def attr(grade: str | None) -> str:
        return "" if grade is None else " data-film-grade='" + grade + "'"

    return (
        '<!doctype html>\n'
        '<html><head><meta charset="utf-8"><meta name="viewport" content="width=320,height=180"></head>\n'
        '<body><section id="image-track" data-label="image">\n'
        '<img id="i1" src="img/p.png#t=0,4" at="0"' + attr(i1_grade) + '\n'
        ' style="left:0px;top:0px;width:320px;height:180px;object-fit:contain">\n'
        '<img id="i2" src="img/p.png#t=0,4" at="4"' + attr(i2_grade) + '\n'
        ' style="left:0px;top:0px;width:320px;height:180px;object-fit:contain">\n'
        '</section></body></html>'
    )


async def _open_studio(page, port: int, project_id: str) -> None:
    response = await page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
    assert response and response.status == 200
    await page.locator("#tab-editor").click()
    await page.locator("#pane-editor").wait_for(state="visible")
    await page.wait_for_function(
        "() => { const select=document.querySelector('#editor-project');"
        " return !!select && select.options.length > 0; }"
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


async def _select_clip(page, clip_id: str) -> None:
    await page.evaluate("(clipId) => window.filmStudioSelectClip(clipId)", clip_id)
    await page.wait_for_function(
        "(clipId) => document.querySelector('#fs-inspector [data-clip-form-id]')"
        "?.getAttribute('data-clip-form-id') === clipId",
        arg=clip_id, timeout=10000,
    )
    await page.locator("#fs-apply-clip-inspector").wait_for(state="visible", timeout=10000)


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


def _grade(project_id: str, clip_id: str = "i1") -> dict | None:
    state = fd.read_project_film(project_id)
    clip = next(clip for track in state["doc"]["tracks"]
                for clip in track["clips"] if clip["id"] == clip_id)
    raw = clip["attrs"].get("data-film-grade")
    return json.loads(raw) if raw else None


def _raw_grade(project_id: str, clip_id: str = "i1") -> str | None:
    state = fd.read_project_film(project_id)
    clip = next(clip for track in state["doc"]["tracks"]
                for clip in track["clips"] if clip["id"] == clip_id)
    return clip["attrs"].get("data-film-grade")


def _start(tmp_path, monkeypatch, project_id: str, film_html: str):
    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage
    project = storage / project_id
    (project / "img").mkdir(parents=True)
    buffer = io.BytesIO()
    Image.new("RGB", (16, 9), (40, 80, 120)).save(buffer, format="PNG")
    (project / "img" / "p.png").write_bytes(buffer.getvalue())
    (project / fd.FILM_NAME).write_text(film_html, encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, project


def _stop(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def test_grade_v2_controls_roundtrip_and_persist_after_reload(tmp_path, monkeypatch):
    project_id = "grade-v2-inspector-roundtrip"
    server, thread, _project = _start(tmp_path, monkeypatch, project_id, _film())

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            errors: list[str] = []
            page.on("pageerror",
                    lambda error: errors.append(str(getattr(error, "stack", "") or error)))
            try:
                await _open_studio(page, server.server_port, project_id)
                await _select_clip(page, "i1")
                for control_id in (
                    "fs-grade-vibrance", "fs-grade-highlights", "fs-grade-shadows",
                    "fs-grade-whites", "fs-grade-blacks", "fs-grade-exposure-domain",
                ):
                    assert await page.locator("#" + control_id).count() == 1, control_id
                note = await page.locator("[data-grade-domain-note='true']").inner_text()
                assert "linear" in note and "曝光" in note, note

                revision = fd.read_project_film(project_id)["rev"]
                await page.locator("#fs-grade-exposure").fill("0.5")
                await page.locator("#fs-grade-contrast").fill("1.2")
                await page.locator("#fs-grade-temperature").fill("10")
                await page.locator("#fs-grade-tint").fill("-5")
                await page.locator("#fs-grade-saturation").fill("0.8")
                await page.locator("#fs-grade-vibrance").fill("20")
                await page.locator("#fs-grade-highlights").fill("10")
                await page.locator("#fs-grade-shadows").fill("-10")
                await page.locator("#fs-grade-whites").fill("5")
                await page.locator("#fs-grade-blacks").fill("-5")
                await page.select_option("#fs-grade-exposure-domain", value="linear")
                await page.locator("#fs-apply-clip-inspector").click()
                await _wait_revision(page, project_id, revision)

                grade = _grade(project_id)
                assert grade is not None
                assert grade["version"] == 2
                assert grade["space"] == "rec709"
                assert grade["exposure_domain"] == "linear"
                assert grade["lut"] is None
                assert grade["basic"] == {
                    "exposure_ev": 0.5, "contrast": 1.2, "temperature_shift": 10.0,
                    "tint_shift": -5.0, "saturation": 0.8, "vibrance": 20.0,
                    "highlights": 10.0, "shadows": -10.0, "whites": 5.0, "blacks": -5.0,
                }, grade

                # The served Film Runtime (inside the preview iframe, not a mock)
                # must accept the emitted v2 document unchanged.
                await page.wait_for_function(
                    "() => !!document.querySelector('#fs-preview-composition')"
                    "?.contentWindow?.FilmGrade?.parseGrade",
                    timeout=10000,
                )
                runtime_grade = await page.evaluate("""(raw) => {
                  const win = document.querySelector('#fs-preview-composition').contentWindow;
                  try {
                    const parsed = win.FilmGrade.parseGrade(raw);
                    return {
                      version: parsed.version,
                      domain: parsed.exposure_domain,
                      keys: Object.keys(parsed.basic).sort(),
                    };
                  } catch (error) {
                    return {error: String(error && error.message || error)};
                  }
                }""", json.dumps(grade))
                assert runtime_grade == {
                    "version": 2,
                    "domain": "linear",
                    "keys": sorted([
                        "exposure_ev", "contrast", "temperature_shift", "tint_shift",
                        "saturation", "vibrance", "highlights", "shadows", "whites", "blacks",
                    ]),
                }, runtime_grade

                # Full page reload: the inspector must reparse the persisted v2 grade.
                await _open_studio(page, server.server_port, project_id)
                await _select_clip(page, "i1")
                editor = page.locator("[data-film-grade-editor='true']")
                assert await editor.get_attribute("data-grade-version") == "2"
                assert await editor.get_attribute("data-grade-supported") == "true"
                values = await page.evaluate("""() => {
                  const ids = ['fs-grade-exposure','fs-grade-contrast','fs-grade-temperature',
                    'fs-grade-tint','fs-grade-saturation','fs-grade-vibrance',
                    'fs-grade-highlights','fs-grade-shadows','fs-grade-whites','fs-grade-blacks'];
                  const result = {};
                  for (const id of ids) result[id] = document.getElementById(id).value;
                  result.domain = document.getElementById('fs-grade-exposure-domain').value;
                  return result;
                }""")
                assert values == {
                    "fs-grade-exposure": "0.5", "fs-grade-contrast": "1.2",
                    "fs-grade-temperature": "10", "fs-grade-tint": "-5",
                    "fs-grade-saturation": "0.8", "fs-grade-vibrance": "20",
                    "fs-grade-highlights": "10", "fs-grade-shadows": "-10",
                    "fs-grade-whites": "5", "fs-grade-blacks": "-5",
                    "domain": "linear",
                }, values
                assert not errors, errors
            finally:
                await browser.close()

    try:
        asyncio.run(scenario())
    finally:
        _stop(server, thread)


def test_v1_project_stays_v1_until_v2_control_and_collapses(tmp_path, monkeypatch):
    project_id = "grade-v2-inspector-lazy"
    v1_grade = json.dumps(
        {"version": 1, "space": "rec709", "basic": V1_BASIC, "lut": None},
        ensure_ascii=False, separators=(",", ":"),
    )
    server, thread, _project = _start(tmp_path, monkeypatch, project_id, _film(i1_grade=v1_grade))

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            errors: list[str] = []
            page.on("pageerror",
                    lambda error: errors.append(str(getattr(error, "stack", "") or error)))
            try:
                await _open_studio(page, server.server_port, project_id)
                await _select_clip(page, "i1")
                editor = page.locator("[data-film-grade-editor='true']")
                assert await editor.get_attribute("data-grade-version") == "1"
                assert await page.locator("#fs-grade-vibrance").input_value() == "0"

                # A v1-only control change must keep the canonical document at v1.
                revision = fd.read_project_film(project_id)["rev"]
                await page.locator("#fs-grade-contrast").fill("1.2")
                await page.locator("#fs-apply-clip-inspector").click()
                await _wait_revision(page, project_id, revision)
                await _select_clip(page, "i1")
                grade = _grade(project_id)
                assert grade["version"] == 1, grade
                assert "exposure_domain" not in grade
                assert set(grade["basic"]) == set(V1_BASIC)
                assert grade["basic"]["contrast"] == 1.2

                # A v2-only control change upgrades to a complete ten-key v2 doc.
                revision = fd.read_project_film(project_id)["rev"]
                await page.locator("#fs-grade-vibrance").fill("15")
                await page.locator("#fs-apply-clip-inspector").click()
                await _wait_revision(page, project_id, revision)
                await _select_clip(page, "i1")
                grade = _grade(project_id)
                assert grade["version"] == 2, grade
                assert grade["exposure_domain"] == "display"
                assert grade["basic"]["vibrance"] == 15.0
                assert set(grade["basic"]) == {
                    "exposure_ev", "contrast", "temperature_shift", "tint_shift",
                    "saturation", "vibrance", "highlights", "shadows", "whites", "blacks",
                }

                # Returning the v2-only controls to neutral collapses back to v1.
                revision = fd.read_project_film(project_id)["rev"]
                await page.locator("#fs-grade-vibrance").fill("0")
                await page.locator("#fs-apply-clip-inspector").click()
                await _wait_revision(page, project_id, revision)
                await _select_clip(page, "i1")
                grade = _grade(project_id)
                assert grade["version"] == 1, grade
                assert set(grade["basic"]) == set(V1_BASIC)
                assert grade["basic"]["contrast"] == 1.2

                # Neutral removal clears every field, including the v2-only ones.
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
        _stop(server, thread)


def test_unsupported_grade_version_shows_error_and_never_falls_back(tmp_path, monkeypatch):
    project_id = "grade-v2-inspector-unsupported"
    unsupported = '{"version":3,"basic":{"exposure_ev":0.5}}'
    malformed = '{"version":1,'
    server, thread, project = _start(tmp_path, monkeypatch, project_id, _film())

    # The production load path rejects an unloadable Grade instead of defaulting
    # it to v1. This sibling project proves that contract without touching the
    # valid project the browser has open.
    unloadable = project.parent / "grade-v2-inspector-unloadable"
    (unloadable / "img").mkdir(parents=True)
    shutil.copyfile(project / "img" / "p.png", unloadable / "img" / "p.png")
    (unloadable / fd.FILM_NAME).write_text(_film(i1_grade=unsupported), encoding="utf-8")

    async def inject_grade(page, clip_id: str, raw: str) -> None:
        await page.evaluate("""({clipId, rawGrade}) => {
          const store = window.filmStudioStore;
          const film = structuredClone(store.getSnapshot().film);
          const clip = (film.tracks || [])
            .flatMap(track => Array.isArray(track.clips) ? track.clips : [])
            .find(item => item.id === clipId);
          if (!clip) throw new Error('clip not found: ' + clipId);
          clip.attrs = clip.attrs || {};
          clip.attrs['data-film-grade'] = rawGrade;
          store.setField('film', film);
        }""", {"clipId": clip_id, "rawGrade": raw})

    async def in_memory_grade(page, clip_id: str):
        return await page.evaluate("""(clipId) => {
          const film = window.filmStudioStore.getSnapshot().film;
          const clip = (film.tracks || [])
            .flatMap(track => Array.isArray(track.clips) ? track.clips : [])
            .find(item => item.id === clipId);
          return (clip && clip.attrs && clip.attrs['data-film-grade']) || null;
        }""", clip_id)

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            errors: list[str] = []
            page.on("pageerror",
                    lambda error: errors.append(str(getattr(error, "stack", "") or error)))
            try:
                await _open_studio(page, server.server_port, project_id)

                unloadable_response = await page.request.get(
                    f"http://127.0.0.1:{server.server_port}/api/editor/film"
                    f"?project_id=grade-v2-inspector-unloadable"
                )
                assert unloadable_response.status == 422, (
                    unloadable_response.status, (await unloadable_response.text())[:500])

                # Feed the same unsupported string through the in-memory film
                # state; the Inspector must show its explicit error state.
                await inject_grade(page, "i1", unsupported)
                await _select_clip(page, "i1")
                await page.locator("[data-grade-error='true']").wait_for(
                    state="visible", timeout=10000)
                message = await page.locator("[data-grade-error='true']").inner_text()
                assert "不支持" in message and "3" in message, message
                editor = page.locator("[data-film-grade-editor='true']")
                assert await editor.get_attribute("data-grade-version") == "unsupported"
                assert await editor.get_attribute("data-grade-supported") == "false"
                assert await page.locator("#fs-grade-exposure").is_disabled()
                assert await page.locator("#fs-grade-vibrance").is_disabled()
                assert await in_memory_grade(page, "i1") == unsupported

                # Applying must not silently rewrite the unsupported attribute
                # as a v1 default, either in memory or in film.html.
                await page.locator("#fs-apply-clip-inspector").click()
                await page.wait_for_timeout(300)
                assert await in_memory_grade(page, "i1") == unsupported
                assert _raw_grade(project_id, "i1") is None

                await inject_grade(page, "i2", malformed)
                await _select_clip(page, "i2")
                await page.locator("[data-grade-error='true']").wait_for(
                    state="visible", timeout=10000)
                message = await page.locator("[data-grade-error='true']").inner_text()
                assert "JSON" in message, message
                assert await in_memory_grade(page, "i2") == malformed
                assert _raw_grade(project_id, "i2") is None
                assert not errors, errors
            finally:
                await browser.close()

    try:
        asyncio.run(scenario())
    finally:
        _stop(server, thread)


def test_grade_batch_buttons_call_global_bridge_with_clip_context(tmp_path, monkeypatch):
    project_id = "grade-v2-inspector-bridge"
    server, thread, _project = _start(tmp_path, monkeypatch, project_id, _film())

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            errors: list[str] = []
            page.on("pageerror",
                    lambda error: errors.append(str(getattr(error, "stack", "") or error)))
            try:
                await _open_studio(page, server.server_port, project_id)
                assert await page.evaluate("""() => [
                  'filmStudioCopyGrade','filmStudioPasteGrade',
                  'filmStudioApplyGradeToSelected','filmStudioGradeClipboardState',
                ].every(name => typeof window[name] === 'function')""")

                await page.evaluate("""() => {
                  window.__gradeCalls = [];
                  window.filmStudioCopyGrade = (clipId) => {
                    window.__gradeCalls.push({fn: 'copy', source: clipId});
                    return true;
                  };
                  window.filmStudioPasteGrade = async (targetIds) => {
                    window.__gradeCalls.push({
                      fn: 'paste', targets: Array.isArray(targetIds) ? targetIds : null});
                    return true;
                  };
                  window.filmStudioApplyGradeToSelected = async (sourceClipId) => {
                    window.__gradeCalls.push({fn: 'apply', source: sourceClipId});
                    return true;
                  };
                }""")

                await _select_clip(page, "i1")
                await page.locator("#fs-grade-copy").click()
                await page.locator("#fs-grade-paste").click()
                await page.locator("#fs-grade-apply-selected").click()
                await page.wait_for_function("() => window.__gradeCalls.length === 3")
                calls = await page.evaluate("() => window.__gradeCalls")
                assert calls == [
                    {"fn": "copy", "source": "i1"},
                    {"fn": "paste", "targets": None},
                    {"fn": "apply", "source": "i1"},
                ], calls

                # The source id follows the inspected clip rather than a stale selection.
                await page.evaluate("() => { window.__gradeCalls = []; }")
                await _select_clip(page, "i2")
                await page.locator("#fs-grade-copy").click()
                await page.locator("#fs-grade-apply-selected").click()
                await page.wait_for_function("() => window.__gradeCalls.length === 2")
                calls = await page.evaluate("() => window.__gradeCalls")
                assert calls == [
                    {"fn": "copy", "source": "i2"},
                    {"fn": "apply", "source": "i2"},
                ], calls
                assert not errors, errors
            finally:
                await browser.close()

    try:
        asyncio.run(scenario())
    finally:
        _stop(server, thread)
