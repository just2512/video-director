"""Real Chromium acceptance for clip attribute copy and fail-closed bulk apply."""
from __future__ import annotations

import importlib
import json
import threading
from http.server import ThreadingHTTPServer

from playwright.sync_api import sync_playwright

from video_director import film_document as fd

FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=1920,height=1080">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#182030}</style></head>
<body>
<section id="video-main" data-label="主画面">
  <video id="clip-source" class="video-clip" data-asset-id="asset-source"
    src="../assets/source.mp4#t=0,2" at="0" speed="1.5" volume="0.8" muted=""
    fade="0.5,0.25" title="Source Rich"
    data-film-grade='{"version":1,"space":"rec709","basic":{"exposure_ev":0.5,"contrast":1.1,"temperature_shift":0,"tint_shift":0,"saturation":1}}'
    data-film-keyframes='[{"property":"opacity","keyframes":[{"at":0,"value":1,"easing":"linear"},{"at":1,"value":0.5,"easing":"ease_in"}]}]'></video>
  <video id="clip-target-1" class="video-clip" data-asset-id="asset-target-1"
    src="../assets/target-1.mp4#t=0,2" at="4" title="Target One"></video>
  <video id="clip-target-2" class="video-clip" data-asset-id="asset-target-2"
    src="../assets/target-2.mp4#t=0,2" at="8" title="Target Two" volume="0.5"></video>
  <audio id="clip-audio" src="../assets/audio.mp3#t=0,2" at="12"></audio>
  <img id="clip-image" data-asset-id="asset-image" src="../assets/image.png#t=0,3" at="16" title="Image"></img>
</section>
<section id="locked-track" data-label="锁定轨道" locked>
  <video id="clip-locked-track" data-asset-id="asset-locked-track"
    src="../assets/locked-track.mp4#t=0,2" at="20" title="Locked Track"></video>
</section>
<section id="clip-lock-track" data-label="片段锁">
  <video id="clip-locked-clip" data-asset-id="asset-locked-clip" data-clip-locked=""
    src="../assets/locked-clip.mp4#t=0,2" at="24" title="Locked Clip"></video>
