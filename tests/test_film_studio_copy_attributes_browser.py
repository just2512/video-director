"""Real Chromium acceptance for exact-revision multi-clip copy/apply attributes.

Covers the React Studio copy-attributes flow end to end:
- copy from the inspected source clip, multi-select apply, single exact-revision
  POST /api/editor/film/edit (`require_base: true`), atomic result;
- stable clip IDs / timing / media refs preserved;
- undo restores every target and redo reapplies the whole batch;
- refresh persistence of applied attributes;
- stale revision and locked targets fail closed with zero partial writes
  (server behavior exercised through Chromium plus UI guards);
- incompatible targets and clearing the copied-state indicator.
"""
from __future__ import annotations

import importlib
import json
import threading
from http.server import ThreadingHTTPServer

from playwright.sync_api import sync_playwright

from video_director import film_document as fd

PROJECT_ID = "film-studio-copy-attributes-exact-browser"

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
  <unmatched id="clip-unmatched" at="20" data-unmatched-duration="2" data-unmatched-requirement="Close-up of the key" data-unmatched-reason="NO_CANDIDATE"></unmatched>
</section>
<section id="locked-track" data-label="锁定轨道" locked>
  <video id="clip-locked-track" data-asset-id="asset-locked-track"
    src="../assets/locked-track.mp4#t=0,2" at="24" title="Locked Track"></video>
</section>
<section id="clip-lock-track" data-label="片段锁">
  <video id="clip-locked-clip" data-asset-id="asset-locked-clip" data-clip-locked=""
    src="../assets/locked-clip.mp4#t=0,2" at="28" title="Locked Clip"></video>
