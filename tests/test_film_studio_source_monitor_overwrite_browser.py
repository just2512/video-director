"""Real-Chromium regression for Source Monitor overwrite placement mode."""
from __future__ import annotations

import base64
import importlib
import json
import re
import shutil
import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from video_director import film_document as fd

PROJECT_ID = "film-studio-source-monitor-overwrite-browser"
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)

SAMPLE = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=640,height=360"><meta name="film-fps" content="30"></head>
<body>
<section id="video-main" data-label="主画面">
<video id="video-before" src="../assets/a.webm#t=0,4" at="0"></video>
<video id="video-later" src="../assets/b.webm#t=0,2" at="4"></video>
</section>
<section id="video-secondary" data-label="副画面" data-kind="video">
<video id="secondary-clip" src="../assets/b.webm#t=0,3" at="0"></video>
</section>
<section id="audio-bed" data-label="BGM" data-kind="audio" sync-lock>
<audio id="audio-before" src="../assets/music.wav#t=0,3" at="0"></audio>
<audio id="audio-later" src="../assets/other.wav#t=0,4" at="3"></audio>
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
    raise RuntimeError("ffmpeg is required for the Source Monitor overwrite browser check")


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
        [ffmpeg, "-y", "-f", "lavfi", "-i", "testsrc=size=64x64:rate=10:duration=4",
         "-c:v", "libvpx", "-b:v", "200k", str(assets / "source.webm")],
        check=True, capture_output=True, timeout=120,
    )
    (assets / "a.webm").write_bytes((assets / "source.webm").read_bytes())
    (assets / "b.webm").write_bytes((assets / "source.webm").read_bytes())
    (assets / "music.wav").write_bytes(b"RIFF")
    (assets / "still.png").write_bytes(PNG_1PX)
    (project_root / fd.FILM_NAME).write_text(SAMPLE, encoding="utf-8")
    (assets / "manifest.json").write_text(json.dumps([
        {"id": "source-video", "type": "video", "file": "assets/source.webm",
         "duration": 4.0, "description": "源视频"},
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


def _open_video_source(page, via_bridge=False):
    page.evaluate("window.filmStudioLoadLibrary()")
    if via_bridge:
        # Same public bridge the library item click handler calls; used when
        # the open Source Monitor leaves the library list clipped in this pane.
        assert page.evaluate("window.filmStudioOpenSource('source-video')") is True
    else:
        item = page.locator('[data-react-library-asset="source-video"] .fs-asset-name')
        item.wait_for(state="visible")
        item.click()
    page.locator("#fs-source-monitor").wait_for(state="visible")
    page.wait_for_function(
        "() => { const v = document.getElementById('fs-source-video'); return !!v && !v.hidden && v.readyState >= 1 && v.duration > 0; }",
        timeout=15000,
    )
    page.wait_for_function(
        "() => { const s = window.filmStudioSourceState?.(); return !!s && s.kind === 'video' && s.duration >= 3.9; }"
    )


def _wait_store_ready(page, revision, selected_id=None):
    page.wait_for_function(
        """(args) => {
          const state = window.filmStudioStore?.getSnapshot();
          return !!state && !state.busy && state.pendingTransaction === null &&
            state.revision === args.rev && !!state.film && state.film.exists === true &&
            (!args.selected || state.selectedId === args.selected);
        }""",
        arg={"rev": revision, "selected": selected_id or ""},
        timeout=15000,
    )


def _wait_inspector_settled(page):
    page.wait_for_function("""() => {
      const state = window.filmStudioStore?.getSnapshot();
      const inspector = document.querySelector('[data-react-clip-inspector="true"]');
      const formClipId = inspector?.getAttribute('data-clip-form-id') || '';
      return !!state && !state.busy && state.pendingTransaction === null &&
        (!state.selectedId || formClipId === state.selectedId);
    }""", timeout=10000)


def test_source_monitor_overwrite_mode_replaces_target_range_without_ripple(source_env):
    thread_errors: list[str] = []
    insert_requests: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.on("console", lambda message: thread_errors.append(message.text) if message.type == "error" else None)
        page.on("request", lambda request: insert_requests.append(request.url)
                if request.method == "POST" and request.url.endswith("/api/editor/film/insert-asset") else None)
        page.route("**/api/assets_library*", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps([
                {"asset_id": "source-video", "type": "video",
                 "description": "源视频", "duration": 4.0},
                {"asset_id": "source-image-a", "type": "image", "description": "源图片 A"},
                {"asset_id": "source-image-b", "type": "image", "description": "源图片 B"},
            ]),
        ))
        try:
            _open_studio(page, source_env)
            initial = fd.read_project_film(PROJECT_ID)
            initial_bytes = source_env["film_path"].read_bytes()
            initial_history = fd._history_read(PROJECT_ID)
            initial_tracks = {track["id"]: track for track in initial["doc"]["tracks"]}
            page.evaluate("window.filmStudioSeek(2)")
            page.wait_for_function(
                "() => window.filmStudioStore?.getSnapshot().playhead === 2",
                timeout=5000,
            )

            _open_video_source(page)

            # The placement selector is visible in the real Source Monitor, defaults
            # to ripple, and owns the insert button wording.
            placement = page.locator("#fs-source-placement")
            assert placement.is_visible()
            assert placement.evaluate("el => el.tagName") == "SELECT"
            assert placement.evaluate("el => [...el.options].map(option => option.value)") == [
                "ripple", "overwrite",
            ]
            assert placement.input_value() == "ripple"
            assert "插入到时间线" in page.locator("#fs-source-insert").text_content()
            placement.select_option("overwrite")
            assert "覆盖" in page.locator("#fs-source-insert").text_content()
            placement.select_option("ripple")
            assert "插入到时间线" in page.locator("#fs-source-insert").text_content()
            placement.select_option("overwrite")
            assert "覆盖" in page.locator("#fs-source-insert").text_content()

            # Invalid In/Out disables and rejects overwrite with zero writes.
            _set_source_time(page, 1.6)
            page.locator("#fs-source-mark-in").click()
            _set_source_time(page, 0.4)
            page.locator("#fs-source-mark-out").click()
            assert page.locator("#fs-source-insert").is_disabled()
            assert page.evaluate("window.filmStudioInsertSource()") is False
            assert insert_requests == []
            assert fd.read_project_film(PROJECT_ID)["rev"] == initial["rev"]
            assert source_env["film_path"].read_bytes() == initial_bytes

            # Valid source range 0.5–1.5 on frame grid (fps 30), playhead at 2s.
            _set_source_time(page, 0.5)
            page.locator("#fs-source-mark-in").click()
            _set_source_time(page, 1.5)
            page.locator("#fs-source-mark-out").click()
            state = page.evaluate("window.filmStudioSourceState()")
            assert state["fps"] == 30
            assert abs(state["in"] - 0.5) < 1e-6
            assert abs(state["out"] - 1.5) < 1e-6
            assert not page.locator("#fs-source-insert").is_disabled()

            page.evaluate("""() => {
              const store = window.filmStudioStore;
              const original = store.dispatchTransaction.bind(store);
              window.__dispatchAudit = [];
              store.dispatchTransaction = (context, submitter) => {
                const result = original(context, submitter);
                const snapshot = store.getSnapshot();
                window.__dispatchAudit.push({
                  kind: context.kind,
                  baseRevision: context.baseRevision,
                  operationCount: context.operationCount,
                  operation: context.operations && context.operations[0],
                  pendingKindDuring: snapshot.pendingTransaction && snapshot.pendingTransaction.kind,
                  busyDuring: snapshot.busy,
                });
                return result;
              };
            }""")

            with page.expect_response(
                lambda response: response.request.method == "POST"
                and response.url.endswith("/api/editor/film/insert-asset"),
                timeout=15000,
            ) as insert_response:
                page.locator("#fs-source-insert").click()
            response = insert_response.value
            body = response.json()
            assert response.status == 200, body
            payload = response.request.post_data_json
            assert payload["project_id"] == PROJECT_ID
            assert payload["base"] == initial["rev"]
            assert payload["asset_id"] == "source-video"
            assert payload["placement_mode"] == "overwrite"
            assert payload["track_id"] == "video-main"
            assert payload["at"] == 2
            assert abs(payload["source_in"] - 0.5) < 1e-9
            assert abs(payload["source_out"] - 1.5) < 1e-9
            assert payload["still_duration"] == 5
            inserted_id = body["inserted_clip_id"]
            new_rev = body["rev"]
            assert body["placement_mode"] == "overwrite"
            assert body["inserted_track_id"] == "video-main"
            assert new_rev != initial["rev"]

            audit = page.evaluate("window.__dispatchAudit")
            assert len(audit) == 1, audit
            assert audit[0]["kind"] == "source-monitor-overwrite", audit
            assert audit[0]["baseRevision"] == initial["rev"], audit
            assert audit[0]["operationCount"] == 1, audit
            assert audit[0]["busyDuring"] is True, audit
            assert audit[0]["pendingKindDuring"] == "source-monitor-overwrite", audit
            assert audit[0]["operation"]["op"] == "insert-asset", audit
            assert audit[0]["operation"]["placement_mode"] == "overwrite", audit
            assert audit[0]["operation"]["track_id"] == "video-main", audit
            assert audit[0]["operation"]["at"] == 2, audit
            assert abs(audit[0]["operation"]["source_in"] - 0.5) < 1e-9, audit
            assert abs(audit[0]["operation"]["source_out"] - 1.5) < 1e-9, audit

            _wait_store_ready(page, new_rev, inserted_id)
            page.wait_for_selector(f'#fs-timeline .fs-clip[data-clip="{inserted_id}"]', timeout=15000)
            assert page.evaluate("window.filmStudioStore.getSnapshot().playhead") == 2
            # The React busy state must not leave the insert button disabled.
            assert not page.locator("#fs-source-insert").is_disabled()

            # Disk FilmDocument: exactly one revision, target range replaced by
            # overwrite, later clips and other tracks are not rippled.
            persisted = fd.read_project_film(PROJECT_ID)
            assert persisted["rev"] == new_rev
            tracks = {track["id"]: track for track in persisted["doc"]["tracks"]}
            video_main = {clip["id"]: clip for clip in tracks["video-main"]["clips"]}
            assert video_main["video-before"]["attrs"]["src"].endswith("#t=0,2")
            assert float(video_main["video-before"]["attrs"]["at"]) == 0
            inserted = video_main[inserted_id]
            assert inserted["tag"] == "video"
            assert inserted["attrs"]["src"].endswith("#t=0.5,1.5")
            assert float(inserted["attrs"]["at"]) == 2
            right_pieces = [
                clip for clip in tracks["video-main"]["clips"]
                if clip["id"] not in {"video-before", "video-later", inserted_id}
            ]
            assert len(right_pieces) == 1
            assert right_pieces[0]["attrs"]["src"].endswith("#t=3,4")
            assert float(right_pieces[0]["attrs"]["at"]) == 3
            assert video_main["video-later"]["attrs"]["src"].endswith("#t=0,2")
            assert float(video_main["video-later"]["attrs"]["at"]) == 4
            assert tracks["video-secondary"] == initial_tracks["video-secondary"]
            assert tracks["audio-bed"] == initial_tracks["audio-bed"]
            after_overwrite_history = fd._history_read(PROJECT_ID)
            assert len(after_overwrite_history["past"]) == len(initial_history["past"]) + 1

            # Busy is rejected without a second request or write.
            before_busy_count = len(insert_requests)
            busy_probe = page.evaluate("""async () => {
              const store = window.filmStudioStore;
              const pending = store.dispatchTransaction({
                kind: 'busy-probe',
                baseRevision: store.getSnapshot().revision,
                operations: [],
                operationCount: 0,
              }, () => new Promise(resolve => setTimeout(() => resolve(true), 250)));
              const duringBusy = store.getSnapshot().busy;
              const result = await window.filmStudioInsertSource();
              const busyAfterCall = store.getSnapshot().busy;
              await pending;
              return {
                result,
                duringBusy,
                busyAfterCall,
                busyAfterSettle: store.getSnapshot().busy,
                revision: store.getSnapshot().revision,
              };
            }""")
            assert busy_probe["result"] is False, busy_probe
            assert busy_probe["duringBusy"] is True, busy_probe
            assert busy_probe["busyAfterCall"] is True, busy_probe
            assert busy_probe["busyAfterSettle"] is False, busy_probe
            assert busy_probe["revision"] == new_rev, busy_probe
            assert len(insert_requests) == before_busy_count
            assert fd.read_project_film(PROJECT_ID)["rev"] == new_rev

            # Restart / reload the Studio: the overwritten document is authoritative.
            _open_studio(page, source_env)
            page.wait_for_function(
                "rev => window.filmStudioStore?.getSnapshot().revision === rev",
                arg=new_rev, timeout=15000,
            )
            page.wait_for_selector(f'#fs-timeline .fs-clip[data-clip="{inserted_id}"]', timeout=15000)
            assert fd.read_project_film(PROJECT_ID)["rev"] == new_rev
            assert source_env["film_path"].read_bytes() != initial_bytes

            # One Undo restores the exact prior bytes and revision.
            _wait_inspector_settled(page)
            with page.expect_response(
                lambda response: response.request.method == "POST"
                and response.url.endswith("/api/editor/film/undo"),
                timeout=15000,
            ) as undo_response:
                page.evaluate("() => window.filmStudioUndo()")
            assert undo_response.value.status == 200
            page.wait_for_function("""async (args) => {
              const response = await fetch('/api/editor/film?project_id=' + encodeURIComponent(args.pid), {cache:'no-store'});
              if (!response.ok) return false;
              const doc = await response.json();
              const state = window.filmStudioStore?.getSnapshot();
              return doc.rev === args.rev && !!state && !state.busy && state.pendingTransaction === null && state.revision === args.rev;
            }""", arg={"pid": PROJECT_ID, "rev": initial["rev"]}, timeout=15000)
            assert source_env["film_path"].read_bytes() == initial_bytes
            assert fd.read_project_film(PROJECT_ID)["rev"] == initial["rev"]
            assert len(fd._history_read(PROJECT_ID)["past"]) == len(initial_history["past"])

            # Image still duration uses the same overwrite transaction path.
            page.evaluate("window.filmStudioLoadLibrary()")
            image_item = page.locator('[data-react-library-asset="source-image-a"] .fs-asset-name')
            image_item.wait_for(state="visible")
            image_item.click()
            page.wait_for_function("() => window.filmStudioSourceState()?.kind === 'image'")
            page.locator("#fs-source-placement").select_option("overwrite")
            page.eval_on_selector("#fs-source-still", """el => {
              el.value = '1.5'; el.dispatchEvent(new Event('input', {bubbles: true}));
            }""")
            assert page.evaluate("window.filmStudioSourceState().still") == 1.5
            page.evaluate("window.filmStudioSeek(0)")
            page.wait_for_function("() => window.filmStudioStore?.getSnapshot().playhead === 0")
            with page.expect_response(
                lambda response: response.request.method == "POST"
                and response.url.endswith("/api/editor/film/insert-asset"),
                timeout=15000,
            ) as image_response:
                page.locator("#fs-source-insert").click()
            image_reply = image_response.value
            image_body = image_reply.json()
            assert image_reply.status == 200, image_body
            image_payload = image_reply.request.post_data_json
            assert image_payload["placement_mode"] == "overwrite"
            assert image_payload["track_id"] == "video-main"
            assert image_payload["at"] == 0
            assert image_payload["still_duration"] == 1.5
            assert image_payload["source_in"] == 0
            assert image_payload["source_out"] == 1.5
            image_clip_id = image_body["inserted_clip_id"]
            image_clip = next(
                clip for track in fd.read_project_film(PROJECT_ID)["doc"]["tracks"]
                for clip in track["clips"] if clip["id"] == image_clip_id
            )
            assert image_clip["tag"] == "img"
            assert image_clip["attrs"]["src"].endswith("#t=0,1.5")
            assert float(image_clip["attrs"]["at"]) == 0
            _wait_inspector_settled(page)
            with page.expect_response(
                lambda response: response.request.method == "POST"
                and response.url.endswith("/api/editor/film/undo"),
                timeout=15000,
            ) as image_undo:
                page.evaluate("() => window.filmStudioUndo()")
            assert image_undo.value.status == 200
            page.wait_for_function("""async (args) => {
              const response = await fetch('/api/editor/film?project_id=' + encodeURIComponent(args.pid), {cache:'no-store'});
              if (!response.ok) return false;
              const doc = await response.json();
              const state = window.filmStudioStore?.getSnapshot();
              return doc.rev === args.rev && !!state && !state.busy && state.pendingTransaction === null && state.revision === args.rev;
            }""", arg={"pid": PROJECT_ID, "rev": initial["rev"]}, timeout=15000)
            assert source_env["film_path"].read_bytes() == initial_bytes

            # External stale revision: fail closed with REVISION_CONFLICT, keep
            # disk bytes untouched, show the conflict, and reload through the
            # existing pendingExternalRevision bridge.
            _open_video_source(page, via_bridge=True)
            page.locator("#fs-source-placement").select_option("overwrite")
            _set_source_time(page, 0.5)
            page.locator("#fs-source-mark-in").click()
            _set_source_time(page, 1.5)
            page.locator("#fs-source-mark-out").click()
            page.evaluate("window.filmStudioSeek(2)")
            page.wait_for_function("() => window.filmStudioStore?.getSnapshot().playhead === 2")
            assert not page.locator("#fs-source-insert").is_disabled()
            _wait_inspector_settled(page)

            stale_payload = fd.film_payload(PROJECT_ID, fd.read_project_film(PROJECT_ID))
            route_state = {"post_seen": False}
            page.route(
                re.compile(r".*/api/editor/film\?.*"),
                lambda route: route.continue_() if route_state["post_seen"] else route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps(stale_payload),
                ),
            )
            page.route(
                "**/api/editor/film/insert-asset",
                lambda route: (route_state.__setitem__("post_seen", True), route.continue_())[-1],
            )
            page.evaluate("""() => {
              window.__statusCalls = [];
              const originalStatus = window.filmStudioShowTimelineStatus;
              window.filmStudioShowTimelineStatus = function(message, kind) {
                window.__statusCalls.push({message: String(message || ''), kind: String(kind || '')});
                return originalStatus.apply(this, arguments);
              };
              window.__flushCalls = 0;
              const originalFlush = window.filmStudioFlushPendingExternalRevision;
              window.filmStudioFlushPendingExternalRevision = function() {
                window.__flushCalls += 1;
                return originalFlush.apply(this, arguments);
              };
            }""")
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
                page.locator("#fs-source-insert").click()
            assert stale_response.value.status == 409
            assert stale_response.value.json()["code"] == "REVISION_CONFLICT"
            assert fd.read_project_film(PROJECT_ID)["rev"] == external_state["rev"]
            assert source_env["film_path"].read_bytes() == external_bytes
            stale_clips = [
                clip for track in external_state["doc"]["tracks"] for clip in track["clips"]
            ]
            assert not any(clip["id"] == inserted_id for clip in stale_clips)

            page.wait_for_function(
                """rev => {
                  const state = window.filmStudioStore?.getSnapshot();
                  return !!state && !state.busy && state.pendingTransaction === null &&
                    state.pendingExternalRevision === '' && state.revision === rev;
                }""",
                arg=external_state["rev"], timeout=15000,
            )
            assert page.evaluate("window.__flushCalls") >= 1
            status_calls = page.evaluate("window.__statusCalls")
            assert any(
                call["kind"] == "error" and "revision" in call["message"]
                for call in status_calls
            ), status_calls
            assert fd.read_project_film(PROJECT_ID)["rev"] == external_state["rev"]
            assert source_env["film_path"].read_bytes() == external_bytes
            reloaded = fd.read_project_film(PROJECT_ID)
            assert not any(
                clip["id"] == inserted_id
                for track in reloaded["doc"]["tracks"] for clip in track["clips"]
            )
            reloaded_doc = page.evaluate("""async (pid) => {
              const response = await fetch('/api/editor/film?project_id=' + encodeURIComponent(pid), {cache:'no-store'});
              return response.json();
            }""", PROJECT_ID)
            assert reloaded_doc["rev"] == external_state["rev"]

            assert not page_errors, f"browser JavaScript errors: {page_errors}"
        finally:
            page.close()
            browser.close()
