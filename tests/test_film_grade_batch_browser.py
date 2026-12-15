"""Real Chromium contract for the Studio Grade copy/paste batch bridge."""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image
from playwright.async_api import async_playwright

from video_director import film_document as fd
from video_director.project_lock import project_lock

SRC_TEXT = fd._normalize_grade({
    "version": 1,
    "space": "rec709",
    "basic": {
        "exposure_ev": 0.5, "contrast": 1.2, "temperature_shift": 10.0,
        "tint_shift": -5.0, "saturation": 0.8,
    },
    "lut": {"asset_id": "lut-look", "strength": 0.5},
})
OTHER_TEXT = fd._normalize_grade({
    "version": 1,
    "basic": {"exposure_ev": -1.0, "saturation": 0.5},
    "lut": {"asset_id": "lut-other", "strength": 1.0},
})
assert SRC_TEXT and OTHER_TEXT

V2_BASIC_DEFAULTS = {
    "exposure_ev": 0.0, "contrast": 1.0, "temperature_shift": 0.0,
    "tint_shift": 0.0, "saturation": 1.0, "vibrance": 0.0,
    "highlights": 0.0, "shadows": 0.0, "whites": 0.0, "blacks": 0.0,
}
V2_TEXT = fd._normalize_grade({
    "version": 2,
    "space": "rec709",
    "exposure_domain": "linear",
    "basic": {
        **V2_BASIC_DEFAULTS,
        "exposure_ev": 0.7, "contrast": 1.1, "temperature_shift": 8.0,
        "tint_shift": -3.0, "saturation": 1.2, "vibrance": 15.0,
        "highlights": -10.0, "shadows": 12.0, "whites": 5.0, "blacks": -4.0,
    },
    "lut": {"asset_id": "lut-look", "strength": 0.4},
})
assert V2_TEXT and json.loads(V2_TEXT)["version"] == 2
assert set(json.loads(V2_TEXT)["basic"]) == set(V2_BASIC_DEFAULTS)

V2_NEUTRAL_RAW = json.dumps({
    "version": 2, "space": "rec709", "exposure_domain": "display",
    "basic": V2_BASIC_DEFAULTS, "lut": None,
}, sort_keys=True, separators=(",", ":"))
V2_COLLAPSE_RAW = json.dumps({
    "version": 2, "space": "rec709", "exposure_domain": "display",
    "basic": {**V2_BASIC_DEFAULTS, "exposure_ev": 0.4}, "lut": None,
}, sort_keys=True, separators=(",", ":"))
V1_COLLAPSED_TEXT = fd._normalize_grade({
    "version": 1, "basic": {"exposure_ev": 0.4},
})
assert V1_COLLAPSED_TEXT and json.loads(V1_COLLAPSED_TEXT)["version"] == 1

LUT_TEXT = "LUT_1D_SIZE 2\n0 0 0\n1 1 1\n"
LUT_OTHER_TEXT = "LUT_1D_SIZE 2\n0 0 0\n0.5 0.5 0.5\n"

FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=320,height=180"></head>
<body>
<section id="video-track" data-label="video">
<video id="v1" src="media/a.mp4#t=0,4" at="0"{v1}></video>
<video id="v2" src="media/a.mp4#t=0,4" at="4"{v2}></video>
<video id="v3" src="media/a.mp4#t=0,4" at="8"></video>
<video id="v-locked" src="media/a.mp4#t=0,4" at="12" data-clip-locked></video>
<video id="v2src" src="media/a.mp4#t=0,4" at="16"{v2src}></video>
</section>
<section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,4" at="0"{i1}>
<img id="i2" src="img/p.png#t=0,4" at="4">
<img id="v2neutral" src="img/p.png#t=0,4" at="8"{v2neutral}>
<img id="v2collapse" src="img/p.png#t=0,4" at="12"{v2collapse}>
</section>
<section id="audio-track" data-label="audio">
<audio id="a1" src="media/a.mp4#t=0,4" at="0"></audio>
</section>
<section id="locked-track" data-label="locked" locked>
<img id="i-locked" src="img/p.png#t=0,4" at="8">
</section>
</body></html>'''


def _attr(grade: str | None) -> str:
    return "" if grade is None else f" data-film-grade='{grade}'"


def _film() -> str:
    return FILM.format(
        v1=_attr(SRC_TEXT), v2=_attr(OTHER_TEXT), i1=_attr(OTHER_TEXT),
        v2src=_attr(V2_TEXT), v2neutral=_attr(V2_NEUTRAL_RAW),
        v2collapse=_attr(V2_COLLAPSE_RAW),
    )


def _lut_entries() -> list[dict]:
    return [
        {"id": "lut-look", "type": "lut", "file": "assets/luts/look.cube",
         "name": "look.cube", "sha256": hashlib.sha256(LUT_TEXT.encode()).hexdigest()},
        {"id": "lut-other", "type": "lut", "file": "assets/luts/other.cube",
         "name": "other.cube", "sha256": hashlib.sha256(LUT_OTHER_TEXT.encode()).hexdigest()},
    ]


def _write_manifest(project: Path, entries: list[dict]) -> None:
    with project_lock(project.name):
        (project / "assets" / "manifest.json").write_text(
            json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")


def _clip_grade(project_id: str, clip_id: str) -> str | None:
    state = fd.read_project_film(project_id)
    clip = next(clip for track in state["doc"]["tracks"]
                for clip in track["clips"] if clip["id"] == clip_id)
    return clip["attrs"].get("data-film-grade")


def _revision(project_id: str) -> str:
    return fd.read_project_film(project_id)["rev"]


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
    await page.locator('#fs-timeline .fs-clip[data-clip="v1"]').wait_for(state="visible")


async def _select(page, ids: list[str]) -> None:
    await page.evaluate("""(ids) => {
      window.filmStudioStore.setValue('selectedIds', ids);
      window.filmStudioStore.setValue('selectedId', ids[0] || '');
    }""", ids)
    await page.wait_for_function(
        "(ids) => { const state=window.filmStudioSelectionState();"
        " return JSON.stringify(state.selectedIds)===JSON.stringify(ids); }",
        arg=ids, timeout=10000,
    )


async def _run(tmp_path, monkeypatch, project_id: str, scenario) -> None:
    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project = storage / project_id
    (project / "media").mkdir(parents=True)
    (project / "img").mkdir(parents=True)
    (project / "assets" / "luts").mkdir(parents=True)
    (project / "media" / "a.mp4").write_bytes(b"")
    image = Image.new("RGB", (16, 9), (40, 80, 120))
    image.save(project / "img" / "p.png", format="PNG")
    (project / "assets" / "luts" / "look.cube").write_bytes(LUT_TEXT.encode("utf-8"))
    (project / "assets" / "luts" / "other.cube").write_bytes(LUT_OTHER_TEXT.encode("utf-8"))
    _write_manifest(project, _lut_entries())
    (project / fd.FILM_NAME).write_text(_film(), encoding="utf-8")

    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            errors: list[str] = []
            page.on("pageerror",
                    lambda error: errors.append(str(getattr(error, "stack", "") or error)))
            try:
                await _open_studio(page, server.server_port, project_id)
                await scenario(page, project, errors)
                assert not errors, errors
            finally:
                await browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_copy_paste_full_grade_is_one_revision_and_one_undo_redo(tmp_path, monkeypatch):
    project_id = "grade-batch-basic"

    async def scenario(page, project: Path, errors):
        assert await page.evaluate("() => window.filmStudioCopyGrade('v1')") is True
        state = await page.evaluate("() => window.filmStudioGradeClipboardState()")
        assert state == {
            "projectId": project_id, "hasClipboard": True,
            "hasGrade": True, "grade": SRC_TEXT,
        }, state

        edit_requests: list[str] = []
        page.on("request", lambda request: edit_requests.append(request.url)
                if "/api/editor/film/edit" in request.url else None)

        await _select(page, ["v2", "i1"])
        before_rev = _revision(project_id)
        assert await page.evaluate("() => window.filmStudioPasteGrade()") is True
        after_rev = _revision(project_id)
        assert edit_requests and len(edit_requests) == 1, edit_requests
        assert after_rev != before_rev
        assert _clip_grade(project_id, "v2") == SRC_TEXT
        assert _clip_grade(project_id, "i1") == SRC_TEXT
        assert _clip_grade(project_id, "v3") is None

        # The whole batch is exactly one Undo/Redo entry.
        assert await page.evaluate("() => window.filmStudioUndo()") is None
        assert _revision(project_id) == before_rev
        assert _clip_grade(project_id, "v2") == OTHER_TEXT
        assert _clip_grade(project_id, "i1") == OTHER_TEXT
        assert await page.evaluate("() => window.filmStudioRedo()") is None
        assert _revision(project_id) == after_rev
        assert _clip_grade(project_id, "v2") == SRC_TEXT
        assert _clip_grade(project_id, "i1") == SRC_TEXT

        # applyGradeToSelected: copy source + write selected targets in one request.
        assert await page.evaluate("() => window.filmStudioUndo()") is None
        await _select(page, ["i2"])
        edit_requests.clear()
        assert await page.evaluate(
            "() => window.filmStudioApplyGradeToSelected('v1')") is True
        assert len(edit_requests) == 1, edit_requests
        assert _clip_grade(project_id, "i2") == SRC_TEXT
        assert _clip_grade(project_id, "v2") == OTHER_TEXT

    asyncio.run(_run(tmp_path, monkeypatch, project_id, scenario))


def test_neutral_grade_copy_removes_target_attribute(tmp_path, monkeypatch):
    project_id = "grade-batch-neutral"

    async def scenario(page, project: Path, errors):
        assert await page.evaluate("() => window.filmStudioCopyGrade('v3')") is True
        state = await page.evaluate("() => window.filmStudioGradeClipboardState()")
        assert state == {
            "projectId": project_id, "hasClipboard": True,
            "hasGrade": False, "grade": None,
        }, state

        await _select(page, ["v2", "i1"])
        before = project.joinpath(fd.FILM_NAME).read_bytes()
        before_rev = _revision(project_id)
        assert await page.evaluate("() => window.filmStudioPasteGrade()") is True
        assert _revision(project_id) != before_rev
        assert _clip_grade(project_id, "v2") is None
        assert _clip_grade(project_id, "i1") is None
        assert _clip_grade(project_id, "v1") == SRC_TEXT

        assert await page.evaluate("() => window.filmStudioUndo()") is None
        assert _revision(project_id) == before_rev
        assert project.joinpath(fd.FILM_NAME).read_bytes() == before
        assert await page.evaluate("() => window.filmStudioRedo()") is None
        assert _clip_grade(project_id, "v2") is None

    asyncio.run(_run(tmp_path, monkeypatch, project_id, scenario))


def test_v2_grade_roundtrip_and_neutral_collapse(tmp_path, monkeypatch):
    project_id = "grade-batch-v2"

    async def scenario(page, project: Path, errors):
        edit_requests: list[str] = []
        page.on("request", lambda request: edit_requests.append(request.url)
                if "/api/editor/film/edit" in request.url else None)

        # Full v2 payload (ten-key Basic + exposure_domain + LUT) roundtrips byte-exact.
        assert await page.evaluate("() => window.filmStudioCopyGrade('v2src')") is True
        state = await page.evaluate("() => window.filmStudioGradeClipboardState()")
        assert state["grade"] == V2_TEXT and state["hasGrade"] is True, state

        await _select(page, ["v2", "i1"])
        before_rev = _revision(project_id)
        assert await page.evaluate("() => window.filmStudioPasteGrade()") is True
        after_rev = _revision(project_id)
        assert after_rev != before_rev
        assert len(edit_requests) == 1, edit_requests
        assert _clip_grade(project_id, "v2") == V2_TEXT
        assert _clip_grade(project_id, "i1") == V2_TEXT
        payload = json.loads(V2_TEXT)
        assert payload["version"] == 2
        assert payload["exposure_domain"] == "linear"
        assert set(payload["basic"]) == set(V2_BASIC_DEFAULTS)

        assert await page.evaluate("() => window.filmStudioUndo()") is None
        assert _revision(project_id) == before_rev
        assert _clip_grade(project_id, "v2") == OTHER_TEXT
        assert await page.evaluate("() => window.filmStudioRedo()") is None
        assert _revision(project_id) == after_rev
        assert _clip_grade(project_id, "v2") == V2_TEXT

        # Neutral v2 (all v2-only controls neutral, display domain) removes the attribute.
        assert await page.evaluate("() => window.filmStudioCopyGrade('v2neutral')") is True
        assert (await page.evaluate(
            "() => window.filmStudioGradeClipboardState()"))["grade"] == V2_NEUTRAL_RAW
        await _select(page, ["v2src", "i1"])
        neutral_rev = _revision(project_id)
        assert await page.evaluate("() => window.filmStudioPasteGrade()") is True
        assert _revision(project_id) != neutral_rev
        assert _clip_grade(project_id, "v2src") is None
        assert _clip_grade(project_id, "i1") is None
        assert await page.evaluate("() => window.filmStudioUndo()") is None
        assert _clip_grade(project_id, "v2src") == V2_TEXT
        assert _clip_grade(project_id, "i1") == V2_TEXT

        # v2 with neutral v2-only controls but non-neutral v1 Basic collapses to v1.
        assert await page.evaluate("() => window.filmStudioCopyGrade('v2collapse')") is True
        await _select(page, ["i2"])
        neutral = _revision(project_id)
        assert await page.evaluate("() => window.filmStudioPasteGrade()") is True
        assert _revision(project_id) != neutral
        assert _clip_grade(project_id, "i2") == V1_COLLAPSED_TEXT

    asyncio.run(_run(tmp_path, monkeypatch, project_id, scenario))


def test_paste_rejects_whole_batch_on_any_invalid_target_or_lut_or_revision(
        tmp_path, monkeypatch):
    project_id = "grade-batch-reject"

    async def scenario(page, project: Path, errors):
        film_path = project / fd.FILM_NAME
        clip_probe = (
            "() => { const film=window.filmStudioStore.getSnapshot().film;"
            " const clip=film&&(film.tracks||[]).flatMap(t=>t.clips||[])"
            ".find(c=>c.id==='v1'); return "
        )

        async def reload_until(condition: str) -> None:
            await page.evaluate("() => window.filmStudioLoad(true)")
            await page.wait_for_function(clip_probe + condition + "; }", timeout=10000)

        # Source validation: a copied Grade must resolve its LUT in the project.
        original_manifest = _lut_entries()
        _write_manifest(project, [entry for entry in original_manifest
                                  if entry["id"] != "lut-look"])
        await reload_until("!!clip && !clip.grade_lut_url")
        before_rev, before_text = _revision(project_id), film_path.read_bytes()
        assert await page.evaluate("() => window.filmStudioCopyGrade('v1')") is False
        assert _revision(project_id) == before_rev
        assert film_path.read_bytes() == before_text
        _write_manifest(project, original_manifest)
        await reload_until("!!clip && !!clip.grade_lut_url")
        assert await page.evaluate("() => window.filmStudioCopyGrade('v1')") is True

        edit_requests: list[str] = []
        page.on("request", lambda request: edit_requests.append(request.url)
                if "/api/editor/film/edit" in request.url else None)

        async def reject(ids=None, expect_fragment: str = "") -> None:
            before_rev, before_text = _revision(project_id), film_path.read_bytes()
            if ids is None:
                result = await page.evaluate("() => window.filmStudioPasteGrade()")
            else:
                result = await page.evaluate(
                    "(ids) => window.filmStudioPasteGrade(ids)", ids)
            assert result is False, (ids, result)
            assert _revision(project_id) == before_rev
            assert film_path.read_bytes() == before_text
            if expect_fragment:
                banner = await page.locator("#film-studio-alert").inner_text()
                assert expect_fragment in banner, banner

        await _select(page, ["v2", "i1"])
        await reject(["ghost"], "不存在")
        await reject(["a1"], "video/img")
        await reject(["v-locked"], "已锁定")
        await reject(["i-locked"], "已锁定")
        await reject([f"ghost-{index}" for index in range(201)], "200")
        assert edit_requests == [], edit_requests

        # Missing LUT asset: the clipboard was copied while the LUT existed.
        _write_manifest(project, [entry for entry in original_manifest
                                  if entry["id"] != "lut-look"])
        await reject(["v2"], "不在项目素材清单")
        # sha256 mismatch between copy time and paste time.
        corrupted = [dict(entry) for entry in original_manifest]
        corrupted[0]["sha256"] = "0" * 64
        _write_manifest(project, corrupted)
        await reject(["v2"], "sha256")
        _write_manifest(project, original_manifest)
        assert edit_requests == [], edit_requests

        # A valid paste still works after every rejection.
        assert await page.evaluate("() => window.filmStudioPasteGrade(['v2'])") is True
        assert _clip_grade(project_id, "v2") == SRC_TEXT
        assert len(edit_requests) == 1, edit_requests

        # Clipboard is bound to its source project.
        original_project = await page.evaluate(
            "() => window.filmStudioGradeClipboardState().projectId")
        await page.evaluate("() => window.filmStudioStore.setValue('projectId', 'other-project')")
        await reject(["v2"], "另一个项目")
        assert await page.evaluate(
            "() => window.filmStudioGradeClipboardState().projectId") == original_project
        await page.evaluate(
            "(pid) => window.filmStudioStore.setValue('projectId', pid)", project_id)

        # Stale revision: the edit request is refused with zero writes.
        before_rev, before_text = _revision(project_id), film_path.read_bytes()
        await page.evaluate(
            "() => window.filmStudioStore.setValue('revision', 'stale-revision')")
        assert await page.evaluate(
            "() => window.filmStudioPasteGrade(['v2'])") is False
        assert _revision(project_id) == before_rev
        assert film_path.read_bytes() == before_text

    asyncio.run(_run(tmp_path, monkeypatch, project_id, scenario))
