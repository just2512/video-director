"""Real-Chromium regression for Source Monitor → FilmDocument → Program Monitor."""
from __future__ import annotations

import base64
import importlib
import json
import shutil
import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from video_director import film_document as fd

PROJECT_ID = "film-studio-source-monitor-browser"
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)

SAMPLE = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=640,height=360"><meta name="film-fps" content="30"></head>
<body>
<section id="video-main" data-label="主画面">
<video id="video-before" src="../assets/a.webm#t=0,2" at="0"></video>
</section>
<section id="video-locked" data-label="锁定画面" data-kind="video" locked>
<video id="video-locked-clip" src="../assets/a.webm#t=0,1" at="0"></video>
</section>
<section id="audio-bed" data-label="BGM" data-kind="audio">
<audio id="audio-before" src="../assets/music.wav#t=0,2" at="0"></audio>
</section>
</body></html>'''


def _resolve_ffmpeg() -> tuple[str, str]:
    from video_director import prober

    candidates = []
    ffmpeg = prober._resolve_ffmpeg()
    if ffmpeg:
        candidates.append(Path(ffmpeg))
    which = shutil.which("ffmpeg")
    if which:
        candidates.append(Path(which))
    candidates.extend(Path("D:/autocut/tools/ffmpeg-btbn").glob("*/bin/ffmpeg.exe"))
    for candidate in candidates:
        if candidate.is_file():
            probe = candidate.with_name("ffprobe.exe")
            return str(candidate), str(probe if probe.is_file() else candidate)
    raise RuntimeError("ffmpeg is required for the Source Monitor browser check")


@pytest.fixture()
def source_env(tmp_path, monkeypatch):
    ffmpeg, ffprobe = _resolve_ffmpeg()
    monkeypatch.setenv("IMAGEIO_FFMPEG_EXE", ffmpeg)
    monkeypatch.setenv("FFPROBE_EXE", ffprobe)
    storage_root = tmp_path / "storage"
    project_root = storage_root / PROJECT_ID
    assets = project_root / "assets"
    assets.mkdir(parents=True)
    subprocess.run(
        [ffmpeg, "-y", "-f", "lavfi", "-i", "testsrc=size=64x64:rate=10:duration=2",
         "-c:v", "libvpx", "-b:v", "200k", str(assets / "source.webm")],
        check=True, capture_output=True, timeout=120,
    )
    (assets / "a.webm").write_bytes((assets / "source.webm").read_bytes())
    (assets / "music.wav").write_bytes(b"RIFF")
    (assets / "still.png").write_bytes(PNG_1PX)
    (project_root / fd.FILM_NAME).write_text(SAMPLE, encoding="utf-8")
    (assets / "manifest.json").write_text(json.dumps([
        {"id": "source-video", "type": "video", "file": "assets/source.webm",
         "duration": 2.0, "description": "源视频"},
        {"id": "source-image-a", "type": "image", "file": "assets/still.png",
         "description": "源图片 A"},
        {"id": "source-image-b", "type": "image", "file": "assets/still.png",
         "description": "源图片 B"},
    ]), encoding="utf-8")
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage_root))
    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage_root
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {
            "server": server,
            "port": server.server_port,
            "film_path": project_root / fd.FILM_NAME,
            "project_root": project_root,
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _open_studio(page, source_env):
    response = page.goto(f"http://127.0.0.1:{source_env['port']}/", wait_until="domcontentloaded")
    assert response and response.status == 200
    page.wait_for_function("typeof window.filmStudioToggle === 'function'")
    page.locator("#tab-editor").click()
    page.locator("#pane-editor").wait_for(state="visible")
    page.wait_for_function(
        "() => { const select = document.querySelector('#editor-project'); return !!select && select.options.length > 0; }"
    )
    page.evaluate("""(pid) => {
      const select = document.querySelector('#editor-project');
      let option = [...select.options].find(item => item.value === pid);
      if (!option) { option = new Option(pid, pid); select.add(option); }
      select.value = pid;
    }""", PROJECT_ID)
    page.evaluate("window.filmStudioToggle()")
    page.locator("#film-studio-panel.fs-studio-expanded").wait_for(state="visible")
    page.locator('#fs-timeline .fs-clip[data-clip="video-before"]').wait_for(state="visible")


def _set_source_time(page, seconds):
    page.evaluate("""(value) => {
      const seek = document.getElementById('fs-source-seek');
      seek.value = String(value);
      seek.dispatchEvent(new Event('input', {bubbles: true}));
    }""", seconds)


def test_source_monitor_marks_and_inserts_into_film_document(source_env):
    thread_errors: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.on("console", lambda message: thread_errors.append(message.text) if message.type == "error" else None)
        page.route("**/api/assets_library*", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps([
                {"asset_id": "source-video", "type": "video",
                 "description": "源视频", "duration": 2.0},
                {"asset_id": "source-image-a", "type": "image", "description": "源图片 A"},
                {"asset_id": "source-image-b", "type": "image", "description": "源图片 B"},
            ]),
        ))
        try:
            _open_studio(page, source_env)
            initial = fd.read_project_film(PROJECT_ID)
            initial_bytes = source_env["film_path"].read_bytes()
            initial_history = fd._history_read(PROJECT_ID)

            page.evaluate("window.filmStudioLoadLibrary()")
            source_item = page.locator('[data-react-library-asset="source-video"]')
            source_item.wait_for(state="visible")
            source_item.locator(".fs-asset-name").click()
            page.locator("#fs-source-monitor").wait_for(state="visible")
            page.wait_for_function(
                "() => { const v = document.getElementById('fs-source-video'); return !!v && !v.hidden && v.readyState >= 1 && v.duration > 0; }",
                timeout=15000,
            )
            page.wait_for_function("() => !!window.filmStudioSourceState() && window.filmStudioSourceState().duration >= 1.9")

            # Target visual tracks only; the locked track is present but not selectable.
            assert page.locator('#fs-source-track option[value="video-main"]').count() == 1
            assert page.locator('#fs-source-track option[value="video-locked"]').get_attribute("disabled") is not None
            assert page.locator('#fs-source-track option[value="audio-bed"]').count() == 0
            assert page.eval_on_selector("#fs-source-track", "el => el.value") == "video-main"

            # Play / pause through the real HTML video element.
            page.locator("#fs-source-play").click()
            page.wait_for_function(
                "() => { const v = document.getElementById('fs-source-video'); return v.currentTime > 0.2; }",
                timeout=10000,
            )
            page.locator("#fs-source-play").click()

            # Seek + In/Out snap to the FilmDocument fps (30 → frames 15 and 45).
            _set_source_time(page, 0.5)
            page.locator("#fs-source-mark-in").click()
            _set_source_time(page, 1.5)
            page.locator("#fs-source-mark-out").click()
            state = page.evaluate("window.filmStudioSourceState()")
            assert state["fps"] == 30
            assert abs(state["in"] - 0.5) < 1e-6
            assert abs(state["out"] - 1.5) < 1e-6
            assert abs(state["in"] * 30 - round(state["in"] * 30)) < 1e-6
            assert abs(state["out"] * 30 - round(state["out"] * 30)) < 1e-6
            assert page.locator("#fs-source-time").text_content() == "00:01:15"
            assert "00:01:15" in page.locator("#fs-source-out-time").text_content()

            # Insert: exactly one revision and one undo unit.
            with page.expect_response(
                lambda response: response.request.method == "POST"
                and response.url.endswith("/api/editor/film/insert-asset"),
                timeout=15000,
            ) as insert_response:
                page.locator("#fs-source-insert").click()
            response = insert_response.value
            body = response.json()
            assert response.status == 200, body
            inserted_id = body["inserted_clip_id"]
            new_rev = body["rev"]
            assert new_rev != initial["rev"]
            assert response.request.post_data_json["source_in"] == 0.5
            assert response.request.post_data_json["source_out"] == 1.5
            assert response.request.post_data_json["asset_id"] == "source-video"

            page.wait_for_function("""async (args) => {
              const [pid, clipId] = args;
              const response = await fetch('/api/editor/film?project_id=' + encodeURIComponent(pid));
              if (!response.ok) return false;
              const doc = await response.json();
              const state = window.filmStudioStore?.getSnapshot();
              if (!state || state.busy || state.pendingTransaction !== null || doc.rev !== state.revision) return false;
              const clips = (doc.tracks || []).flatMap(track => track.clips || []);
              return !!clips.find(clip => clip.id === clipId);
            }""", arg=[PROJECT_ID, inserted_id], timeout=15000)
            page.wait_for_selector(f'#fs-timeline .fs-clip[data-clip="{inserted_id}"]', timeout=15000)

            persisted = fd.read_project_film(PROJECT_ID)
            inserted = next(
                clip for track in persisted["doc"]["tracks"] for clip in track["clips"]
                if clip["id"] == inserted_id
            )
            assert inserted["attrs"]["src"].endswith("#t=0.5,1.5")
            assert float(inserted["attrs"]["at"]) == 0
            after_insert_history = fd._history_read(PROJECT_ID)
            assert len(after_insert_history["past"]) == len(initial_history["past"]) + 1
            assert len(persisted["doc"]["tracks"]) == len(initial["doc"]["tracks"])

            # Program Monitor reloaded the new revision via the existing store bridge.
            assert page.evaluate("window.filmStudioStore.getSnapshot().revision") == new_rev
            # A successful insert must re-enable the button for the same still-valid
            # source range; the React transaction's busy state must not leave it off.
            assert not page.locator("#fs-source-insert").is_disabled()

            # One undo restores the exact prior bytes and revision.
            with page.expect_response(
                lambda response: response.request.method == "POST"
                and response.url.endswith("/api/editor/film/undo"),
                timeout=15000,
            ) as undo_response:
                page.evaluate("() => window.filmStudioUndo()")
            assert undo_response.value.status == 200
            page.wait_for_function("""async (args) => {
              const [pid, rev] = args;
              const response = await fetch('/api/editor/film?project_id=' + encodeURIComponent(pid), {cache:'no-store'});
              if (!response.ok) return false;
              const doc = await response.json();
              const state = window.filmStudioStore?.getSnapshot();
              return doc.rev === rev && !!state && !state.busy && state.revision === rev;
            }""", arg=[PROJECT_ID, initial["rev"]], timeout=15000)
            assert source_env["film_path"].read_bytes() == initial_bytes
            assert len(fd._history_read(PROJECT_ID)["past"]) == len(initial_history["past"])

            # Image still value is reset with the state on every image open:
            # opening image B must not keep image A's edited visible value.
            page.locator('[data-react-library-asset="source-image-a"] .fs-asset-name').click()
            page.wait_for_function(
                "() => window.filmStudioSourceState()?.kind === 'image'"
            )
            assert float(page.eval_on_selector("#fs-source-still", "el => el.value")) == 5
            state = page.evaluate("window.filmStudioSourceState()")
            assert state["still"] == 5 and state["out"] == 5
            page.eval_on_selector("#fs-source-still", """el => {
              el.value = '3'; el.dispatchEvent(new Event('input', {bubbles: true}));
            }""")
            assert page.evaluate("window.filmStudioSourceState().still") == 3

            page.locator('[data-react-library-asset="source-image-b"] .fs-asset-name').click()
            page.wait_for_function(
                "() => document.getElementById('fs-source-title')?.textContent.includes('源图片 B')"
            )
            assert float(page.eval_on_selector("#fs-source-still", "el => el.value")) == 5
            state = page.evaluate("window.filmStudioSourceState()")
            assert state["still"] == 5 and state["out"] == 5

            # Insert reads the visible still value and one undo restores bytes.
            page.eval_on_selector("#fs-source-still", """el => {
              el.value = '2.5'; el.dispatchEvent(new Event('input', {bubbles: true}));
            }""")
            assert page.evaluate("window.filmStudioSourceState().still") == 2.5
            with page.expect_response(
                lambda response: response.request.method == "POST"
                and response.url.endswith("/api/editor/film/insert-asset"),
                timeout=15000,
            ) as image_insert_response:
                page.locator("#fs-source-insert").click()
            image_response = image_insert_response.value
            image_body = image_response.json()
            assert image_response.status == 200, image_body
            assert image_response.request.post_data_json["still_duration"] == 2.5
            assert image_response.request.post_data_json["source_in"] == 0
            assert image_response.request.post_data_json["source_out"] == 2.5
            image_clip = next(
                clip for track in fd.read_project_film(PROJECT_ID)["doc"]["tracks"]
                for clip in track["clips"] if clip["id"] == image_body["inserted_clip_id"]
            )
            assert image_clip["tag"] == "img"
            assert image_clip["attrs"]["src"].endswith("#t=0,2.5")
            with page.expect_response(
                lambda response: response.request.method == "POST"
                and response.url.endswith("/api/editor/film/undo"),
                timeout=15000,
            ) as image_undo_response:
                page.evaluate("() => window.filmStudioUndo()")
            assert image_undo_response.value.status == 200
            assert source_env["film_path"].read_bytes() == initial_bytes

            # Reopen the video before the invalid/stale cases.
            page.locator('[data-react-library-asset="source-video"] .fs-asset-name').click()
            page.wait_for_function(
                "() => window.filmStudioSourceState()?.kind === 'video' && window.filmStudioSourceState().duration >= 1.9"
            )
            page.locator("#fs-source-monitor").wait_for(state="visible")

            # Invalid In/Out disables insert and writes nothing.
            _set_source_time(page, 1.6)
            page.locator("#fs-source-mark-in").click()
            _set_source_time(page, 0.4)
            page.locator("#fs-source-mark-out").click()
            assert page.locator("#fs-source-insert").is_disabled()
            assert page.evaluate("window.filmStudioInsertSource()") is False
            assert fd.read_project_film(PROJECT_ID)["rev"] == initial["rev"]
            assert source_env["film_path"].read_bytes() == initial_bytes

            # Stale base fails closed: freeze the poll on the old revision, then
            # change the document externally and click insert.
            page.evaluate("""() => {
              const seek = document.getElementById('fs-source-seek');
              seek.value = '0.5'; seek.dispatchEvent(new Event('input', {bubbles: true}));
            }""")
            page.locator("#fs-source-mark-in").click()
            _set_source_time(page, 1.5)
            page.locator("#fs-source-mark-out").click()
            initial_payload = fd.film_payload(PROJECT_ID, fd.read_project_film(PROJECT_ID))
            page.route(
                "**/api/editor/film?*",
                lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps(initial_payload),
                ),
            )
            external = fd.edit_project_film(
                PROJECT_ID, initial["rev"],
                [{"op": "set", "clip": "video-before", "field": "title", "value": "外部改动"}],
                require_base=True, source="studio",
            )
            assert external["ops"]
            external_state = fd.read_project_film(PROJECT_ID)
            external_bytes = source_env["film_path"].read_bytes()
            assert external_state["rev"] != initial["rev"]
            with page.expect_response(
                lambda response: response.request.method == "POST"
                and response.url.endswith("/api/editor/film/insert-asset"),
                timeout=15000,
            ) as stale_response:
                page.evaluate("window.filmStudioInsertSource()")
            assert stale_response.value.status == 409
            assert stale_response.value.json()["code"] == "REVISION_CONFLICT"
            assert fd.read_project_film(PROJECT_ID)["rev"] == external_state["rev"]
            assert source_env["film_path"].read_bytes() == external_bytes
            assert not any(
                clip["id"] == inserted_id
                for track in external_state["doc"]["tracks"] for clip in track["clips"]
            )

            assert not page_errors, f"browser JavaScript errors: {page_errors}"
        finally:
            page.close()
            browser.close()


def test_source_monitor_is_reset_when_studio_closes(source_env):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.route("**/api/assets_library*", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps([
                {"asset_id": "source-video", "type": "video",
                 "description": "源视频", "duration": 2.0},
            ]),
        ))
        try:
            _open_studio(page, source_env)
            page.evaluate("window.filmStudioLoadLibrary()")
            page.locator('[data-react-library-asset="source-video"] .fs-asset-name').click()
            page.locator("#fs-source-monitor").wait_for(state="visible")
            page.wait_for_function("() => !!window.filmStudioSourceState()")
            page.locator("#fs-source-play").click()
            page.wait_for_function(
                "() => { const v = document.getElementById('fs-source-video'); return v && !v.paused; }",
                timeout=10000,
            )

            page.evaluate("window.filmStudioClose()")

            page.wait_for_function("() => window.filmStudioSourceState() === null")
            assert page.locator("#fs-source-monitor").is_hidden()
            assert page.evaluate("document.getElementById('fs-source-video').paused") is True
        finally:
            page.close()
            browser.close()
