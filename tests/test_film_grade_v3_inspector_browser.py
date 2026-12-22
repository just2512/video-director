"""Real Chromium contract for the Grade v3 Color Workbench inspector UI."""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import io
import json
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image
from playwright.async_api import async_playwright

from video_director import film_document as fd
from video_director.project_lock import project_lock

V3_BASIC_DEFAULTS = {
    "exposure_ev": 0.0, "contrast": 1.0, "temperature_shift": 0.0,
    "tint_shift": 0.0, "saturation": 1.0, "vibrance": 0.0,
    "highlights": 0.0, "shadows": 0.0, "whites": 0.0, "blacks": 0.0,
}
WHEEL_DEFAULTS = {
    "lift": {"r": 0.0, "g": 0.0, "b": 0.0, "m": 0.0},
    "gamma": {"r": 1.0, "g": 1.0, "b": 1.0, "m": 1.0},
    "gain": {"r": 1.0, "g": 1.0, "b": 1.0, "m": 1.0},
}
CURVE_NAMES = ("master", "red", "green", "blue")
HSL_BANDS = ("red", "orange", "yellow", "green", "cyan", "blue", "purple", "magenta")
HSL_RANGES = {
    "hue": (-180, 180),
    "saturation": (-100, 100),
    "lightness": (-100, 100),
}
IDENTITY_CURVES = {name: [[0.0, 0.0], [1.0, 1.0]] for name in CURVE_NAMES}
ZERO_HSL = {
    band: {"hue": 0.0, "saturation": 0.0, "lightness": 0.0}
    for band in HSL_BANDS
}

LUT_TEXT = "LUT_1D_SIZE 2\n0 0 0\n1 1 1\n"


def _v3_doc(**overrides) -> dict:
    value = {
        "version": 3,
        "space": "rec709",
        "exposure_domain": "display",
        "basic": dict(V3_BASIC_DEFAULTS),
        "wheels": {name: dict(channels) for name, channels in WHEEL_DEFAULTS.items()},
        "curves": {name: [list(point) for point in points]
                   for name, points in IDENTITY_CURVES.items()},
        "hsl": {band: dict(fields) for band, fields in ZERO_HSL.items()},
        "lut": None,
    }
    value.update(overrides)
    return value


def _grade_json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _film(clips: list[tuple[str, str | None]] | None = None) -> str:
    entries = clips or [("i1", None), ("i2", None)]
    lines = []
    for index, (clip_id, grade) in enumerate(entries):
        attr = "" if grade is None else " data-film-grade='" + grade + "'"
        lines.append(
            f'<img id="{clip_id}" src="img/p.png#t=0,4" at="{index * 4}"{attr}\n'
            ' style="left:0px;top:0px;width:320px;height:180px;object-fit:contain">'
        )
    return (
        '<!doctype html>\n'
        '<html><head><meta charset="utf-8"><meta name="viewport" content="width=320,height=180"></head>\n'
        '<body><section id="image-track" data-label="image">\n'
        + "\n".join(lines)
        + '\n</section></body></html>'
    )


