"""Real Chromium contract for the Program Monitor FilmStrip and view controls."""
from __future__ import annotations

import importlib
import json
import math
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

import pytest
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

from video_director import film_document as fd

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


def _open_studio(page, port: int, project_id: str) -> None:
    response = page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
    assert response and response.status == 200
    page.locator("#tab-editor").click()
    page.locator("#pane-editor").wait_for(state="visible")
    page.wait_for_function(
        "() => { const select=document.querySelector('#editor-project'); return !!select && select.options.length > 0; }"
    )
    page.evaluate("""(pid) => {
      const select=document.querySelector('#editor-project');
      let option=[...select.options].find(item=>item.value===pid);
      if(!option){option=new Option(pid,pid);select.add(option);}
      select.value=pid;
    }""", project_id)
    page.evaluate("window.filmStudioToggle()")
    page.locator("#film-studio-panel.fs-studio-expanded").wait_for(state="visible")


@contextmanager
def _studio(tmp_path, monkeypatch, films: dict[str, str], responder):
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
        (project / "img" / "p.png").write_bytes(b"")
        (project / "film.html").write_text(film, encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            page = context.new_page()
            if responder is not None:
                page.route("**/api/editor/film/look", responder)
            try:
                yield page, storage, server.server_port
            finally:
                context.close()
                browser.close()
    finally:
        server.shutdown()
        server.server_close()


def _respond_ok(storage: Path, state: dict):
    def respond(route):
        request = json.loads(route.request.post_data or "{}")
        project_id = request.get("project_id")
        revision = request.get("expected_revision")
        if state.get("error"):
            route.fulfill(status=500, content_type="application/json",
                          body=json.dumps({"ok": False, "code": "LOOK_FAILED",
                                           "error": state["error"]}))
            return
        frames = state["frames"]
        if callable(frames):
            frames = frames(project_id, revision)
        payload = _look_payload(storage, project_id, revision, frames,
                                unsampled=state.get("unsampled"))
        route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))
    return respond


def test_filmstrip_loads_tiles_reports_clips_and_seeks(tmp_path, monkeypatch):
    state = {"frames": [
        {"time": 2.0, "active_clips": [{"clip_id": "v1", "track_id": "video-track", "tag": "video"}]},
        {"time": 6.0, "active_clips": [{"clip_id": "i1", "track_id": "image-track", "tag": "img"}]},
    ]}
    with _studio(tmp_path, monkeypatch, {"strip-a": FILM_TWO}, None) as (page, storage, port):
        page.route("**/api/editor/film/look", _respond_ok(storage, state))
        _open_studio(page, port, "strip-a")
        page.locator("#fs-filmstrip .fs-filmstrip-tile").nth(1).wait_for(state="visible")
        assert page.locator("#fs-filmstrip .fs-filmstrip-tile").count() == 2
        first_text = page.locator("#fs-filmstrip .fs-filmstrip-tile").nth(0).inner_text()
        second_text = page.locator("#fs-filmstrip .fs-filmstrip-tile").nth(1).inner_text()
        assert "v1" in first_text and "video-track" in first_text
        assert "i1" in second_text and "image-track" in second_text
        assert "未采样" not in page.locator("#fs-filmstrip .fs-filmstrip-meta").inner_text()
        background = page.locator("#fs-filmstrip .fs-filmstrip-tile").nth(1).evaluate(
            "el => el.style.backgroundImage"
        )
        assert "/file?path=" in background
        assert page.locator("#fs-filmstrip .fs-filmstrip-tile").nth(0).evaluate(
            "el => el.style.backgroundSize"
        ) == "200% 100%"

        page.locator("#fs-filmstrip .fs-filmstrip-tile").nth(0).click()
        page.wait_for_function(
            "() => document.querySelector('#fs-monitor-time').textContent.includes('00:02')"
        )
        assert page.evaluate("window.filmStudioSelectionState()")["selectedId"] == "v1"
        page.locator("#fs-filmstrip .fs-filmstrip-tile").nth(1).click()
        page.wait_for_function(
            "() => document.querySelector('#fs-monitor-time').textContent.includes('00:06')"
        )


def test_filmstrip_shows_all_overlapping_clips_without_guessing(tmp_path, monkeypatch):
    state = {"frames": [{
        "time": 2.0,
        "active_clips": [
            {"clip_id": "v1", "track_id": "video-track", "tag": "video"},
            {"clip_id": "i1", "track_id": "image-track", "tag": "img"},
        ],
    }], "unsampled": ["extra-clip"]}
    with _studio(tmp_path, monkeypatch, {"strip-overlap": FILM_OVERLAP}, None) as (page, storage, port):
        page.route("**/api/editor/film/look", _respond_ok(storage, state))
        _open_studio(page, port, "strip-overlap")
        tile = page.locator("#fs-filmstrip .fs-filmstrip-tile").first
        tile.wait_for(state="visible")
        text = tile.inner_text()
        assert "v1" in text and "i1" in text
        meta = page.locator("#fs-filmstrip .fs-filmstrip-meta").inner_text()
        assert "中点未单独采样" in meta
        assert "未检查" not in meta
        before = page.evaluate("window.filmStudioSelectionState()")
        tile.click()
        page.wait_for_function(
            "() => document.querySelector('#fs-monitor-time').textContent.includes('00:02')"
        )
        after = page.evaluate("window.filmStudioSelectionState()")
        assert after["selectedId"] == before["selectedId"]


