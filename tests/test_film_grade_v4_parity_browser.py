"""Preview, look and MP4 must share one ordered Grade v4 LUT chain."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image

from video_director import film_document as fd
from video_director import film_render, project_manifest

INVERT_TEXT = "LUT_1D_SIZE 2\n1 1 1\n0 0 0\n"
INVERT_ROWS = [(1.0, 1.0, 1.0), (0.0, 0.0, 0.0)]
GAIN_TEXT = "LUT_1D_SIZE 3\n0.05 0.10 0.15\n0.45 0.50 0.55\n0.90 0.95 0.85\n"
GAIN_ROWS = [(0.05, 0.10, 0.15), (0.45, 0.50, 0.55), (0.90, 0.95, 0.85)]
BGR_ROWS = [
    (0.0, 0.0, 0.0), (0.0, 0.0, 1.0), (0.0, 1.0, 0.0), (0.0, 1.0, 1.0),
    (1.0, 0.0, 0.0), (1.0, 0.0, 1.0), (1.0, 1.0, 0.0), (1.0, 1.0, 1.0),
]
BGR_TEXT = "LUT_3D_SIZE 2\n" + "".join(
    f"{r:.6f} {g:.6f} {b:.6f}\n" for r, g, b in BGR_ROWS)

FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=320,height=180">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#000}</style></head>
<body><section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,1" at="0"
 style="left:0px;top:0px;width:320px;height:180px;object-fit:fill">
</section></body></html>'''
SOURCE_PIXEL = (128, 64, 32)
BASIC = {
    "exposure_ev": 0.2, "contrast": 1.06, "temperature_shift": 8.0,
    "tint_shift": -4.0, "saturation": 1.1, "vibrance": 12.0,
    "highlights": -8.0, "shadows": 12.0, "whites": 0.0, "blacks": 4.0,
}
WHEELS = {
    "lift": {"r": 0.04, "g": -0.02, "b": 0.01, "m": 0.01},
    "gamma": {"r": 1.15, "g": 0.9, "b": 1.1, "m": 1.03},
    "gain": {"r": 1.1, "g": 0.94, "b": 1.04, "m": 0.97},
}
CURVES = {
    "master": [[0.0, 0.0], [0.25, 0.22], [0.75, 0.84], [1.0, 1.0]],
    "red": [[0.0, 0.03], [1.0, 0.97]],
    "green": [[0.0, 0.0], [0.5, 0.45], [1.0, 1.0]],
    "blue": [[0.0, 0.05], [0.5, 0.4], [1.0, 0.93]],
}
HSL_BANDS = ("red", "orange", "yellow", "green", "cyan", "blue", "purple", "magenta")
HSL = {
    band: {"hue": 0.0, "saturation": 0.0, "lightness": 0.0}
    for band in HSL_BANDS
}
CHAIN = [
    ("lut-invert", "invert.cube", INVERT_TEXT, 0.5),
    ("lut-bgr3d", "bgr.cube", BGR_TEXT, 1.0),
    ("lut-gain", "gain.cube", GAIN_TEXT, 0.75),
]


def _v4_grade() -> dict:
    return {
        "version": 4,
        "space": "rec709",
        "exposure_domain": "display",
        "basic": dict(BASIC),
        "wheels": json.loads(json.dumps(WHEELS)),
        "curves": json.loads(json.dumps(CURVES)),
        "hsl": json.loads(json.dumps(HSL)),
        "luts": [
            {"asset_id": asset_id, "strength": strength}
            for asset_id, _name, _text, strength in CHAIN
        ],
    }


def _pixel(image_path_or_bytes) -> tuple[int, int, int]:
    if isinstance(image_path_or_bytes, (bytes, bytearray)):
        image = Image.open(io.BytesIO(image_path_or_bytes))
    else:
        image = Image.open(image_path_or_bytes)
    with image:
        rgb = image.convert("RGB")
        return rgb.getpixel((rgb.width // 2, rgb.height // 2))


def _setup(tmp_path, monkeypatch):
    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project = storage / "grade-v4-parity"
    (project / "img").mkdir(parents=True)
    (project / "assets" / "luts").mkdir(parents=True)
    buffer = io.BytesIO()
    Image.new("RGB", (320, 180), SOURCE_PIXEL).save(buffer, format="PNG")
    (project / "img" / "p.png").write_bytes(buffer.getvalue())
    manifest_entries = []
    for asset_id, name, text, _strength in CHAIN:
        data = text.encode("utf-8")
        (project / "assets" / "luts" / name).write_bytes(data)
        manifest_entries.append({
            "id": asset_id, "file": f"assets/luts/{name}", "type": "lut",
            "name": name, "sha256": hashlib.sha256(data).hexdigest(),
        })
    project_manifest.merge_project_manifest_entries("grade-v4-parity", manifest_entries)
    (project / fd.FILM_NAME).write_text(FILM, encoding="utf-8")
    initial_revision = fd.read_project_film("grade-v4-parity")["rev"]
    grade = _v4_grade()
    result = fd.edit_project_film(
        "grade-v4-parity", initial_revision,
        [{"op": "set", "clip": "i1", "field": "data-film-grade", "value": grade}],
        require_base=True, source="grade-v4-parity-test",
    )
    assert result.get("ok") is not False, result
    state = fd.read_project_film("grade-v4-parity")
    revision = state["rev"]
    assert revision != initial_revision, (initial_revision, revision)
    clip = state["doc"]["tracks"][0]["clips"][0]
    persisted_text = clip["attrs"]["data-film-grade"]
    persisted = json.loads(persisted_text)
    assert persisted["version"] == 4, persisted
    assert persisted["space"] == "rec709" and persisted["exposure_domain"] == "display"
    assert persisted["basic"] == BASIC, persisted["basic"]
    assert persisted["wheels"] == WHEELS, persisted["wheels"]
    assert persisted["curves"] == CURVES, persisted["curves"]
    assert persisted["hsl"] == HSL, persisted["hsl"]
    assert persisted["luts"] == [
        {"asset_id": asset_id, "strength": strength}
        for asset_id, _name, _text, strength in CHAIN
    ], persisted["luts"]
    return storage, project, revision, grade, initial_revision


# Independent reference implementation of the frozen v4 contract.
def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _eval_curve(points, x):
    value = _clamp01(x)
    if value <= points[0][0]:
        return _clamp01(points[0][1])
    for index in range(1, len(points)):
        if value <= points[index][0]:
            x0, y0 = points[index - 1]
            x1, y1 = points[index]
            span = x1 - x0
            t = (value - x0) / span if span > 0 else 0.0
            return _clamp01(y0 + (y1 - y0) * t)
    return _clamp01(points[-1][1])


def _urlopen_bytes(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=30) as response:
        return response.read()


def _sample_1d(rows, r, g, b):
    size = len(rows)
    out = []
    for channel, value in enumerate((r, g, b)):
        normalized = max(0.0, min(1.0, value))
        position = normalized * (size - 1)
        low = math.floor(position)
        high = min(size - 1, low + 1)
        t = position - low
        out.append(rows[low][channel] + (rows[high][channel] - rows[low][channel]) * t)
    return out


def _sample_3d(rows, r, g, b):
    size = 2
    tr, tg, tb = (_clamp01(value) for value in (r, g, b))
    pr, pg, pb = tr * (size - 1), tg * (size - 1), tb * (size - 1)
    r0, g0, b0 = math.floor(pr), math.floor(pg), math.floor(pb)
    r1, g1, b1 = min(size - 1, r0 + 1), min(size - 1, g0 + 1), min(size - 1, b0 + 1)
    fr, fg, fb = pr - r0, pg - g0, pb - b0
    out = []
    for channel in range(3):
        def at(bi, gi, ri, channel=channel):
            return rows[(bi * size + gi) * size + ri][channel]

        def mix(a, b_, t):
            return a + (b_ - a) * t

        c00 = mix(at(b0, g0, r0), at(b0, g0, r1), fr)
        c10 = mix(at(b0, g1, r0), at(b0, g1, r1), fr)
        c01 = mix(at(b1, g0, r0), at(b1, g0, r1), fr)
        c11 = mix(at(b1, g1, r0), at(b1, g1, r1), fr)
        out.append(mix(mix(c00, c10, fg), mix(c01, c11, fg), fb))
    return out


def _apply_lut(asset_id, r, g, b, strength):
    if asset_id == "lut-bgr3d":
        mapped = _sample_3d(BGR_ROWS, r, g, b)
    elif asset_id == "lut-invert":
        mapped = _sample_1d(INVERT_ROWS, r, g, b)
    else:
        mapped = _sample_1d(GAIN_ROWS, r, g, b)
    return [value + (target - value) * strength
            for value, target in zip((r, g, b), mapped)]


def _reference_pixel(rgb: tuple[int, int, int], grade: dict) -> tuple[int, int, int]:
    basic = grade["basic"]
    r, g, b = (channel / 255.0 for channel in rgb)
    exposure = 2.0 ** basic["exposure_ev"]
    r, g, b = r * exposure, g * exposure, b * exposure
    temp, tint = basic["temperature_shift"] / 100.0, basic["tint_shift"] / 100.0
    r *= 1 + 0.2 * temp
    b *= 1 - 0.2 * temp
    g *= 1 + 0.1 * tint
    r *= 1 - 0.05 * tint
    b *= 1 - 0.05 * tint
    r = (r - 0.5) * basic["contrast"] + 0.5
    g = (g - 0.5) * basic["contrast"] + 0.5
    b = (b - 0.5) * basic["contrast"] + 0.5
    luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
    blacks = max(0.0, 1.0 - luma / 0.25)
    shadows = max(0.0, 1.0 - abs(luma - 0.25) / 0.25)
    highlights = max(0.0, 1.0 - abs(luma - 0.75) / 0.25)
    whites = max(0.0, 1.0 - (1.0 - luma) / 0.25)
    offset = (
        (basic["blacks"] / 100.0) * 0.30 * blacks
        + (basic["shadows"] / 100.0) * 0.25 * shadows
        + (basic["highlights"] / 100.0) * 0.25 * highlights
        + (basic["whites"] / 100.0) * 0.30 * whites
    )
    r += offset
    g += offset
    b += offset
    luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
    r = luma + (r - luma) * basic["saturation"]
    g = luma + (g - luma) * basic["saturation"]
    b = luma + (b - luma) * basic["saturation"]
    chroma = max(r, g, b) - min(r, g, b)
    scale = max(0.0, min(2.0, 1 + (basic["vibrance"] / 100.0) * 0.75 * (1 - _clamp01(chroma))))
    luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
    r = luma + (r - luma) * scale
    g = luma + (g - luma) * scale
    b = luma + (b - luma) * scale

    wheels = grade["wheels"]
    wheeled = []
    for channel, value in zip(("r", "g", "b"), (r, g, b)):
        c = value + wheels["lift"][channel] + wheels["lift"]["m"]
        gexp = max(0.01, min(16.0, wheels["gamma"][channel] * wheels["gamma"]["m"]))
        c = max(c, 0.0) ** (1.0 / gexp)
        wheeled.append(_clamp01(c * (wheels["gain"][channel] * wheels["gain"]["m"])))
    r, g, b = wheeled

    curves = grade["curves"]
    curved = []
    for name, value in zip(("red", "green", "blue"), (r, g, b)):
        y = _eval_curve(curves[name], _clamp01(value))
        curved.append(_clamp01(_eval_curve(curves["master"], y)))
    r, g, b = curved

    for entry in grade["luts"]:
        r, g, b = _apply_lut(entry["asset_id"], r, g, b, entry["strength"])
    return tuple(
        max(0, min(255, math.floor(_clamp01(channel) * 255.0 + 0.5)))
        for channel in (r, g, b)
    )


def test_preview_look_and_mp4_share_the_same_v4_grade_chain(tmp_path, monkeypatch):
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    storage, project, revision, grade, initial_revision = _setup(tmp_path, monkeypatch)
    import webui.server as web_server
    web_server = __import__("importlib").reload(web_server)
    web_server.COMPOSER_ROOT = storage

    expected = _reference_pixel(SOURCE_PIXEL, grade)
    assert expected != pytest.approx(SOURCE_PIXEL, abs=2), expected
    # Order matters: swapping the 3D channel swap and gain LUTs changes the
    # reference pixel (invert is symmetric per channel and would commute).
    swapped = json.loads(json.dumps(grade))
    swapped["luts"] = [grade["luts"][0], grade["luts"][2], grade["luts"][1]]
    assert _reference_pixel(SOURCE_PIXEL, swapped) != expected

    with pytest.raises(fd.FilmError) as stale_edit:
        fd.edit_project_film(
            "grade-v4-parity", initial_revision,
            [{"op": "set", "clip": "i1", "field": "data-film-grade",
              "value": _v4_grade()}],
            require_base=True, source="grade-v4-parity-stale-test",
        )
    assert stale_edit.value.code == "REVISION_CONFLICT", stale_edit.value

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def preview_pixel() -> tuple[int, int, int]:
        payload = fd.film_payload("grade-v4-parity", fd.read_project_film("grade-v4-parity"))
        assert payload["rev"] == revision
        clip = payload["tracks"][0]["clips"][0]
        luts = clip["grade_luts"]
        assert [entry["asset_id"] for entry in luts] == [
            asset_id for asset_id, _name, _text, _strength in CHAIN
        ]
        assert [entry["strength"] for entry in luts] == [
            strength for _asset_id, _name, _text, strength in CHAIN
        ]
        assert clip["grade_lut_url"] is None
        assert clip["grade_lut_sha256"] is None
        assert clip["grade_lut_data"] is None
        for entry, (_asset_id, name, text, _strength) in zip(luts, CHAIN):
            assert entry["data"] == text, (name, entry["data"])
            assert entry["sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()
            served = await asyncio.to_thread(
                _urlopen_bytes,
                f"http://127.0.0.1:{server.server_port}{entry['url']}",
            )
            assert served == text.encode("utf-8"), (name, served[:64])
            assert hashlib.sha256(served).hexdigest() == entry["sha256"], (
                name, hashlib.sha256(served).hexdigest(), entry["sha256"])
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 400, "height": 300})
            try:
                await page.goto(
                    f"http://127.0.0.1:{server.server_port}/static/film-runtime.html",
                    wait_until="load",
                )
                await page.evaluate("""() => {
                  window.__filmRuntimeMessages = [];
                  window.addEventListener('message', event => {
                    if (event.origin === window.location.origin) window.__filmRuntimeMessages.push(event.data);
                  });
                }""")
                await page.evaluate(
                    "(args) => window.postMessage({type:'film-runtime:load',data:args.data,rev:args.rev},"
                    "window.location.origin)",
                    {"data": payload, "rev": revision},
                )
                await page.wait_for_function(
                    "(rev) => window.__filmRuntimeMessages.some(m => m.type==='film-runtime:loaded' && m.rev===rev)",
                    arg=revision, timeout=15000,
                )
                await page.evaluate(
                    "() => window.postMessage({type:'film-runtime:render-frame',time:0,frame:1},"
                    "window.location.origin)"
                )
                await page.wait_for_function(
                    "() => window.__filmRuntimeMessages.some(m => m.type==='film-runtime:frame-ready'"
                    " && m.frame===1)",
                    timeout=20000,
                )
                frame_messages = await page.evaluate(
                    "() => window.__filmRuntimeMessages.filter(m => m.type==='film-runtime:frame-ready')")
                assert frame_messages and not frame_messages[0].get("error"), frame_messages
                screenshot = await page.locator("#stage").screenshot()
                return _pixel(screenshot)
            finally:
                await browser.close()

    try:
        preview = asyncio.run(preview_pixel())

        stale_request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/editor/film/look",
            data=json.dumps({"project_id": "grade-v4-parity",
                             "expected_revision": "stale-revision",
                             "max_samples": 1}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as stale_look:
            urllib.request.urlopen(stale_request, timeout=60)
        assert stale_look.value.code == 409, stale_look.value.code
        stale_body = json.loads(stale_look.value.read().decode("utf-8"))
        assert stale_body.get("code") == "REVISION_CONFLICT", stale_body

        look_request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/editor/film/look",
            data=json.dumps({"project_id": "grade-v4-parity",
                             "expected_revision": revision,
                             "max_samples": 1}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(look_request, timeout=180) as response:
                look = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise AssertionError({
                "status": exc.code,
                "body": exc.read().decode("utf-8", "replace"),
            }) from exc
        assert look.get("ok") is True, look
        assert look.get("revision") == revision, look
        assert look.get("determinism_status") == "PASS", look
        with urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_port}{look['image_url']}", timeout=60) as response:
            sheet_bytes = response.read()
        assert sheet_bytes, "look contact sheet is empty"
        with Image.open(io.BytesIO(sheet_bytes)) as sheet:
            sheet = sheet.convert("RGB")
            cell = sheet.crop((0, 0, sheet.width // max(1, look["sheet"]["columns"]),
                               sheet.height // max(1, look["sheet"]["rows"])))
            look_pixel = cell.getpixel((cell.width // 2, cell.height // 2))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    with pytest.raises(film_render.FilmRenderError) as stale_render:
        film_render.render_project_film("grade-v4-parity", "stale-revision")
    assert stale_render.value.code == "REVISION_CONFLICT", stale_render.value

    rendered = film_render.render_project_film("grade-v4-parity", revision)
    assert rendered.get("ok") is True and rendered.get("mp4_path"), rendered
    assert rendered.get("rendered_revision") == revision, rendered
    assert rendered.get("current_revision") == revision, rendered
    assert rendered.get("revision_status") in {"CURRENT", "UNCHANGED"} or rendered.get(
        "current") is True, rendered
    assert rendered.get("determinism_status") == "PASS", rendered
    assert rendered.get("qc_status") == "PASS", rendered
    qc_report = json.loads(Path(rendered["qc_report_path"]).read_text(encoding="utf-8"))
    assert qc_report.get("status") == "PASS", qc_report
    assert qc_report.get("source_revision") == revision, qc_report
    mp4_path = Path(rendered["mp4_path"])
    assert mp4_path.is_file() and mp4_path.stat().st_size > 0
    frame_path = project / ".film" / "grade-v4-parity-frame.png"
    frame_path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required for the MP4 parity check"
    subprocess.run(
        [ffmpeg, "-y", "-ss", "0.5", "-i", str(mp4_path), "-frames:v", "1",
         str(frame_path)],
        check=True, capture_output=True, timeout=120,
    )
    mp4_pixel = _pixel(frame_path)
    assert fd.read_project_film("grade-v4-parity")["rev"] == revision

    assert preview == pytest.approx(expected, abs=6), (preview, expected)
    assert look_pixel == pytest.approx(expected, abs=6), (look_pixel, expected)
    assert mp4_pixel == pytest.approx(expected, abs=12), (mp4_pixel, expected)