</section>
</body></html>'''

FORBIDDEN_FIELDS = {
    "id", "src", "at", "duration", "class", "alt", "lang", "dir",
    "size", "style", "overrides", "volume_envelope",
    "data-clip-locked", "data-asset-id",
}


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


def _open_studio(page, port: int) -> None:
    response = page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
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
        PROJECT_ID,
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


def _select_source_and_targets(page, source_id: str, target_ids: list[str]) -> None:
    # Reset to an empty selection first: clicking an already-selected clip without
    # modifiers keeps the previous multi-selection, which would make Ctrl-clicks
    # toggle targets back out.
    page.evaluate("() => window.filmStudioSelectClip('')")
    for index, target_id in enumerate(target_ids):
        modifiers = ["Control"] if index else []
        _clip_locator(page, target_id).click(modifiers=modifiers)
    _clip_locator(page, source_id).click(modifiers=["Control"])
    try:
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
    except Exception as error:
        observed = page.evaluate(
            """() => {
              const state=window.filmStudioStore?.getSnapshot();
              const row=document.querySelector('#fs-timeline .fs-clip[data-clip="clip-target-2"] .fs-clip-title');
              const rect=row?.getBoundingClientRect();
              const point=rect?document.elementFromPoint(rect.left+rect.width/2,rect.top+rect.height/2):null;
              return {
                selectedId: state?.selectedId,
                selectedIds: Array.from(state?.selectedIds||[]),
                revision: state?.revision,
                pendingExternalRevision: state?.pendingExternalRevision,
                busy: state?.busy,
                pendingTransaction: state?.pendingTransaction,
                timelineGestureContext: state?.timelineGestureContext,
                timelineActiveDragIds: state?.timelineActiveDragIds,
                alert: document.getElementById('film-studio-alert')?.textContent||'',
                target2Rect: rect?{x:rect.x,y:rect.y,w:rect.width,h:rect.height}:null,
                target2PointElement: point?point.className||point.tagName:null,
                clipTitles: Array.from(document.querySelectorAll('#fs-timeline .fs-clip-title')).map(el=>el.textContent),
              };
            }"""
        )
        raise AssertionError(
            f"selection did not settle for source={source_id} targets={target_ids}: {observed}"
        ) from error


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


def _edit_request(page, project_id: str, base: str, ops: list[dict]) -> dict:
    """Issue an exact-revision batch edit through real Chromium fetch."""
    return page.evaluate(
        """async args => {
          const response=await fetch('/api/editor/film/edit',{
            method:'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({
              project_id:args.projectId,base:args.base,require_base:true,ops:args.ops
            })
          });
          let body=null;
          try{body=await response.json();}catch(error){body={_invalid_json:String(error)};}
          return {status:response.status,body};
        }""",
        {"projectId": project_id, "base": base, "ops": ops},
    )


def _feedback_text(page) -> str:
    return page.evaluate(
        "() => (document.querySelector('#fs-copy-attributes-feedback')?.textContent||'')"
    )


def _wait_feedback_contains(page, token: str) -> str:
    page.wait_for_function(
        "token => (document.querySelector('#fs-copy-attributes-feedback')?.textContent||'')"
        ".includes(token)",
        arg=token,
        timeout=5000,
    )
    return _feedback_text(page)


def test_copy_attributes_exact_revision_apply_undo_redo_and_fail_closed(tmp_path, monkeypatch):
    storage_root = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage_root))
    import webui.server as web_server

    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage_root

    project_root = storage_root / PROJECT_ID
    project_root.mkdir(parents=True)
    film_path = project_root / fd.FILM_NAME
    film_path.write_bytes(FILM.encode("utf-8"))
    original_bytes = film_path.read_bytes()
    initial = fd.read_project_film(PROJECT_ID)
    assert initial["exists"]
    before_revision = initial["rev"]
    initial_clips = _clips(PROJECT_ID)
    identity = {
        clip_id: {
            "at": clip["attrs"].get("at"),
            "src": clip["attrs"].get("src"),
            "class": clip["attrs"].get("class"),
            "asset": clip["attrs"].get("data-asset-id"),
        }
        for clip_id, clip in initial_clips.items()
    }
    assert set(initial_clips) >= {
        "clip-source", "clip-target-1", "clip-target-2", "clip-audio",
        "clip-image", "clip-unmatched", "clip-locked-track", "clip-locked-clip",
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

            def capture_edit(request):
                if request.method == "POST" and request.url.endswith("/api/editor/film/edit"):
                    try:
                        edit_requests.append(json.loads(request.post_data or "{}"))
                    except json.JSONDecodeError:
                        edit_requests.append({"_invalid_json": True})

            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on("request", capture_edit)
            try:
                _open_studio(page, server.server_port)
                for clip_id in (
                    "clip-source", "clip-target-1", "clip-target-2",
                    "clip-audio", "clip-image", "clip-unmatched",
                ):
                    _clip_locator(page, clip_id).wait_for(state="visible")

                # Stable selectors + initial empty copied-state indicator.
                section = page.locator(
                    '#fs-inspector [data-clip-attribute-copy="true"]'
                )
                section.wait_for(state="visible")
                assert page.locator(
                    '#fs-inspector [data-clip-attribute-indicator="true"]'
                ).count() == 0
                checkboxes = page.locator(
                    '#fs-inspector input[data-clip-copy-field]'
                )
                assert checkboxes.count() == 7
                for index in range(7):
                    assert checkboxes.nth(index).is_checked()
                assert page.locator(
                    '#fs-inspector [data-clip-copy-action="copy"]'
                ).count() == 1
                assert page.locator(
                    '#fs-inspector [data-clip-apply-action="apply"]'
                ).count() == 1

                # Copy source -> multi-select targets.
                _select_source_and_targets(
                    page, "clip-source", ["clip-target-1", "clip-target-2"]
                )
                page.locator("#fs-inspector #fs-copy-attributes").click()
                _wait_feedback_contains(page, "已复制")
                indicator = page.locator(
                    '#fs-inspector [data-clip-attribute-indicator="true"]'
                )
                indicator.wait_for(state="visible")
                assert indicator.get_attribute("data-clip-attribute-source") == "clip-source"
                assert indicator.get_attribute("data-clip-attribute-fields") == (
                    "speed,volume,muted,fade,title,data-film-grade,data-film-keyframes"
                )
                summary = page.locator("#fs-copy-target-summary")
                assert summary.get_attribute("data-clip-attribute-targets") == "2"
                assert summary.get_attribute("data-clip-attribute-compatible") == "2"
                assert summary.get_attribute("data-clip-attribute-incompatible") == ""

                # Clearing the copied-state indicator makes apply a no-op.
                page.locator('#fs-inspector [data-clip-attribute-clear="true"]').click()
                assert page.locator(
                    '#fs-inspector [data-clip-attribute-indicator="true"]'
                ).count() == 0
                assert "还没有复制的属性" in summary.text_content()
                page.locator("#fs-inspector #fs-apply-attributes-selected").click()
                _wait_feedback_contains(page, "还没有可应用的属性")
                assert len(edit_requests) == 0, edit_requests
                assert film_path.read_bytes() == original_bytes

                # Re-copy and apply to both selected targets in one exact-revision POST.
                page.locator("#fs-inspector #fs-copy-attributes").click()
                _wait_feedback_contains(page, "已复制")
                assert page.locator(
                    '#fs-inspector [data-clip-attribute-indicator="true"]'
                ).get_attribute("data-clip-attribute-source") == "clip-source"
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
                assert request.get("require_base") is True, request
                ops = request.get("ops") or []
                assert len(ops) == 14, request
                assert all(op.get("op") == "set" for op in ops), request
                assert {op.get("clip") for op in ops} == {"clip-target-1", "clip-target-2"}
                assert {op.get("field") for op in ops} == {
                    "speed", "volume", "muted", "fade", "title",
                    "data-film-grade", "data-film-keyframes",
                }
                assert not any(op.get("field") in FORBIDDEN_FIELDS for op in ops), request

                after_apply = fd.read_project_film(PROJECT_ID)
                after_apply_revision = after_apply["rev"]
                after_apply_bytes = film_path.read_bytes()
                assert after_apply_revision != before_revision
                applied = _clips(PROJECT_ID)
                for clip_id in ("clip-target-1", "clip-target-2"):
                    attrs = applied[clip_id]["attrs"]
                    assert attrs["speed"] == "1.5", attrs
                    assert attrs["volume"] == "0.8", attrs
                    assert attrs["muted"] == "", attrs
                    assert attrs["fade"] == "0.5,0.25", attrs
                    assert attrs["title"] == "Source Rich", attrs
                    assert json.loads(attrs["data-film-grade"])["basic"]["exposure_ev"] == 0.5
                    assert json.loads(attrs["data-film-keyframes"])[0]["property"] == "opacity"
                    assert attrs.get("at") == identity[clip_id]["at"], attrs
                    assert attrs.get("src") == identity[clip_id]["src"], attrs
                    assert attrs.get("class") == identity[clip_id]["class"], attrs
                    assert attrs.get("data-asset-id") == identity[clip_id]["asset"], attrs
                for clip_id in (
                    "clip-source", "clip-audio", "clip-image",
                    "clip-unmatched", "clip-locked-track", "clip-locked-clip",
                ):
                    attrs = applied[clip_id]["attrs"]
                    assert attrs.get("at") == identity[clip_id]["at"], (clip_id, attrs)
                    assert attrs.get("src") == identity[clip_id]["src"], (clip_id, attrs)
                assert applied["clip-source"]["attrs"]["title"] == "Source Rich"
                assert applied["clip-audio"]["attrs"].get("speed") is None
                assert applied["clip-image"]["attrs"]["title"] == "Image"
                assert applied["clip-locked-track"]["attrs"]["title"] == "Locked Track"
                assert applied["clip-locked-clip"]["attrs"]["title"] == "Locked Clip"

                # Refresh persistence: reload the real page and inspect the targets.
                page.reload(wait_until="domcontentloaded")
                _open_studio(page, server.server_port)
                _wait_idle(page, after_apply_revision)
                _clip_locator(page, "clip-target-1").click()
                page.wait_for_function(
                    """() => {
                      const inspector=document.querySelector('[data-react-clip-inspector="true"]');
                      return inspector?.getAttribute('data-clip-form-id')==='clip-target-1';
                    }""",
                    timeout=5000,
                )
                assert page.locator("#fs-inspector #fs-field-title").input_value() == "Source Rich"
                assert page.locator("#fs-inspector #fs-field-speed").input_value() == "1.5"
                assert page.locator("#fs-inspector #fs-field-volume").input_value() == "0.8"
                assert page.locator("#fs-inspector #fs-field-muted").input_value() == "true"
                assert page.locator("#fs-inspector #fs-field-fade-in").input_value() == "0.5"
                assert page.locator("#fs-inspector #fs-field-fade-out").input_value() == "0.25"

                # One undo restores every target and the exact original document.
                page.wait_for_function(
                    """revision => {
                      const state=window.filmStudioStore?.getSnapshot();
                      return !!state && !state.busy && state.revision===revision;
                    }""",
                    arg=after_apply_revision,
                    timeout=10000,
                )
                with page.expect_response(
                    lambda item: item.request.method == "POST"
                    and item.url.endswith("/api/editor/film/undo"),
                    timeout=10000,
                ) as undo_response:
                    page.evaluate("() => window.filmStudioUndo()")
                assert undo_response.value.status == 200
                _wait_idle(page, before_revision)
                assert film_path.read_bytes() == original_bytes
                undone = _clips(PROJECT_ID)
                for clip_id in ("clip-target-1", "clip-target-2"):
                    assert undone[clip_id]["attrs"].get("speed") is None
                    assert undone[clip_id]["attrs"].get("muted") is None
                    assert undone[clip_id]["attrs"].get("fade") is None
                    assert undone[clip_id]["attrs"].get("data-film-grade") is None
                    assert undone[clip_id]["attrs"].get("data-film-keyframes") is None
                assert undone["clip-target-1"]["attrs"]["title"] == "Target One"
                assert undone["clip-target-2"]["attrs"]["title"] == "Target Two"
                assert undone["clip-target-2"]["attrs"]["volume"] == "0.5"

                # Redo reapplies the same single batch transaction.
                page.wait_for_function(
                    """revision => {
                      const state=window.filmStudioStore?.getSnapshot();
                      return !!state && !state.busy && state.revision===revision;
                    }""",
                    arg=before_revision,
                    timeout=10000,
                )
                with page.expect_response(
                    lambda item: item.request.method == "POST"
                    and item.url.endswith("/api/editor/film/redo"),
                    timeout=10000,
                ) as redo_response:
                    page.evaluate("() => window.filmStudioRedo()")
                assert redo_response.value.status == 200
                _wait_idle(page, after_apply_revision)
                assert film_path.read_bytes() == after_apply_bytes
                redone = _clips(PROJECT_ID)
                for clip_id in ("clip-target-1", "clip-target-2"):
                    assert redone[clip_id]["attrs"]["speed"] == "1.5"
                    assert redone[clip_id]["attrs"]["volume"] == "0.8"
                    assert redone[clip_id]["attrs"]["title"] == "Source Rich"

                # Re-copy after the reload (the clipboard is session memory only).
                _select_source_and_targets(
                    page, "clip-source", ["clip-target-1", "clip-target-2"]
                )
                page.locator("#fs-inspector #fs-copy-attributes").click()
                _wait_feedback_contains(page, "已复制")

                # Incompatible target type: rejected atomically before any request.
                _select_source_and_targets(page, "clip-source", ["clip-audio"])
                summary = page.locator("#fs-copy-target-summary")
                assert summary.get_attribute("data-clip-attribute-targets") == "1"
                assert summary.get_attribute("data-clip-attribute-compatible") == "0"
                assert summary.get_attribute("data-clip-attribute-incompatible") == "clip-audio"
                requests_before_reject = len(edit_requests)
                page.locator("#fs-inspector #fs-apply-attributes-selected").click()
                _wait_feedback_contains(page, "不支持目标片段")
                assert len(edit_requests) == requests_before_reject, edit_requests
                assert film_path.read_bytes() == after_apply_bytes

                # Unmatched slots also reject grade/keyframes rather than partially applying.
                _select_source_and_targets(page, "clip-source", ["clip-unmatched"])
                assert summary.get_attribute("data-clip-attribute-incompatible") == "clip-unmatched"
                page.locator("#fs-inspector #fs-apply-attributes-selected").click()
                _wait_feedback_contains(page, "不支持目标片段")
                assert len(edit_requests) == requests_before_reject, edit_requests
                assert film_path.read_bytes() == after_apply_bytes

                # One locked target rejects the whole batch (clip lock and track lock).
                _select_source_and_targets(
                    page, "clip-source", ["clip-target-1", "clip-locked-clip"]
                )
                assert summary.get_attribute("data-clip-attribute-targets") == "2"
                assert summary.get_attribute("data-clip-attribute-compatible") == "1"
                assert summary.get_attribute("data-clip-attribute-incompatible") == "clip-locked-clip"
                page.locator("#fs-inspector #fs-apply-attributes-selected").click()
                _wait_feedback_contains(page, "已锁定")
                assert len(edit_requests) == requests_before_reject, edit_requests
                assert film_path.read_bytes() == after_apply_bytes

                _select_source_and_targets(page, "clip-source", ["clip-locked-track"])
                page.locator("#fs-inspector #fs-apply-attributes-selected").click()
                _wait_feedback_contains(page, "所在轨道已锁定")
                assert len(edit_requests) == requests_before_reject, edit_requests
                assert film_path.read_bytes() == after_apply_bytes

                # Server behavior through real Chromium: a stale exact-revision batch
                # returns 409 REVISION_CONFLICT and writes nothing.
                current_revision = after_apply_revision
                external = _edit_request(
                    page, PROJECT_ID, current_revision,
                    [{"op": "set", "clip": "clip-image", "field": "title", "value": "External"}],
                )
                assert external["status"] == 200, external
                changed_revision = external["body"].get("rev")
                assert changed_revision and changed_revision != current_revision, external
                bytes_after_external = film_path.read_bytes()
                stale = _edit_request(
                    page, PROJECT_ID, current_revision,
                    [
                        {"op": "set", "clip": "clip-target-1", "field": "title", "value": "Stale Batch"},
                        {"op": "set", "clip": "clip-target-2", "field": "title", "value": "Stale Batch"},
                    ],
                )
                assert stale["status"] == 409, stale
                assert stale["body"].get("ok") is False, stale
                assert stale["body"].get("code") == "REVISION_CONFLICT", stale
                assert film_path.read_bytes() == bytes_after_external
                assert _clip(PROJECT_ID, "clip-target-1")["attrs"]["title"] == "Source Rich"
                assert _clip(PROJECT_ID, "clip-target-2")["attrs"]["title"] == "Source Rich"
                assert _clip(PROJECT_ID, "clip-image")["attrs"]["title"] == "External"
                assert fd.read_project_film(PROJECT_ID)["rev"] == changed_revision

                # Server behavior through real Chromium: a batch containing one locked
                # target fails closed and leaves the unlocked target untouched.
                locked_clip = _edit_request(
                    page, PROJECT_ID, changed_revision,
                    [
                        {"op": "set", "clip": "clip-target-1", "field": "title", "value": "Should Not Write"},
                        {"op": "set", "clip": "clip-locked-clip", "field": "title", "value": "Should Not Write"},
                    ],
                )
                assert locked_clip["status"] == 409, locked_clip
                assert locked_clip["body"].get("code") == "CLIP_LOCKED", locked_clip
                assert film_path.read_bytes() == bytes_after_external
                assert _clip(PROJECT_ID, "clip-target-1")["attrs"]["title"] == "Source Rich"
                assert _clip(PROJECT_ID, "clip-locked-clip")["attrs"]["title"] == "Locked Clip"
                locked_track = _edit_request(
                    page, PROJECT_ID, changed_revision,
                    [
                        {"op": "set", "clip": "clip-target-1", "field": "title", "value": "Should Not Write"},
                        {"op": "set", "clip": "clip-locked-track", "field": "title", "value": "Should Not Write"},
                    ],
                )
                assert locked_track["status"] == 409, locked_track
                assert locked_track["body"].get("code") == "TRACK_LOCKED", locked_track
                assert film_path.read_bytes() == bytes_after_external
                assert _clip(PROJECT_ID, "clip-target-1")["attrs"]["title"] == "Source Rich"
                assert _clip(PROJECT_ID, "clip-locked-track")["attrs"]["title"] == "Locked Track"
                assert fd.read_project_film(PROJECT_ID)["rev"] == changed_revision

                # UI stale-revision path: with an unsaved inspector draft and a pending
                # external revision, apply refuses without sending any edit request.
                page.wait_for_function(
                    """revision => {
                      const state=window.filmStudioStore?.getSnapshot();
                      return !!state && state.revision===revision &&
                        !state.pendingExternalRevision && !state.busy;
                    }""",
                    arg=changed_revision,
                    timeout=10000,
                )
                _select_source_and_targets(
                    page, "clip-source", ["clip-target-1", "clip-target-2"]
                )
                title_input = page.locator("#fs-inspector #fs-field-title")
                title_input.fill("temporary inspector draft")
                external_2 = _edit_request(
                    page, PROJECT_ID, changed_revision,
                    [{"op": "set", "clip": "clip-image", "field": "title", "value": "External 2"}],
                )
                assert external_2["status"] == 200, external_2
                changed_revision_2 = external_2["body"].get("rev")
                assert changed_revision_2 and changed_revision_2 != changed_revision, external_2
                page.wait_for_function(
                    """args => {
                      const state=window.filmStudioStore?.getSnapshot();
                      return !!state && state.revision===args.stale &&
                        state.pendingExternalRevision===args.changed;
                    }""",
                    arg={"stale": changed_revision, "changed": changed_revision_2},
                    timeout=5000,
                )
                stale_bytes = film_path.read_bytes()
                requests_before_stale_ui = len(edit_requests)
                page.locator("#fs-inspector #fs-apply-attributes-selected").click()
                _wait_feedback_contains(page, "批量应用属性失败")
                assert len(edit_requests) == requests_before_stale_ui, edit_requests
                assert film_path.read_bytes() == stale_bytes
                assert _clip(PROJECT_ID, "clip-target-1")["attrs"]["title"] == "Source Rich"
                assert _clip(PROJECT_ID, "clip-target-2")["attrs"]["title"] == "Source Rich"
                assert _clip(PROJECT_ID, "clip-image")["attrs"]["title"] == "External 2"

                title_input.fill("Source Rich")
                page.evaluate("() => window.filmStudioFlushPendingExternalRevision?.()")
                page.wait_for_function(
                    """revision => {
                      const state=window.filmStudioStore?.getSnapshot();
                      return !!state && state.revision===revision &&
                        !state.pendingExternalRevision;
                    }""",
                    arg=changed_revision_2,
                    timeout=10000,
                )
                # The reload re-renders the React timeline asynchronously; wait for
                # the new clip title to be painted before clicking selection again.
                page.wait_for_function(
                    """() => {
                      const title=document.querySelector(
                        '#fs-timeline .fs-clip[data-clip="clip-image"] .fs-clip-title');
                      const state=window.filmStudioStore?.getSnapshot();
                      return !!title && title.textContent.includes('External 2') &&
                        !!state && !state.busy && !state.pendingExternalRevision;
                    }""",
                    timeout=10000,
                )

                # Clearing copied state is visible and prevents further applies.
                _select_source_and_targets(
                    page, "clip-source", ["clip-target-1", "clip-target-2"]
                )
                page.locator("#fs-inspector #fs-copy-attributes").click()
                _wait_feedback_contains(page, "已复制")
                page.locator('#fs-inspector [data-clip-attribute-clear="true"]').click()
                assert page.locator(
                    '#fs-inspector [data-clip-attribute-indicator="true"]'
                ).count() == 0
                requests_before_clear = len(edit_requests)
                final_bytes = film_path.read_bytes()
                page.locator("#fs-inspector #fs-apply-attributes-selected").click()
                _wait_feedback_contains(page, "还没有可应用的属性")
                assert len(edit_requests) == requests_before_clear, edit_requests
                assert film_path.read_bytes() == final_bytes

                assert not page_errors, f"browser JavaScript errors: {page_errors}"
            finally:
                page.close()
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