def test_filmstrip_error_state_is_visible(tmp_path, monkeypatch):
    state = {"frames": [], "error": "look backend unavailable"}
    with _studio(tmp_path, monkeypatch, {"strip-error": FILM_TWO}, None) as (page, storage, port):
        page.route("**/api/editor/film/look", _respond_ok(storage, state))
        _open_studio(page, port, "strip-error")
        page.wait_for_function(
            "() => (document.querySelector('#fs-filmstrip .fs-filmstrip-meta')?.textContent || '')"
            ".includes('联系表不可用')"
        )
        assert page.locator("#fs-filmstrip .fs-filmstrip-tile").count() == 0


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
    with _studio(tmp_path, monkeypatch, films, None) as (page, storage, port):
        page.route("**/api/editor/film/look",
                   _respond_ok(storage, {"frames": lambda pid, rev: frames_by_project[pid]}))
        _open_studio(page, port, "strip-a")
        page.locator("#fs-filmstrip .fs-filmstrip-tile").first.wait_for(state="visible")
        page.evaluate("""() => {
          const select=document.querySelector('#editor-project');
          if(![...select.options].find(item=>item.value==='strip-b')){
            select.add(new Option('strip-b','strip-b'));
          }
          select.value='strip-b';
        }""")
        page.evaluate("window.filmStudioLoad(true)")
        page.wait_for_function(
            "() => (document.querySelector('#fs-filmstrip')?.textContent || '').includes('b1')"
        )
        assert "v1" not in page.locator("#fs-filmstrip").inner_text()


def test_filmstrip_invalidates_old_revision_on_same_project(tmp_path, monkeypatch):
    state = {"new_rev": None,
             "frames": lambda pid, rev: [{
                 "time": 4.0 if rev == state["new_rev"] else 2.0,
                 "active_clips": [{"clip_id": "v1", "track_id": "video-track",
                                   "tag": "video"}],
             }]}
    with _studio(tmp_path, monkeypatch, {"strip-rev": FILM_TWO}, None) as (page, storage, port):
        page.route("**/api/editor/film/look", _respond_ok(storage, state))
        _open_studio(page, port, "strip-rev")
        page.locator("#fs-filmstrip .fs-filmstrip-tile").first.wait_for(state="visible")
        assert "00:02" in page.locator("#fs-filmstrip .fs-filmstrip-tile").first.inner_text()

        old_rev = fd.read_project_film("strip-rev")["rev"]
        changed = fd.edit_project_film(
            "strip-rev", old_rev,
            [{"op": "set", "clip": "v1", "field": "at", "value": "0.1"}],
            require_base=True, source="screening-revision-browser-test",
        )
        assert changed.get("ok") is True
        state["new_rev"] = changed["rev"]
        page.evaluate("window.filmStudioLoad(true)")
        page.wait_for_function(
            "(rev) => window.filmStudioFilmStripState().rev === rev",
            arg=changed["rev"],
        )
        page.wait_for_function(
            "() => (document.querySelector('#fs-filmstrip')?.textContent || '').includes('00:04')"
        )
        assert "00:02" not in page.locator("#fs-filmstrip").inner_text()