</section>
</body></html>'''


def _clips(project_id: str) -> dict[str, dict]:
    state = fd.read_project_film(project_id)
    return {
        str(clip["id"]): clip
        for track in state["doc"]["tracks"]
        for clip in track["clips"]
    }


def _clip(project_id: str, clip_id: str) -> dict:
    return _clips(project_id)[clip_id]


def _clip_locator(page, clip_id: str):
    return page.locator(
        f'#fs-timeline .fs-clip[data-clip="{clip_id}"] .fs-clip-title'
    )


def _select_source_and_targets(page, source_id: str, target_ids: list[str]) -> None:
    for index, target_id in enumerate(target_ids):
        modifiers = ["Control"] if index else []
        _clip_locator(page, target_id).click(modifiers=modifiers)
    _clip_locator(page, source_id).click(modifiers=["Control"])
    page.wait_for_function(
        """args => {
          const state=window.filmStudioStore?.getSnapshot();
          const ids=state?.selectedIds||[];
          return state?.selectedId===args.source &&
            args.targets.every(id=>ids.includes(id));
        }""",
        arg={"source": source_id, "targets": target_ids},
        timeout=5000,
    )


def _wait_idle(page, revision: str | None = None) -> None:
    page.wait_for_function(
        """revision => {
          const state=window.filmStudioStore?.getSnapshot();
          return !!state && !state.busy && state.pendingTransaction===null &&
            (revision===null || state.revision===revision);
        }""",
        arg=revision,
        timeout=10000,
    )


def test_clip_attribute_copy_and_bulk_apply_are_one_fail_closed_transaction(
    tmp_path, monkeypatch
):
    storage_root = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage_root))
    import webui.server as web_server

    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage_root

    project_id = "film-studio-clip-attribute-bulk-browser"
    project_root = storage_root / project_id
    project_root.mkdir(parents=True)
    film_path = project_root / fd.FILM_NAME
    film_path.write_bytes(FILM.encode("utf-8"))
    original_bytes = film_path.read_bytes()
    initial = fd.read_project_film(project_id)
    assert initial["exists"]
    before_revision = initial["rev"]
    initial_clips = _clips(project_id)
    identity = {
        clip_id: {
            "at": clip["attrs"]["at"],
            "src": clip["attrs"]["src"],
            "class": clip["attrs"].get("class"),
            "asset": clip["attrs"].get("data-asset-id"),
        }
        for clip_id, clip in initial_clips.items()
    }
    assert set(initial_clips) >= {
        "clip-source", "clip-target-1", "clip-target-2", "clip-audio",
        "clip-image", "clip-locked-track", "clip-locked-clip",
    }

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            page_errors: list[str] = []
            edit_requests: list[dict] = []
            history_requests: list[dict] = []

            def capture_edit(request):
                if request.method == "POST" and request.url.endswith("/api/editor/film/edit"):
                    try:
                        edit_requests.append(json.loads(request.post_data or "{}"))
                    except json.JSONDecodeError:
                        edit_requests.append({"_invalid_json": True})

            def capture_history(request):
                if request.method == "POST" and request.url.endswith(
                    ("/api/editor/film/undo", "/api/editor/film/redo")
                ):
                    history_requests.append({
                        "action": request.url.rsplit("/", 1)[-1],
                        "payload": request.post_data_json,
                    })

            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on("request", capture_edit)
            page.on("request", capture_history)
            try:
                response = page.goto(
                    f"http://127.0.0.1:{server.server_port}/",
                    wait_until="domcontentloaded",
                )
                assert response and response.status == 200
                page.wait_for_function("typeof window.filmStudioToggle === 'function'")
                page.locator("#tab-editor").click()
                page.locator("#pane-editor").wait_for(state="visible")
                page.wait_for_function(
                    "() => { const select=document.querySelector('#editor-project'); "
                    "return !!select && select.options.length > 0; }"
                )
                page.evaluate(
                    """pid => {
                      const select=document.querySelector('#editor-project');
                      let option=[...select.options].find(item=>item.value===pid);
                      if(!option){option=new Option(pid,pid);select.add(option);}
                      select.value=pid;
                    }""",
                    project_id,
                )
                page.evaluate("window.filmStudioToggle()")
                page.locator("#film-studio-panel.fs-studio-expanded").wait_for(state="visible")
                page.wait_for_function(
                    "() => typeof window.filmStudioReactTimeline?.renderSurface === 'function' "
                    "&& !!document.querySelector('.fs-react-timeline-surface')",
                    timeout=10000,
                )
                for clip_id in ("clip-source", "clip-target-1", "clip-target-2", "clip-audio"):
                    _clip_locator(page, clip_id).wait_for(state="visible")

                # Copy from the inspected source and apply to every other selected video.
                _select_source_and_targets(
                    page, "clip-source", ["clip-target-1", "clip-target-2"]
                )
                page.locator("#fs-inspector #fs-copy-attributes").wait_for(state="visible")
                checkboxes = page.locator(
                    '#fs-inspector input[id^="fs-copy-field-"]'
                )
                assert checkboxes.count() == 7
                for index in range(7):
                    assert checkboxes.nth(index).is_checked()
                page.locator("#fs-inspector #fs-copy-attributes").click()
                page.wait_for_function(
                    "() => (document.querySelector('#fs-copy-attributes-feedback')?.textContent||'')"
                    ".includes('已复制')",
                    timeout=5000,
                )

                with page.expect_response(
                    lambda item: item.request.method == "POST"
                    and item.url.endswith("/api/editor/film/edit"),
                    timeout=10000,
                ) as edit_response:
                    page.locator("#fs-inspector #fs-apply-attributes-selected").click()
                assert edit_response.value.status == 200
                page.wait_for_function(
                    """revision => {
                      const state=window.filmStudioStore?.getSnapshot();
                      return !!state && !state.busy && state.pendingTransaction===null &&
                        state.revision!==revision;
                    }""",
                    arg=before_revision,
                    timeout=10000,
                )
                assert len(edit_requests) == 1, edit_requests
                request = edit_requests[0]
                assert request.get("base") == before_revision, request
                ops = request.get("ops") or []
                assert len(ops) == 14, request
                assert all(op.get("op") == "set" for op in ops), request
                assert {op.get("clip") for op in ops} == {"clip-target-1", "clip-target-2"}
                assert {op.get("field") for op in ops} == {
                    "speed", "volume", "muted", "fade", "title",
                    "data-film-grade", "data-film-keyframes",
                }
                forbidden = {
                    "id", "src", "at", "duration", "class", "alt", "lang", "dir",
                    "size", "style", "overrides", "volume_envelope",
                    "data-clip-locked", "data-asset-id",
                }
                assert not any(op.get("field") in forbidden for op in ops), request

                after_apply = fd.read_project_film(project_id)
                after_apply_revision = after_apply["rev"]
                after_apply_bytes = film_path.read_bytes()
                assert after_apply_revision != before_revision
                applied = _clips(project_id)
                for clip_id in ("clip-target-1", "clip-target-2"):
                    attrs = applied[clip_id]["attrs"]
                    assert attrs["speed"] == "1.5", attrs
                    assert attrs["volume"] == "0.8", attrs
                    assert attrs["muted"] == "", attrs
                    assert attrs["fade"] == "0.5,0.25", attrs
                    assert attrs["title"] == "Source Rich", attrs
                    grade = json.loads(attrs["data-film-grade"])
                    assert grade["version"] == 1, grade
                    assert grade["basic"]["exposure_ev"] == 0.5, grade
                    assert grade["basic"]["contrast"] == 1.1, grade
                    keyframes = json.loads(attrs["data-film-keyframes"])
                    assert [channel["property"] for channel in keyframes] == ["opacity"]
                    assert keyframes[0]["keyframes"][0]["value"] == 1
                    assert keyframes[0]["keyframes"][1]["value"] == 0.5
                    assert attrs["at"] == identity[clip_id]["at"], attrs
                    assert attrs["src"] == identity[clip_id]["src"], attrs
                    assert attrs.get("class") == identity[clip_id]["class"], attrs
                    assert attrs.get("data-asset-id") == identity[clip_id]["asset"], attrs
                assert _clip(project_id, "clip-source")["attrs"]["title"] == "Source Rich"

                # One undo restores every target and the exact original document.
                with page.expect_response(
                    lambda item: item.request.method == "POST"
                    and item.url.endswith("/api/editor/film/undo"),
                    timeout=10000,
                ) as undo_response:
                    page.evaluate("() => window.filmStudioUndo()")
                assert undo_response.value.status == 200
                _wait_idle(page, before_revision)
                assert film_path.read_bytes() == original_bytes
                undone = _clips(project_id)
                for clip_id in ("clip-target-1", "clip-target-2"):
                    assert undone[clip_id]["attrs"].get("speed") is None
                    assert undone[clip_id]["attrs"]["title"] == identity_title(clip_id)

                # Redo reapplies the same single batch transaction.
                with page.expect_response(
                    lambda item: item.request.method == "POST"
                    and item.url.endswith("/api/editor/film/redo"),
                    timeout=10000,
                ) as redo_response:
                    page.evaluate("() => window.filmStudioRedo()")
                assert redo_response.value.status == 200
                _wait_idle(page, after_apply_revision)
                assert film_path.read_bytes() == after_apply_bytes
                redone = _clips(project_id)
                for clip_id in ("clip-target-1", "clip-target-2"):
                    assert redone[clip_id]["attrs"]["speed"] == "1.5"
                    assert redone[clip_id]["attrs"]["title"] == "Source Rich"
                assert len(history_requests) == 2, history_requests
                assert {item["action"] for item in history_requests} == {"undo", "redo"}

                # An audio target cannot accept Grade/keyframes: reject the whole batch.
                _select_source_and_targets(page, "clip-source", ["clip-audio"])
                edits_before_reject = len(edit_requests)
                page.locator("#fs-inspector #fs-apply-attributes-selected").click()
                page.wait_for_function(
                    "() => (document.querySelector('#fs-copy-attributes-feedback')?.textContent||'')"
                    ".includes('不支持目标片段')",
                    timeout=5000,
                )
                assert len(edit_requests) == edits_before_reject, edit_requests
                assert film_path.read_bytes() == after_apply_bytes
                assert page.evaluate(
                    "window.filmStudioStore.getSnapshot().revision"
                ) == after_apply_revision

                # A clip-level lock rejects the whole batch before any request.
                _select_source_and_targets(page, "clip-source", ["clip-locked-clip"])
                page.locator("#fs-inspector #fs-apply-attributes-selected").click()
                page.wait_for_function(
                    "() => (document.querySelector('#fs-copy-attributes-feedback')?.textContent||'')"
                    ".includes('已锁定')",
                    timeout=5000,
                )
                assert len(edit_requests) == edits_before_reject, edit_requests
                assert film_path.read_bytes() == after_apply_bytes

                # A locked target track rejects too, again without a commit.
                _select_source_and_targets(page, "clip-source", ["clip-locked-track"])
                page.locator("#fs-inspector #fs-apply-attributes-selected").click()
                page.wait_for_function(
                    "() => (document.querySelector('#fs-copy-attributes-feedback')?.textContent||'')"
                    ".includes('所在轨道已锁定')",
                    timeout=5000,
                )
                assert len(edit_requests) == edits_before_reject, edit_requests
                assert film_path.read_bytes() == after_apply_bytes

                # A concurrent revision makes the stored transaction reject without
                # touching any target; the event stream reports the external revision.
                # Leave one Inspector draft so the auto-reload waits instead of
                # silently replacing the inspected clip under the pending batch.
                _select_source_and_targets(
                    page, "clip-source", ["clip-target-1", "clip-target-2"]
                )
                title_input = page.locator("#fs-inspector #fs-field-title")
                title_input.fill("temporary inspector draft")
                external = page.evaluate(
                    """async args => {
                      const response=await fetch('/api/editor/film/edit',{
                        method:'POST',headers:{'Content-Type':'application/json'},
                        body:JSON.stringify({
                          project_id:args.projectId,base:args.revision,
                          ops:[{op:'set',clip:'clip-image',field:'title',value:'External'}]
                        })
                      });
                      return {status:response.status,body:await response.json()};
                    }""",
                    {"projectId": project_id, "revision": after_apply_revision},
                )
                assert external["status"] == 200, external
                changed_revision = external["body"].get("rev")
                assert changed_revision and changed_revision != after_apply_revision, external
                page.wait_for_function(
                    """args => {
                      const state=window.filmStudioStore?.getSnapshot();
                      return !!state && state.revision===args.stale &&
                        state.pendingExternalRevision===args.changed;
                    }""",
                    arg={"stale": after_apply_revision, "changed": changed_revision},
                    timeout=5000,
                )
                stale_bytes = film_path.read_bytes()
                requests_before_stale = len(edit_requests)
                page.locator("#fs-inspector #fs-apply-attributes-selected").click()
                page.wait_for_function(
                    "() => (document.querySelector('#fs-copy-attributes-feedback')?.textContent||'')"
                    ".includes('批量应用属性失败')",
                    timeout=5000,
                )
                assert len(edit_requests) == requests_before_stale, edit_requests
                assert film_path.read_bytes() == stale_bytes
                assert _clip(project_id, "clip-target-1")["attrs"]["title"] == "Source Rich"
                assert _clip(project_id, "clip-target-2")["attrs"]["title"] == "Source Rich"
                assert _clip(project_id, "clip-image")["attrs"]["title"] == "External"

                title_input.fill("Source Rich")
                page.evaluate("() => window.filmStudioFlushPendingExternalRevision?.()")
                page.wait_for_function(
                    """revision => {
                      const state=window.filmStudioStore?.getSnapshot();
                      return !!state && state.revision===revision &&
                        !state.pendingExternalRevision;
                    }""",
                    arg=changed_revision,
                    timeout=10000,
                )
                assert not page_errors, f"browser JavaScript errors: {page_errors}"
            finally:
                page.close()
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def identity_title(clip_id: str) -> str:
    return {
        "clip-target-1": "Target One",
        "clip-target-2": "Target Two",
    }[clip_id]