def _write_manifest(project: Path, entries: list[dict]) -> None:
    with project_lock(project.name):
        (project / "assets" / "manifest.json").write_text(
            json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")


def _lut_entries() -> list[dict]:
    return [{
        "id": "lut-look", "type": "lut", "file": "assets/luts/look.cube",
        "name": "look.cube", "sha256": hashlib.sha256(LUT_TEXT.encode()).hexdigest(),
    }]


def _start(tmp_path, monkeypatch, project_id: str, film_html: str, *, with_lut: bool = False):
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
    if with_lut:
        (project / "assets" / "luts").mkdir(parents=True)
        (project / "assets" / "luts" / "look.cube").write_bytes(LUT_TEXT.encode("utf-8"))
        _write_manifest(project, _lut_entries())
    (project / fd.FILM_NAME).write_text(film_html, encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, project


def _stop(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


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


async def _select_many(page, ids: list[str]) -> None:
    await page.evaluate("""(ids) => {
      window.filmStudioStore.setValue('selectedIds', ids);
      window.filmStudioStore.setValue('selectedId', ids[0] || '');
    }""", ids)
    await page.wait_for_function(
        "(ids) => { const state=window.filmStudioSelectionState();"
        " return JSON.stringify(state.selectedIds)===JSON.stringify(ids); }",
        arg=ids, timeout=10000,
    )


async def _wait_revision(page, project_id: str, previous: str, timeout: float = 15.0) -> None:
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
    raw = _raw_grade(project_id, clip_id)
    return json.loads(raw) if raw else None


def _raw_grade(project_id: str, clip_id: str = "i1") -> str | None:
    state = fd.read_project_film(project_id)
    clip = next(clip for track in state["doc"]["tracks"]
                for clip in track["clips"] if clip["id"] == clip_id)
    return clip["attrs"].get("data-film-grade")


async def _with_page(server, project_id: str, scenario) -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        page = await browser.new_page(viewport={"width": 1440, "height": 1100})
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(getattr(error, "stack", "") or error)))
        try:
            await _open_studio(page, server.server_port, project_id)
            await scenario(page, errors)
            assert not errors, errors
        finally:
            await browser.close()


async def _curve_points(page, curve: str) -> list[dict]:
    return await page.evaluate("""(curve) => [...document.querySelectorAll(
      `[data-grade-curve="${curve}"] [data-grade-curve-point]`)].map(el => ({
        x: Number(el.getAttribute('data-curve-x')),
        y: Number(el.getAttribute('data-curve-y')),
      }))""", curve)


def test_grade_v3_wheels_drag_numeric_persist_and_reload(tmp_path, monkeypatch):
    project_id = "grade-v3-wheels"
    server, thread, _project = _start(tmp_path, monkeypatch, project_id, _film())

    async def scenario(page, errors):
        await _select_clip(page, "i1")
        for wheel, (low, high) in {"lift": (-1, 1), "gamma": (0.01, 4), "gain": (0, 4)}.items():
            assert await page.locator(f'[data-grade-wheel="{wheel}"]').count() == 1
            for channel in "rgbm":
                control = page.locator(f"#fs-grade-{wheel}-{channel}")
                assert await control.count() == 1
                assert await control.get_attribute("min") == str(low)
                assert await control.get_attribute("max") == str(high)

        # Drag the lift wheel pad right of center: r rises, all channels stay in range.
        pad = page.locator('[data-grade-wheel="lift"]')
        await pad.scroll_into_view_if_needed()
        box = await pad.bounding_box()
        assert box
        center_x = box["x"] + box["width"] / 2
        center_y = box["y"] + box["height"] / 2
        await page.mouse.move(center_x, center_y)
        await page.mouse.down()
        await page.mouse.move(box["x"] + box["width"] * 0.82, center_y, steps=5)
        await page.mouse.up()
        lift_r = float(await page.locator("#fs-grade-lift-r").input_value())
        assert 0 < lift_r <= 1, lift_r
        for channel in "rgbm":
            value = float(await page.locator(f"#fs-grade-lift-{channel}").input_value())
            assert -1 <= value <= 1, (channel, value)
        context = page.locator("[data-grade-wheel-context]")
        assert await context.get_attribute("data-grade-wheel-context") == "lift"
        context_text = await context.inner_text()
        assert "Lift" in context_text and "R " in context_text, context_text

        # Double-click resets that wheel to contract defaults, even off-center.
        await pad.dblclick(position={"x": box["width"] * 0.85, "y": box["height"] * 0.5})
        for channel in "rgbm":
            assert await page.locator(f"#fs-grade-lift-{channel}").input_value() == "0"

        # Drag the gain wheel pad: gain.r changes and stays within [0, 4].
        gain_pad = page.locator('[data-grade-wheel="gain"]')
        await gain_pad.scroll_into_view_if_needed()
        gain_box = await gain_pad.bounding_box()
        assert gain_box
        await page.mouse.move(gain_box["x"] + gain_box["width"] / 2,
                              gain_box["y"] + gain_box["height"] / 2)
        await page.mouse.down()
        await page.mouse.move(gain_box["x"] + gain_box["width"] * 0.78,
                              gain_box["y"] + gain_box["height"] / 2, steps=5)
        await page.mouse.up()
        gain_r = float(await page.locator("#fs-grade-gain-r").input_value())
        assert 1 < gain_r <= 4, gain_r

        # Direct numeric inputs for all 12 values.
        await page.locator("#fs-grade-lift-r").fill("0.25")
        await page.locator("#fs-grade-lift-m").fill("0.1")
        await page.locator("#fs-grade-gamma-g").fill("1.2")
        await page.locator("#fs-grade-gamma-m").fill("1.1")
        await page.locator("#fs-grade-gain-b").fill("1.4")
        await page.locator("#fs-grade-gain-m").fill("0.9")
        context = page.locator("[data-grade-wheel-context]")
        assert await context.get_attribute("data-grade-wheel-context") == "gain"
        assert "Gain" in await context.inner_text()
        await page.locator("#fs-grade-exposure").fill("0.5")
        await page.select_option("#fs-grade-exposure-domain", value="linear")

        revision = fd.read_project_film(project_id)["rev"]
        await page.locator("#fs-apply-clip-inspector").click()
        await _wait_revision(page, project_id, revision)

        grade = _grade(project_id, "i1")
        assert grade is not None and grade["version"] == 3, grade
        assert grade["space"] == "rec709"
        assert grade["exposure_domain"] == "linear"
        assert set(grade) == {
            "version", "space", "exposure_domain", "basic", "wheels", "curves", "hsl", "lut",
        }
        assert set(grade["basic"]) == set(V3_BASIC_DEFAULTS)
        assert grade["basic"]["exposure_ev"] == 0.5
        assert set(grade["wheels"]) == {"lift", "gamma", "gain"}
        assert grade["wheels"]["lift"] == {"r": 0.25, "g": 0.0, "b": 0.0, "m": 0.1}
        assert grade["wheels"]["gamma"] == {"r": 1.0, "g": 1.2, "b": 1.0, "m": 1.1}
        assert grade["wheels"]["gain"]["b"] == 1.4
        assert grade["wheels"]["gain"]["m"] == 0.9
        assert abs(grade["wheels"]["gain"]["r"] - gain_r) <= 1e-4
        assert 0 <= grade["wheels"]["gain"]["r"] <= 4
        assert grade["curves"] == IDENTITY_CURVES
        assert set(grade["hsl"]) == set(HSL_BANDS)
        assert all(fields == {"hue": 0.0, "saturation": 0.0, "lightness": 0.0}
                   for fields in grade["hsl"].values())
        assert grade["lut"] is None

        # Full page reload restores the persisted v3 draft and every wheel input.
        await _open_studio(page, server.server_port, project_id)
        await _select_clip(page, "i1")
        editor = page.locator("[data-film-grade-editor='true']")
        assert await editor.get_attribute("data-grade-version") == "3"
        assert await editor.get_attribute("data-grade-supported") == "true"
        for wheel in ("lift", "gamma", "gain"):
            for channel in "rgbm":
                raw_value = await page.locator(f"#fs-grade-{wheel}-{channel}").input_value()
                assert abs(float(raw_value) - grade["wheels"][wheel][channel]) <= 1e-9, (
                    wheel, channel, raw_value, grade["wheels"][wheel][channel])
        assert await page.locator("#fs-grade-exposure").input_value() == "0.5"
        assert await page.locator("#fs-grade-exposure-domain").input_value() == "linear"

    try:
        asyncio.run(_with_page(server, project_id, scenario))
    finally:
        _stop(server, thread)


def test_grade_v3_curves_click_drag_remove_reset_persist_and_reload(tmp_path, monkeypatch):
    project_id = "grade-v3-curves"
    server, thread, _project = _start(tmp_path, monkeypatch, project_id, _film())

    async def scenario(page, errors):
        await _select_clip(page, "i1")
        for name in CURVE_NAMES:
            assert await page.locator(f'[data-grade-curve="{name}"]').count() == 1

        master = page.locator('[data-grade-curve="master"]')
        await master.scroll_into_view_if_needed()
        box = await master.bounding_box()
        assert box

        # Pointer click inside the curve box adds an interior point near (0.5, 0.78).
        await page.mouse.click(box["x"] + box["width"] * 0.5,
                               box["y"] + box["height"] * 0.22)
        await page.wait_for_function(
            "() => document.querySelectorAll("
            "'[data-grade-curve=\"master\"] [data-grade-curve-point]').length === 3",
            timeout=5000,
        )
        points = await _curve_points(page, "master")
        assert len(points) == 3
        assert points[0]["x"] == 0 and points[2]["x"] == 1
        assert 0.45 <= points[1]["x"] <= 0.55, points
        assert 0.68 <= points[1]["y"] <= 0.86, points

        # Drag the interior handle to roughly (0.3, 0.4).
        handle = page.locator('[data-grade-curve="master"] [data-grade-curve-point="1"]')
        handle_box = await handle.bounding_box()
        assert handle_box
        await page.mouse.move(handle_box["x"] + handle_box["width"] / 2,
                              handle_box["y"] + handle_box["height"] / 2)
        await page.mouse.down()
        await page.mouse.move(box["x"] + box["width"] * 0.3,
                              box["y"] + box["height"] * 0.6, steps=6)
        await page.mouse.up()
        points = await _curve_points(page, "master")
        assert abs(points[1]["x"] - 0.3) < 0.04, points
        assert abs(points[1]["y"] - 0.4) < 0.04, points
        assert points[0]["x"] == 0 and points[2]["x"] == 1

        # Dragging the first endpoint changes its y but keeps x fixed at 0.
        first_handle = page.locator('[data-grade-curve="master"] [data-grade-curve-point="0"]')
        first_box = await first_handle.bounding_box()
        assert first_box
        await page.mouse.move(first_box["x"] + first_box["width"] / 2,
                              first_box["y"] + first_box["height"] / 2)
        await page.mouse.down()
        await page.mouse.move(box["x"] + box["width"] * 0.25,
                              box["y"] + box["height"] * 0.85, steps=5)
        await page.mouse.up()
        points = await _curve_points(page, "master")
        assert points[0]["x"] == 0, points
        assert 0 <= points[0]["y"] <= points[1]["y"], points
        assert points[2]["x"] == 1

        # Red curve: click adds an interior point, double-click removes it.
        red = page.locator('[data-grade-curve="red"]')
        await red.scroll_into_view_if_needed()
        red_box = await red.bounding_box()
        assert red_box
        await page.mouse.click(red_box["x"] + red_box["width"] * 0.5,
                               red_box["y"] + red_box["height"] * 0.5)
        await page.wait_for_function(
            "() => document.querySelectorAll("
            "'[data-grade-curve=\"red\"] [data-grade-curve-point]').length === 3",
            timeout=5000,
        )
        red_handle = page.locator('[data-grade-curve="red"] [data-grade-curve-point="1"]')
        await red_handle.dblclick()
        await page.wait_for_function(
            "() => document.querySelectorAll("
            "'[data-grade-curve=\"red\"] [data-grade-curve-point]').length === 2",
            timeout=5000,
        )
        assert await _curve_points(page, "red") == [{"x": 0, "y": 0}, {"x": 1, "y": 1}]

        revision = fd.read_project_film(project_id)["rev"]
        await page.locator("#fs-apply-clip-inspector").click()
        await _wait_revision(page, project_id, revision)

        grade = _grade(project_id, "i1")
        assert grade is not None and grade["version"] == 3, grade
        curves = grade["curves"]
        assert set(curves) == set(CURVE_NAMES)
        assert curves["red"] == [[0.0, 0.0], [1.0, 1.0]]
        assert curves["green"] == [[0.0, 0.0], [1.0, 1.0]]
        assert curves["blue"] == [[0.0, 0.0], [1.0, 1.0]]
        master_points = curves["master"]
        assert len(master_points) == 3
        assert master_points[0][0] == 0.0 and master_points[-1][0] == 1.0
        for index in range(1, len(master_points)):
            assert master_points[index][0] > master_points[index - 1][0]
            assert master_points[index][1] >= master_points[index - 1][1]
        for x, y in master_points:
            assert 0 <= x <= 1 and 0 <= y <= 1

        # Reload restores the persisted curve points and handles.
        await _open_studio(page, server.server_port, project_id)
        await _select_clip(page, "i1")
        assert await page.locator("[data-film-grade-editor='true']").get_attribute(
            "data-grade-version") == "3"
        restored = await _curve_points(page, "master")
        assert len(restored) == 3
        for (restored_point, persisted) in zip(restored, master_points):
            assert abs(restored_point["x"] - persisted[0]) <= 1e-6, (restored, master_points)
            assert abs(restored_point["y"] - persisted[1]) <= 1e-6, (restored, master_points)

        # Reset control restores the identity curve; with all v3 sections neutral
        # the apply removes the grade attribute.
        await page.locator('[data-grade-curve-reset="master"]').click()
        await page.wait_for_function(
            "() => document.querySelectorAll("
            "'[data-grade-curve=\"master\"] [data-grade-curve-point]').length === 2",
            timeout=5000,
        )
        assert await _curve_points(page, "master") == [
            {"x": 0, "y": 0}, {"x": 1, "y": 1}]
        revision = fd.read_project_film(project_id)["rev"]
        await page.locator("#fs-apply-clip-inspector").click()
        await _wait_revision(page, project_id, revision)
        assert _raw_grade(project_id, "i1") is None

    try:
        asyncio.run(_with_page(server, project_id, scenario))
    finally:
        _stop(server, thread)


def test_grade_v3_hsl_bands_persist_and_reload(tmp_path, monkeypatch):
    project_id = "grade-v3-hsl"
    server, thread, _project = _start(tmp_path, monkeypatch, project_id, _film())

    async def scenario(page, errors):
        await _select_clip(page, "i1")
        for band in HSL_BANDS:
            assert await page.locator(f'[data-grade-hsl-band="{band}"]').count() == 1
            for field, (low, high) in HSL_RANGES.items():
                control = page.locator(f"#fs-grade-hsl-{band}-{field}")
                assert await control.count() == 1
                assert await control.get_attribute("min") == str(low)
                assert await control.get_attribute("max") == str(high)

        await page.locator("#fs-grade-hsl-red-hue").fill("-40")
        await page.locator("#fs-grade-hsl-red-saturation").fill("30")
        await page.locator("#fs-grade-hsl-red-lightness").fill("-10")
        await page.locator("#fs-grade-hsl-blue-hue").fill("25")
        await page.locator("#fs-grade-hsl-blue-lightness").fill("15")

        revision = fd.read_project_film(project_id)["rev"]
        await page.locator("#fs-apply-clip-inspector").click()
        await _wait_revision(page, project_id, revision)

        grade = _grade(project_id, "i1")
        assert grade is not None and grade["version"] == 3, grade
        assert set(grade) == {
            "version", "space", "exposure_domain", "basic", "wheels", "curves", "hsl", "lut",
        }
        assert set(grade["hsl"]) == set(HSL_BANDS)
        assert grade["hsl"]["red"] == {"hue": -40.0, "saturation": 30.0, "lightness": -10.0}
        assert grade["hsl"]["blue"] == {"hue": 25.0, "saturation": 0.0, "lightness": 15.0}
        assert grade["hsl"]["cyan"] == {"hue": 0.0, "saturation": 0.0, "lightness": 0.0}
        assert grade["wheels"] == WHEEL_DEFAULTS
        assert grade["curves"] == IDENTITY_CURVES

        await _open_studio(page, server.server_port, project_id)
        await _select_clip(page, "i1")
        assert await page.locator("[data-film-grade-editor='true']").get_attribute(
            "data-grade-version") == "3"
        for band in HSL_BANDS:
            for field in ("hue", "saturation", "lightness"):
                raw_value = await page.locator(
                    f"#fs-grade-hsl-{band}-{field}").input_value()
                assert abs(float(raw_value) - grade["hsl"][band][field]) <= 1e-9, (
                    band, field, raw_value, grade["hsl"][band][field])

    try:
        asyncio.run(_with_page(server, project_id, scenario))
    finally:
        _stop(server, thread)


def test_grade_v3_batch_copy_paste_apply_selected_undo_redo_and_lut_reject(
        tmp_path, monkeypatch):
    project_id = "grade-v3-batch"
    lut_v3 = _v3_doc(
        wheels={
            "lift": {"r": 0.1, "g": 0.0, "b": 0.0, "m": 0.0},
            "gamma": {"r": 1.0, "g": 1.0, "b": 1.0, "m": 1.0},
            "gain": {"r": 1.0, "g": 1.0, "b": 1.0, "m": 1.0},
        },
        lut={"asset_id": "lut-look", "strength": 0.5},
    )
    lut_text = fd._normalize_grade(lut_v3)
    assert lut_text and json.loads(lut_text)["version"] == 3
    film = _film([("i1", None), ("i2", None), ("i3", None), ("i4", lut_text), ("i5", None)])
    server, thread, project = _start(tmp_path, monkeypatch, project_id, film, with_lut=True)

    async def scenario(page, errors):
        film_path = project / fd.FILM_NAME
        edit_requests: list[str] = []
        page.on("request", lambda request: edit_requests.append(request.url)
                if "/api/editor/film/edit" in request.url else None)

        # Author a v3 grade through the inspector, then copy it via the batch bridge.
        await _select_clip(page, "i1")
        await page.locator("#fs-grade-lift-r").fill("0.2")
        await page.locator("#fs-grade-hsl-yellow-hue").fill("12")
        revision = fd.read_project_film(project_id)["rev"]
        await page.locator("#fs-apply-clip-inspector").click()
        await _wait_revision(page, project_id, revision)
        source_raw = _raw_grade(project_id, "i1")
        assert source_raw is not None and json.loads(source_raw)["version"] == 3
        assert await page.evaluate("() => window.filmStudioCopyGrade('i1')") is True
        state = await page.evaluate("() => window.filmStudioGradeClipboardState()")
        assert state["hasGrade"] is True and state["grade"] == source_raw, state

        # Paste to multiple selected clips: one revision transaction.
        await _select_many(page, ["i2", "i3"])
        edit_requests.clear()
        before_rev = fd.read_project_film(project_id)["rev"]
        before_bytes = film_path.read_bytes()
        assert await page.evaluate("() => window.filmStudioPasteGrade()") is True
        after_rev = fd.read_project_film(project_id)["rev"]
        after_bytes = film_path.read_bytes()
        assert len(edit_requests) == 1, edit_requests
        assert after_rev != before_rev
        assert _raw_grade(project_id, "i2") == source_raw
        assert _raw_grade(project_id, "i3") == source_raw
        assert _raw_grade(project_id, "i4") == lut_text

        # Undo/Redo restore exact bytes in one transaction each.
        assert await page.evaluate("() => window.filmStudioUndo()") is None
        assert fd.read_project_film(project_id)["rev"] == before_rev
        assert film_path.read_bytes() == before_bytes
        assert _raw_grade(project_id, "i2") is None
        assert _raw_grade(project_id, "i3") is None
        assert await page.evaluate("() => window.filmStudioRedo()") is None
        assert fd.read_project_film(project_id)["rev"] == after_rev
        assert film_path.read_bytes() == after_bytes
        assert _raw_grade(project_id, "i2") == source_raw
        assert _raw_grade(project_id, "i3") == source_raw

        # applyGradeToSelected: copy source + write selected target in one request.
        await _select_many(page, ["i5"])
        edit_requests.clear()
        assert await page.evaluate(
            "() => window.filmStudioApplyGradeToSelected('i1')") is True
        assert len(edit_requests) == 1, edit_requests
        assert _raw_grade(project_id, "i5") == source_raw

        # Copy a v3 grade with a LUT while it resolves, then remove the LUT asset.
        await _select_clip(page, "i4")
        assert await page.evaluate("() => window.filmStudioCopyGrade('i4')") is True
        state = await page.evaluate("() => window.filmStudioGradeClipboardState()")
        assert state["grade"] == lut_text, state
        _write_manifest(project, [])
        edit_requests.clear()
        before_rev = fd.read_project_film(project_id)["rev"]
        before_bytes = film_path.read_bytes()
        await _select_many(page, ["i2"])
        assert await page.evaluate("() => window.filmStudioPasteGrade()") is False
        assert fd.read_project_film(project_id)["rev"] == before_rev
        assert film_path.read_bytes() == before_bytes
        assert edit_requests == [], edit_requests
        banner = await page.locator("#film-studio-alert").inner_text()
        assert "不在项目素材清单" in banner, banner
        assert _raw_grade(project_id, "i2") == source_raw

    try:
        asyncio.run(_with_page(server, project_id, scenario))
    finally:
        _stop(server, thread)


def test_grade_v3_neutral_sections_collapse_to_v2_v1_bytes_and_remove(
        tmp_path, monkeypatch):
    project_id = "grade-v3-neutral"
    neutral_v3 = _v3_doc(
        basic={**V3_BASIC_DEFAULTS, "exposure_ev": 0.5},
        curves={
            "master": [[0.0, 0.0], [0.5, 0.5], [1.0, 1.0]],
            "red": [[0.0, 0.0], [1.0, 1.0]],
            "green": [[0.0, 0.0], [1.0, 1.0]],
            "blue": [[0.0, 0.0], [1.0, 1.0]],
        },
    )
    initial_raw = _grade_json(neutral_v3)
    server, thread, _project = _start(
        tmp_path, monkeypatch, project_id, _film([("i1", initial_raw), ("i2", None)]))

    async def scenario(page, errors):
        await _select_clip(page, "i1")
        editor = page.locator("[data-film-grade-editor='true']")
        assert await editor.get_attribute("data-grade-version") == "3"
        assert await editor.get_attribute("data-grade-supported") == "true"
        assert await page.locator("#fs-grade-exposure").input_value() == "0.5"
        # Identity curve with an interior point still parses and counts as neutral.
        assert await page.locator(
            '[data-grade-curve="master"] [data-grade-curve-point]').count() == 3

        # Editing an existing v1 control keeps neutral v3 sections collapsing to v1 bytes.
        revision = fd.read_project_film(project_id)["rev"]
        await page.locator("#fs-grade-contrast").fill("1.2")
        await page.locator("#fs-apply-clip-inspector").click()
        await _wait_revision(page, project_id, revision)
        raw = _raw_grade(project_id, "i1")
        expected_v1 = fd._normalize_grade({
            "version": 1, "space": "rec709",
            "basic": {"exposure_ev": 0.5, "contrast": 1.2},
            "lut": None,
        })
        assert raw == expected_v1, raw
        assert json.loads(raw)["version"] == 1
        assert "wheels" not in json.loads(raw)

        # Engaging a v2-only control emits exact canonical v2 bytes.
        await _select_clip(page, "i1")
        revision = fd.read_project_film(project_id)["rev"]
        await page.locator("#fs-grade-vibrance").fill("15")
        await page.locator("#fs-apply-clip-inspector").click()
        await _wait_revision(page, project_id, revision)
        raw = _raw_grade(project_id, "i1")
        expected_v2 = fd._normalize_grade({
            "version": 2, "space": "rec709", "exposure_domain": "display",
            "basic": {**V3_BASIC_DEFAULTS, "exposure_ev": 0.5, "contrast": 1.2,
                      "vibrance": 15.0},
            "lut": None,
        })
        assert raw == expected_v2, raw
        assert json.loads(raw)["version"] == 2
        assert "wheels" not in json.loads(raw)

        # Returning everything to neutral removes the attribute entirely.
        await _select_clip(page, "i1")
        revision = fd.read_project_film(project_id)["rev"]
        await page.locator("#fs-grade-exposure").fill("0")
        await page.locator("#fs-grade-contrast").fill("1")
        await page.locator("#fs-grade-vibrance").fill("0")
        await page.locator("#fs-apply-clip-inspector").click()
        await _wait_revision(page, project_id, revision)
        assert _raw_grade(project_id, "i1") is None

    try:
        asyncio.run(_with_page(server, project_id, scenario))
    finally:
        _stop(server, thread)