def test_monitor_zoom_pan_reset_keep_film_document_unchanged(tmp_path, monkeypatch):
    state = {"frames": [{"time": 2.0, "active_clips": [
        {"clip_id": "v1", "track_id": "video-track", "tag": "video"}]}]}
    with _studio(tmp_path, monkeypatch, {"strip-zoom": FILM_TWO}, None) as (page, storage, port):
        page.route("**/api/editor/film/look", _respond_ok(storage, state))
        _open_studio(page, port, "strip-zoom")
        project = storage / "strip-zoom"
        before = _film_bytes(project)
        runtime = next(
            frame for frame in page.frames if frame.url.endswith("/static/film-runtime.html")
        )
        runtime.wait_for_function("() => !!document.querySelector('#stage')")
        baseline = runtime.locator("#stage").evaluate("el => el.style.transform")
        baseline_scale = float(baseline.rsplit("scale(", 1)[1].rstrip(")"))

        page.locator('[data-monitor-view="in"]').click()
        page.wait_for_function(
            "() => document.querySelector('#fs-monitor-zoom-label').textContent === '125%'"
        )
        runtime.wait_for_function("() => window.filmRuntimeViewState().zoom === 1.25")
        zoomed = runtime.locator("#stage").evaluate("el => el.style.transform")
        assert float(zoomed.rsplit("scale(", 1)[1].rstrip(")")) > baseline_scale

        box = runtime.locator("#viewport").bounding_box()
        assert box is not None
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"] / 2 + 32,
                        box["y"] + box["height"] / 2 + 20, steps=4)
        page.mouse.up()
        panned = runtime.locator("#stage").evaluate("el => el.style.transform")
        assert "translate(" in panned
        import re
        pan = re.search(r"translate\((-?[\d.]+)px,\s*(-?[\d.]+)px\)", panned)
        assert pan and (abs(float(pan.group(1))) > 0 or abs(float(pan.group(2))) > 0)

        page.locator('[data-monitor-view="reset"]').click()
        page.wait_for_function(
            "() => document.querySelector('#fs-monitor-zoom-label').textContent === '100%'"
        )
        runtime.wait_for_function(
            "() => { const s=window.filmRuntimeViewState(); "
            "return s.zoom === 1 && s.panX === 0 && s.panY === 0; }"
        )
        reset_transform = runtime.locator("#stage").evaluate("el => el.style.transform")
        assert "translate(0px, 0px)" in reset_transform
        assert _film_bytes(project) == before

        page.set_viewport_size({"width": 1100, "height": 820})
        page.wait_for_timeout(150)
        resized = runtime.locator("#stage").evaluate("el => el.style.transform")
        assert "scale(" in resized
        assert page.locator("#fs-monitor-zoom-label").inner_text() == "100%"

        page.locator('[data-film-action="monitor-fullscreen"]').click()
        page.wait_for_function("() => !!document.fullscreenElement", timeout=5000)
        page.evaluate("document.exitFullscreen()")
        page.wait_for_function("() => !document.fullscreenElement", timeout=5000)
        assert page.locator("#fs-monitor-zoom-label").inner_text() == "100%"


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
    with _studio(tmp_path, monkeypatch, films, None) as (page, storage, port):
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

        with urlopen(f"http://127.0.0.1:{port}{payload['image_url']}", timeout=30) as response:
            assert response.status == 200
            sheet_bytes = response.read()
        with Image.open(BytesIO(sheet_bytes)) as sheet:
            assert sheet.size == (
                payload["sheet"]["image_width"], payload["sheet"]["image_height"])

        _open_studio(page, port, "strip-real")
        tiles = page.locator("#fs-filmstrip .fs-filmstrip-tile")
        tiles.nth(1).wait_for(state="visible", timeout=60000)
        assert tiles.count() == 2
        first, second = tiles.nth(0), tiles.nth(1)
        assert "i1" in first.inner_text() and "image-track" in first.inner_text()
        assert "00:02" in first.inner_text()
        assert "i2" in second.inner_text() and "image-track" in second.inner_text()
        assert "00:06" in second.inner_text()
        assert payload["image_url"] in first.evaluate("el => el.style.backgroundImage")
        assert "未采样" not in page.locator("#fs-filmstrip .fs-filmstrip-meta").inner_text()

        first.click()
        page.wait_for_function(
            "() => document.querySelector('#fs-monitor-time').textContent.includes('00:02')")
        assert page.evaluate("window.filmStudioSelectionState()")["selectedId"] == "i1"
        second.click()
        page.wait_for_function(
            "() => document.querySelector('#fs-monitor-time').textContent.includes('00:06')")
        assert page.evaluate("window.filmStudioSelectionState()")["selectedId"] == "i2"

        page.locator('[data-monitor-view="in"]').click()
        page.wait_for_function(
            "() => document.querySelector('#fs-monitor-zoom-label').textContent === '125%'")
        page.locator('[data-monitor-view="reset"]').click()
        page.wait_for_function(
            "() => document.querySelector('#fs-monitor-zoom-label').textContent === '100%'")
        assert _film_bytes(project) == before
        assert fd.read_project_film("strip-real")["rev"] == before_rev

        page.evaluate("""() => {
          const select=document.querySelector('#editor-project');
          if(![...select.options].find(item=>item.value==='strip-real-b')){
            select.add(new Option('strip-real-b','strip-real-b'));
          }
          select.value='strip-real-b';
        }""")
        page.evaluate("window.filmStudioLoad(true)")
        page.wait_for_function(
            "() => (document.querySelector('#fs-filmstrip')?.textContent || '').includes('b1')")
        strip_text = page.locator("#fs-filmstrip").inner_text()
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
            urlopen(stale, timeout=30)
        assert raised.value.code == 409
        conflict = json.loads(raised.value.read().decode("utf-8"))
        assert conflict["code"] == "REVISION_CONFLICT"

        page.evaluate("window.filmStudioLoad(true)")
        page.wait_for_function(
            "(rev) => window.filmStudioFilmStripState().rev === rev", arg=changed["rev"])
        page.wait_for_function(
            "() => (document.querySelector('#fs-filmstrip')?.textContent || '').includes('00:04')")
        assert "00:02" not in page.locator("#fs-filmstrip").inner_text()
