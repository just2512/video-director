"""Real Studio browser contract for canvas edits, undo/redo and reload persistence."""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

from playwright.async_api import async_playwright

from video_director import film_document as fd

FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=1920,height=1080">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#182030}</style></head>
<body><section id="scene-track" data-label="网页镜头">
<iframe id="scene-clip" src="scenes/title.html#t=0,5" at="0"
style="left:0px;top:0px;width:1920px;height:1080px"></iframe>
</section></body></html>'''


SCENE = '''<!doctype html>
<html><head><meta charset="utf-8"><style>
html,body{margin:0;width:100%;height:100%;overflow:hidden;background:transparent}
#title{position:fixed;left:40px;top:50px;width:250px;height:70px;color:#ffffff;
font:700 32px sans-serif}
</style></head><body><div id="title">Original title</div><script>
window.film={duration:5,ready:document.fonts.ready,frame:function(t){
 document.documentElement.dataset.frameTime=String(t);
}};
</script></body></html>'''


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
    await page.locator('#fs-timeline .fs-clip[data-clip="scene-clip"]').wait_for(state="visible")


async def _wait_film_saved(page, project_id: str, previous_rev: str, timeout: float = 15.0) -> None:
    """等保存完成：轮询磁盘 revision 变化（保存成功的确定信号，不依赖 toast
    文本时序——toast 3 秒自动消失，等待文本会引入竞态）。"""
    import time as _time
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        if fd.read_project_film(project_id)["rev"] != previous_rev:
            await page.wait_for_function(
                "() => window.filmStudioStore?.getSnapshot?.().busy === false",
                timeout=10000,
            )
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"film.html revision 未在 {timeout}s 内从 {previous_rev[:8]} 前进")


def _clip(project_id: str) -> dict:
    state = fd.read_project_film(project_id)
    track = next(track for track in state["doc"]["tracks"] if track["id"] == "scene-track")
    return track["clips"][0]


def _overrides(project_id: str) -> list[dict]:
    value = _clip(project_id)["attrs"].get("overrides") or "[]"
    return json.loads(value)


def test_studio_canvas_edit_undo_redo_and_persistence_after_reload(tmp_path, monkeypatch):
    storage_root = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage_root))
    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage_root

    project_id = "studio-canvas-history-browser"
    project_root = storage_root / project_id
    (project_root / "scenes").mkdir(parents=True)
    (project_root / fd.FILM_NAME).write_bytes(FILM.encode("utf-8"))
    (project_root / "scenes" / "title.html").write_bytes(SCENE.encode("utf-8"))
    assert fd.read_project_film(project_id)["exists"]

    results_dir = Path(os.environ.get("VIDEO_DIRECTOR_TEST_RESULTS", str(tmp_path / "test-results")))
    results_dir.mkdir(parents=True, exist_ok=True)
    trace_path = results_dir / "film-studio-canvas-history-trace.zip"

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            context = await browser.new_context(viewport={"width": 1440, "height": 1000})
            tracing = False
            page = await context.new_page()
            page_errors: list[str] = []
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            # Emit pointer and postMessage traces from every frame into the top page.
            # The migrated scene iframe is sandboxed, so the parent cannot inspect
            # its DOM directly; this test-only trace makes the boundary observable.
            await page.add_init_script("""(() => {
              const isTop = window === window.top;
              if (isTop) window.__vdCanvasTrace = [];
              const emit = (record) => {
                try { window.top.postMessage({type:'vd-canvas-test-trace', record}, '*'); } catch (_) {}
              };
              window.addEventListener('message', (event) => {
                const message = event.data || {};
                if (typeof message.type === 'string' && message.type.indexOf('film-') === 0) {
                  emit({event:'message', context:location.href, type:message.type,
                    origin:event.origin, sourceIsParent:event.source===window.parent,
                    enabled:message.enabled, clipId:message.clipId, selector:message.selector});
                }
              });
              document.addEventListener('pointerdown', (event) => {
                const target=event.target;
                emit({event:'pointerdown', context:location.href,
                  targetTag:target&&target.tagName, targetId:target&&target.id,
                  targetClass:target&&String(target.className||''),
                  pointerEvents:target&&getComputedStyle(target).pointerEvents,
                  x:event.clientX,y:event.clientY});
              }, true);
              if (isTop) window.addEventListener('message', (event) => {
                if (event.data&&event.data.type==='vd-canvas-test-trace'&&Array.isArray(window.__vdCanvasTrace)) {
                  window.__vdCanvasTrace.push(event.data.record);
                  if (window.__vdCanvasTrace.length>300) window.__vdCanvasTrace.shift();
                }
              });
            })();""")
            try:
                await context.tracing.start(screenshots=True, snapshots=True, sources=True)
                tracing = True
                await _open_studio(page, server.server_port, project_id)
                has_react_assets = await page.evaluate(
                    "() => typeof window.filmStudioReactAssets?.render === 'function'"
                )
                if has_react_assets:
                    await page.locator("#fs-assets-list [data-react-asset-list]").wait_for(state="attached", timeout=10000)
                    assert await page.locator("#fs-assets-list [data-react-asset-clip]").count() == 1
                else:
                    assert await page.locator("#fs-assets-list [data-react-asset-list]").count() == 0
                has_react_timeline = await page.evaluate(
                    "() => typeof window.filmStudioReactTimeline?.renderSurface === 'function'"
                )
                if has_react_timeline:
                    await page.locator('#fs-timeline [data-react-timeline-surface="true"]').wait_for(state="attached", timeout=10000)
                    assert await page.locator("#fs-timeline [data-react-timeline-clip]").count() == 1
                else:
                    assert await page.locator("#fs-timeline [data-react-timeline-clip]").count() == 0
                await page.locator("#fs-static-toolbar").wait_for(state="attached", timeout=10000)
                has_react_toolbar = await page.evaluate(
                    "() => typeof window.filmStudioReactToolbar?.render === 'function' && typeof window.filmStudioReactToolbar?.renderScrub === 'function'"
                )
                if has_react_toolbar:
                    await page.locator('#fs-react-toolbar [data-film-action="undo"]').wait_for(state="visible", timeout=10000)
                    await page.locator('#fs-react-timeline-toolbar [data-film-action="split"]').wait_for(state="visible", timeout=10000)
                    await page.locator('#fs-react-scrub-row [data-film-action="play-toggle"]').wait_for(state="visible", timeout=10000)
                    assert not await page.locator("#fs-static-toolbar").is_visible()
                    assert not await page.locator("#fs-static-timeline-toolbar").is_visible()
                    assert await page.locator("#fs-static-scrub-row").count() == 0
                    assert await page.locator("#fs-element-inspect-toggle").count() == 1
                else:
                    assert await page.locator("#fs-static-toolbar").is_visible()
                    assert await page.locator("#fs-static-timeline-toolbar").is_visible()
                    assert await page.locator("#fs-static-scrub-row").is_visible()
                    assert not await page.locator("#fs-react-toolbar").is_visible()
                    assert not await page.locator("#fs-react-timeline-toolbar").is_visible()
                    assert not await page.locator("#fs-react-scrub-row").is_visible()
                has_react_ai = await page.evaluate(
                    "() => typeof window.filmStudioReactAi?.render === 'function'"
                )
                if has_react_ai:
                    await page.locator('#fs-react-ai-director [data-react-ai-chat-log="true"]').wait_for(
                        state="attached", timeout=10000
                    )
                    await page.locator("#fs-side-inspector").wait_for(state="visible")
                    await page.locator("#fs-side-ai").wait_for(state="visible")
                    await page.locator("#fs-chat-input").fill("检查当前影片的开场")
                    await page.route(
                        "**/api/editor/film/command",
                        lambda route: route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({
                                "ok": True,
                                "no_op": True,
                                "message": "浏览器回归模拟：未生成修改提案",
                            }),
                        ),
                    )
                    await page.locator("#fs-chat-input").press("Enter")
                    await page.locator('#fs-chat-log [class*="fs-user"]').get_by_text(
                        "检查当前影片的开场", exact=True
                    ).wait_for(state="attached", timeout=10000)
                    await page.locator("#fs-chat-log").get_by_text(
                        "浏览器回归模拟：未生成修改提案", exact=True
                    ).wait_for(state="attached", timeout=10000)
                    await page.unroute("**/api/editor/film/command")
                    assert await page.locator("#fs-side-inspector").is_visible()
                    assert await page.locator("#fs-side-ai").is_visible()
                else:
                    assert await page.locator("#fs-static-ai-director").is_visible()
                    assert not await page.locator("#fs-react-ai-director").is_visible()

                # Exercise the actual React clip inspector write path before canvas inspection.
                # This is conditional only for direct-source test runs with the placeholder bundle;
                # the pre-publish smoke requires and builds the real React bundle.
                has_react_clip_inspector = await page.evaluate(
                    "() => typeof window.filmStudioReactInspector?.renderClip === 'function'"
                )
                await page.locator("#fs-timeline .fs-clip[data-clip='scene-clip']").click(position={"x": 40, "y": 10})
                if has_react_clip_inspector:
                    await page.locator('#fs-inspector [data-react-clip-inspector="true"]').wait_for(
                        state="attached", timeout=10000
                    )
                    await page.locator("#fs-field-title").fill("React inspector persisted")
                    _prev_rev = fd.read_project_film(project_id)["rev"]
                    await page.locator("#fs-apply-clip-inspector").click()
                    await _wait_film_saved(page, project_id, _prev_rev)
                    assert _clip(project_id)["attrs"].get("title") == "React inspector persisted"
                await page.frame_locator("#fs-preview-composition").frame_locator("#scene-clip").locator("#title").wait_for(
                    state="attached", timeout=15000
                )
                await page.locator("#fs-element-inspect-toggle").click()
                await page.wait_for_function(
                    "() => document.querySelector('#fs-element-inspect-toggle')?.getAttribute('aria-pressed') === 'true'",
                    timeout=5000,
                )
                # Wait for the nested HTML scene to acknowledge Inspect mode before
                # clicking it; otherwise this click can race the two postMessage hops.
                await page.wait_for_function(
                    "() => document.querySelector('#fs-toast-stack')?.textContent.includes('预览中的 HTML 镜头已进入元素选取模式')",
                    timeout=10000,
                )
                await page.locator("#fs-preview-composition").wait_for(state="visible", timeout=10000)
                await page.wait_for_function(
                    "() => document.querySelector('#fs-toast-stack')?.textContent.includes('预览中的 HTML 镜头已进入元素选取模式')",
                    timeout=10000,
                )
                assert await page.locator("#fs-preview-composition").evaluate("(frame) => getComputedStyle(frame).display") != "none"
                pointer_mode = await page.frame_locator("#fs-preview-composition").locator("#scene-clip").evaluate(
                    "(frame) => getComputedStyle(frame).pointerEvents"
                )
                assert pointer_mode == "auto", f"Inspect mode did not enable iframe hit-testing: {pointer_mode}"
                await page.frame_locator("#fs-preview-composition").frame_locator("#scene-clip").locator("#title").click()
                try:
                    await page.wait_for_function(
                        "() => document.querySelector('#fs-toast-stack')?.textContent.includes('已选中')",
                        timeout=15000,
                    )
                except Exception as exc:
                    trace = await page.evaluate("""() => {
                      const outer=document.querySelector('#fs-preview-composition');
                      const frame=outer&&outer.contentDocument&&outer.contentDocument.querySelector('#scene-clip');
                      const element=frame&&frame.contentDocument&&frame.contentDocument.querySelector('#title');
                      const computed=element&&getComputedStyle(element);
                      return {
                        trace:window.__vdCanvasTrace||[],
                        alert:document.querySelector('#fs-toast-stack')?.textContent,
                        iframePointerEvents:frame&&getComputedStyle(frame).pointerEvents,
                        inlineStyle:element&&element.getAttribute('style'),
                        inlineLeft:element&&element.style.left,
                        computedLeft:computed&&computed.left,
                        viewport:frame&&frame.contentWindow?{width:frame.contentWindow.innerWidth,height:frame.contentWindow.innerHeight}:null
                      };
                    }""")
                    raise AssertionError("Canvas picker message chain did not reach Studio: " + json.dumps(trace, ensure_ascii=False)) from exc
                await page.locator("#fs-element-text").wait_for(state="visible")
                await page.locator("#fs-inspector [data-react-clip-inspector]").wait_for(state="attached", timeout=10000)
                assert await page.locator("#fs-inspector #fs-field-at").count() == 1
                assert await page.locator("#fs-inspector #fs-field-fade-in").count() == 1
                await page.locator("#fs-apply-clip-inspector").wait_for(state="visible", timeout=10000)

                # React controlled inputs submit a typed payload through the same edit transaction.
                original_revision = fd.read_project_film(project_id)["rev"]
                await page.locator("#fs-field-fade-in").fill("9")
                await page.locator("#fs-apply-clip-inspector").click()
                await page.locator("#fs-clip-inspector-feedback").wait_for(state="visible", timeout=5000)
                assert "不能超过片段时长" in await page.locator("#fs-clip-inspector-feedback").inner_text()
                assert fd.read_project_film(project_id)["rev"] == original_revision
                await page.locator("#fs-field-fade-in").fill("0")

                await page.locator("#fs-field-at").fill("0.25")
                await page.locator("#fs-field-title").fill("React title")
                await page.locator("#fs-apply-clip-inspector").click()
                # The commit may finish before the browser receives the click result.
                # Wait on the authoritative revision displayed by the persisted FilmDocument.
                await page.wait_for_function(
                    """(oldRevision) => {
                      const label=document.querySelector('#fs-project-label');
                      return !!label && !label.textContent.includes('rev '+oldRevision);
                    }""",
                    arg=original_revision,
                    timeout=15000,
                )
                persisted_clip = _clip(project_id)
                assert float(persisted_clip["attrs"]["at"]) == 0.25
                assert persisted_clip["attrs"]["title"] == "React title"

                # Optional CSS fields use the server's length-only grammar and should stay sparse.
                style_only_revision = fd.read_project_film(project_id)["rev"]
                await page.locator("#fs-element-line-height").fill("calc(1px + 2px)")
                await page.locator("#fs-apply-element").click()
                await page.wait_for_function(
                    "() => document.querySelector('#film-studio-alert')?.textContent.includes('行高')",
                    timeout=5000,
                )
                assert fd.read_project_film(project_id)["rev"] == style_only_revision
                assert _overrides(project_id) == []

                await page.locator("#fs-element-line-height").fill("1.25")
                await page.locator("#fs-element-letter-spacing").fill("1.5px")
                _prev_rev = fd.read_project_film(project_id)["rev"]
                await page.locator("#fs-apply-element").click()
                await _wait_film_saved(page, project_id, _prev_rev)
                style_only = next(item for item in _overrides(project_id) if item.get("selector") == "#title")
                assert style_only["style"] == {"lineHeight": "1.25", "letterSpacing": "1.5px"}, style_only
                assert "text" not in style_only, style_only

                # The previous clip Inspector edit moved clip-a to 0.25s; after the
                # canvas commit, seek inside that clip before trying to reselect its HTML element.
                await page.evaluate("window.filmStudioSeek(0.5)")
                await page.wait_for_function(
                    """() => {
                      const outer = document.querySelector('#fs-preview-composition');
                      if (!outer || getComputedStyle(outer).display === 'none') return false;
                      const scene = outer.contentDocument?.querySelector('#scene-clip');
                      if (!scene || getComputedStyle(scene).display === 'none') return false;
                      const bounds = scene.getBoundingClientRect();
                      return bounds.width > 0 && bounds.height > 0;
                    }""",
                    timeout=10000,
                )
                await page.frame_locator("#fs-preview-composition").frame_locator("#scene-clip").locator("#title").click()
                await page.wait_for_function(
                    "() => document.querySelector('#fs-toast-stack')?.textContent.includes('已选中')",
                    timeout=15000,
                )
                await page.locator("#fs-element-text").wait_for(state="visible")
                await page.locator("#fs-element-text").fill("Saved title")
                await page.locator("#fs-element-left").fill("64")
                await page.locator("#fs-element-top").fill("75")
                await page.locator("#fs-element-width").fill("280")
                await page.locator("#fs-element-height").fill("80")
                await page.locator("#fs-element-color").fill("#ff0000")
                await page.locator("#fs-element-background-enabled").check()
                await page.locator("#fs-element-background-color").fill("#112233")
                await page.locator("#fs-element-opacity").fill("0.75")
                await page.locator("#fs-element-font-weight").select_option("500")
                await page.locator("#fs-element-text-align").select_option("center")
                await page.locator("#fs-element-font-size").fill("36")
                await page.locator("#fs-element-rotate").fill("12")
                _prev_rev = fd.read_project_film(project_id)["rev"]
                await page.locator("#fs-apply-element").click()
                await _wait_film_saved(page, project_id, _prev_rev)

                changed = _overrides(project_id)
                target = next(item for item in changed if item.get("selector") == "#title")
                assert target["text"] == "Saved title"
                assert target["style"]["left"] == "64.00px"
                assert target["style"]["top"] == "75.00px"
                assert target["style"]["width"] == "280.00px"
                assert target["style"]["height"] == "80.00px"
                assert target["style"]["color"] == "#ff0000"
                assert target["style"]["backgroundColor"] == "#112233"
                assert target["style"]["opacity"] == "0.75"
                assert target["style"]["fontWeight"] == "500"
                assert target["style"]["textAlign"] == "center"
                assert target["style"]["fontSize"] == "36.00px"
                assert target["style"]["rotate"] == "12.00deg"
                saved_revision = fd.read_project_film(project_id)["rev"]

                undo_selector = '#fs-react-toolbar [data-film-action="undo"]' if has_react_toolbar else '#fs-static-toolbar [data-film-action="undo"]'
                # The success alert is emitted inside the transaction submitter,
                # just before FilmStore clears its busy flag. Wait for the transaction
                # boundary before issuing the next history command.
                await page.wait_for_function(
                    "() => window.filmStudioStore?.getSnapshot?.().busy === false",
                    timeout=10000,
                )
                await page.locator(undo_selector).click()
                await _wait_film_saved(page, project_id, saved_revision)
                remaining = next(item for item in _overrides(project_id) if item.get("selector") == "#title")
                assert remaining["style"] == {"lineHeight": "1.25", "letterSpacing": "1.5px"}, remaining
                assert "text" not in remaining, remaining
                assert fd.read_project_film(project_id)["rev"] != saved_revision

                redo_selector = '#fs-react-toolbar [data-film-action="redo"]' if has_react_toolbar else '#fs-static-toolbar [data-film-action="redo"]'
                _undo_rev = fd.read_project_film(project_id)["rev"]
                await page.locator(redo_selector).click()
                await _wait_film_saved(page, project_id, _undo_rev)
                redone = next(item for item in _overrides(project_id) if item.get("selector") == "#title")
                assert redone["text"] == "Saved title"
                assert redone["style"]["lineHeight"] == "1.25"
                assert redone["style"]["letterSpacing"] == "1.5px"
                assert redone["style"]["left"] == "64.00px"

                # A true browser reload must rebuild the Inspector from the stored
                # film.html revision, not from stale in-memory selection state.
                await page.reload(wait_until="domcontentloaded")
                await page.wait_for_function(
                    "() => window.__filmStudioEditorAuthorityWrapperInstalled === true && "
                    "typeof window.editorLoad === 'function' && "
                    "typeof window.filmStudioHasCurrentFilmAuthority === 'function'",
                    timeout=15000,
                )
                # Activating the editor tab starts editorInit() asynchronously.
                # Capture and await that initialization and every authority load it starts
                # before issuing the explicit selector change below; otherwise the late
                # initialization request can supersede the test's legitimate project load.
                await page.evaluate("""() => {
                  const originalInit=window.editorInit;
                  const originalLoad=window.editorLoad;
                  if(typeof originalInit!=='function'||typeof originalLoad!=='function'){
                    throw new Error('editor initialization or authority loader is unavailable');
                  }
                  window.__testEditorInitCalls=0;
                  window.__testEditorInitPromise=null;
                  window.__testEditorLoadPromises=[];
                  window.editorLoad=function(...args){
                    const promise=Promise.resolve(originalLoad.apply(this,args));
                    window.__testEditorLoadPromises.push(promise);
                    return promise;
                  };
                  window.editorInit=function(...args){
                    window.__testEditorInitCalls+=1;
                    window.__testEditorInitPromise=Promise.resolve(originalInit.apply(this,args));
                    return window.__testEditorInitPromise;
                  };
                }""")
                await page.locator("#tab-editor").click()
                await page.locator("#pane-editor").wait_for(state="visible")
                await page.wait_for_function(
                    "() => window.__testEditorInitCalls > 0 && window.__testEditorInitPromise !== null",
                    timeout=10000,
                )
                await page.evaluate("""async () => {
                  await window.__testEditorInitPromise;
                  await Promise.all(window.__testEditorLoadPromises);
                }""")
                await page.evaluate("""(pid) => {
                  const select=document.querySelector('#editor-project');
                  let option=[...select.options].find(item=>item.value===pid);
                  if(!option){option=new Option(pid,pid);select.add(option);}
                  select.value=pid;
                  // Invoke the real inline onchange handler once. The wrapper installed
                  // before tab activation records this exact Promise without introducing
                  // a second loader or hiding any concurrent initialization request.
                  if(typeof select.onchange!=='function') throw new Error('editor project onchange handler is missing');
                  window.__testManualLoadIndex=window.__testEditorLoadPromises.length;
                  select.onchange.call(select,new Event('change',{bubbles:true}));
                }""", project_id)
                load_result = await page.evaluate("""async () => {
                  const index=window.__testManualLoadIndex;
                  const promise=window.__testEditorLoadPromises[index];
                  if(!promise) return null;
                  return await promise;
                }""")
                assert load_result and load_result.get("ok") is True, load_result
                assert load_result.get("film_document") is True, load_result
                assert load_result.get("project_id") == project_id, load_result
                await page.wait_for_function(
                    "() => window.filmStudioHasCurrentFilmAuthority?.() === true",
                    timeout=15000,
                )
                # Loading a film.html project through editorLoad auto-opens Studio;
                # toggling here would immediately close the panel again.
                await page.locator("#film-studio-panel.fs-studio-expanded").wait_for(state="visible")
                await page.locator('#fs-timeline .fs-clip[data-clip="scene-clip"]').wait_for(state="visible")
                await page.frame_locator("#fs-preview-composition").frame_locator("#scene-clip").locator("#title").wait_for(
                    state="attached", timeout=15000
                )
                await page.locator("#fs-element-inspect-toggle").click()
                await page.wait_for_function(
                    "() => document.querySelector('#fs-element-inspect-toggle')?.getAttribute('aria-pressed') === 'true'",
                    timeout=5000,
                )
                await page.wait_for_function(
                    "() => document.querySelector('#fs-toast-stack')?.textContent.includes('预览中的 HTML 镜头已进入元素选取模式')",
                    timeout=15000,
                )
                await page.frame_locator("#fs-preview-composition").frame_locator("#scene-clip").locator("#title").evaluate(
                    "element => { const s=element.style; if(s.left!=='64px'||s.top!=='75px'||s.width!=='280px'||s.height!=='80px') throw new Error('saved overrides not applied before inspector-ready: '+JSON.stringify({left:s.left,top:s.top,width:s.width,height:s.height})); }"
                )
                pointer_mode_after_reload = await page.frame_locator("#fs-preview-composition").locator("#scene-clip").evaluate(
                    "(frame) => JSON.stringify({pointerEvents:getComputedStyle(frame).pointerEvents,display:getComputedStyle(frame).display,playhead:document.querySelector('#fs-playhead')?.value})"
                )
                assert json.loads(pointer_mode_after_reload)["pointerEvents"] == "auto", (
                    f"Reloaded preview did not enable iframe hit-testing: {pointer_mode_after_reload}"
                )
                await page.wait_for_function("""() => {
                  const outer=document.querySelector('#fs-preview-composition');
                  const scene=outer&&outer.contentDocument&&outer.contentDocument.querySelector('#scene-clip');
                  return !!outer&&getComputedStyle(outer).display!=='none'
                    &&!!scene&&getComputedStyle(scene).display!=='none';
                }""", timeout=10000)
                scene_title = page.frame_locator("#fs-preview-composition").frame_locator("#scene-clip").locator("#title")
                await scene_title.click()
                try:
                    await page.wait_for_function(
                        "() => document.querySelector('#fs-toast-stack')?.textContent.includes('已选中')",
                        timeout=15000,
                    )
                except Exception as exc:
                    trace = await page.evaluate("() => ({trace:window.__vdCanvasTrace||[], alert:document.querySelector('#fs-toast-stack')?.textContent, iframePointerEvents:getComputedStyle(document.querySelector('#fs-preview-composition')?.contentDocument?.querySelector('#scene-clip')).pointerEvents})")
                    raise AssertionError("Canvas picker after reload did not reach Studio: " + json.dumps(trace, ensure_ascii=False)) from exc
                await page.locator("#fs-element-text").wait_for(state="visible")
                assert await page.locator("#fs-element-text").input_value() == "Saved title"
                assert await page.locator("#fs-element-left").input_value() == "64.0"
                assert await page.locator("#fs-element-top").input_value() == "75.0"
                assert await page.locator("#fs-element-width").input_value() == "280.0"
                assert await page.locator("#fs-element-font-size").input_value() == "36"
                assert fd.read_project_film(project_id)["rev"] == saved_revision

                # Clearing a previously applied fill must persist explicit transparency;
                # undo restores the filled background through the same revisioned history.
                await page.locator("#fs-element-background-enabled").uncheck()
                _prev_rev = fd.read_project_film(project_id)["rev"]
                await page.locator("#fs-apply-element").click()
                await _wait_film_saved(page, project_id, _prev_rev)
                cleared = next(item for item in _overrides(project_id) if item.get("selector") == "#title")
                assert cleared["style"]["backgroundColor"] == "transparent"
                undo_selector = '#fs-react-toolbar [data-film-action="undo"]' if has_react_toolbar else '#fs-static-toolbar [data-film-action="undo"]'
                await page.locator(undo_selector).click()
                await page.wait_for_function(
                    "() => document.querySelector('#fs-toast-stack')?.textContent.includes('已撤销')",
                    timeout=15000,
                )
                restored = next(item for item in _overrides(project_id) if item.get("selector") == "#title")
                assert restored["style"]["backgroundColor"] == "#112233"
                assert not page_errors, f"browser JavaScript errors: {page_errors}"
            except Exception:
                if tracing:
                    await context.tracing.stop(path=str(trace_path))
                    tracing = False
                raise
            finally:
                if tracing:
                    await context.tracing.stop()
                await context.close()
                await browser.close()
    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_react_bezier_control_drag_persists_after_browser_reload(tmp_path, monkeypatch):
    storage_root = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage_root))
    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage_root

    project_id = "studio-bezier-control-browser"
    project_root = storage_root / project_id
    scene_root = project_root / "scenes"
    scene_root.mkdir(parents=True)
    keyframes = json.dumps([{
        "property": "opacity",
        "keyframes": [
            {"at": 0, "value": 1, "easing": {
                "type": "bezier", "x1": 0.2, "y1": 0.1, "x2": 0.8, "y2": 0.9
            }},
            {"at": 4, "value": 0.25, "easing": "linear"},
        ],
    }], separators=(",", ":"))
    film = FILM.replace(
        'at="0"\nstyle=',
        'at="0" data-film-keyframes=\'' + keyframes + '\'\nstyle=',
        1,
    )
    assert film != FILM
    (project_root / fd.FILM_NAME).write_bytes(film.encode("utf-8"))
    (scene_root / "title.html").write_bytes(SCENE.encode("utf-8"))
    assert fd.read_project_film(project_id)["exists"]

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            context = await browser.new_context(viewport={"width": 1440, "height": 1000})
            page = await context.new_page()
            page_errors: list[str] = []
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            try:
                await _open_studio(page, server.server_port, project_id)
                await page.locator("#fs-timeline .fs-clip[data-clip='scene-clip']").click(
                    position={"x": 40, "y": 10}
                )
                await page.locator('#fs-inspector [data-react-clip-inspector="true"]').wait_for(
                    state="attached", timeout=10000
                )
                graph = page.locator(".fs-keyframe-bezier-graph")
                handle = page.locator('[data-bezier-handle="p1"]')
                await graph.wait_for(state="visible", timeout=10000)
                await handle.wait_for(state="visible", timeout=10000)
                # "visible" does not imply inside the viewport. Mouse events sent
                # below the viewport cannot reach an otherwise visible Inspector node.
                await graph.scroll_into_view_if_needed()
                await handle.scroll_into_view_if_needed()
                control_x = page.locator('[aria-label="关键帧 1 x1"]')
                await control_x.wait_for(state="visible", timeout=10000)
                assert abs(float(await control_x.input_value()) - 0.2) < 0.001

                # Drag the real SVG handle (x1=.2 to x1=.42) rather than
                # setting React state or asserting that the control exists.
                graph_box = await graph.bounding_box()
                handle_box = await handle.bounding_box()
                assert graph_box and handle_box, {"graph": graph_box, "handle": handle_box}
                start_x = handle_box["x"] + handle_box["width"] / 2
                start_y = handle_box["y"] + handle_box["height"] / 2
                target_x = graph_box["x"] + graph_box["width"] * 0.436
                target_y = graph_box["y"] + graph_box["height"] * 0.82
                await page.mouse.move(start_x, start_y)
                await page.mouse.down()
                await page.mouse.move(target_x, target_y, steps=8)
                await page.mouse.up()
                try:
                    await page.wait_for_function(
                        """() => {
                          const input = document.querySelector('[aria-label="关键帧 1 x1"]');
                          return !!input && Math.abs(Number(input.value) - 0.42) < 0.025;
                        }""",
                        timeout=10000,
                    )
                except Exception as exc:
                    diagnostics = await page.evaluate("""({x, y}) => {
                      const graph = document.querySelector('.fs-keyframe-bezier-graph');
                      const handle = document.querySelector('[data-bezier-handle="p1"]');
                      const input = document.querySelector('[aria-label="关键帧 1 x1"]');
                      const hit = document.elementFromPoint(x, y);
                      const rect = node => {
                        if (!node) return null;
                        const r = node.getBoundingClientRect();
                        return {x:r.x,y:r.y,width:r.width,height:r.height};
                      };
                      return {
                        value: input && input.value,
                        disabled: input && input.disabled,
                        graph: rect(graph),
                        handle: rect(handle),
                        handleCenterHit: (() => {
                          if (!handle) return null;
                          const r=handle.getBoundingClientRect();
                          const el=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
                          return {tag:el&&el.tagName, handle:!!(el&&el.closest&&el.closest('[data-bezier-handle="p1"]'))};
                        })(),
                        targetHit: {tag:hit&&hit.tagName, className:hit&&hit.getAttribute('class')},
                        pageSize: {width:innerWidth,height:innerHeight},
                        pointerTarget: {x,y}
                      };
                    }""", {"x": target_x, "y": target_y})
                    raise AssertionError("Bezier handle drag did not update the control value: " +
                                         json.dumps(diagnostics, ensure_ascii=False)) from exc

                original_revision = fd.read_project_film(project_id)["rev"]
                await page.locator("#fs-apply-clip-inspector").click()
                await page.wait_for_function(
                    """oldRevision => {
                      const label = document.querySelector('#fs-project-label');
                      return !!label && !label.textContent.includes('rev ' + oldRevision);
                    }""",
                    arg=original_revision,
                    timeout=15000,
                )
                saved = fd.read_project_film(project_id)
                saved_clip = next(
                    item for track in saved["doc"]["tracks"]
                    for item in track["clips"] if item["id"] == "scene-clip"
                )
                saved_channels = json.loads(saved_clip["attrs"]["data-film-keyframes"])
                opacity = next(channel for channel in saved_channels if channel["property"] == "opacity")
                easing = opacity["keyframes"][0]["easing"]
                assert easing["type"] == "bezier"
                assert abs(float(easing["x1"]) - 0.42) < 0.025, easing
                assert abs(float(easing["y1"]) - 0.1) < 0.025, easing
                assert abs(float(easing["x2"]) - 0.8) < 0.025, easing
                assert abs(float(easing["y2"]) - 0.9) < 0.025, easing
                assert opacity["keyframes"][1]["value"] == 0.25
                saved_revision = saved["rev"]

                # A true browser reload must rebuild the control from the persisted film.html.
                await page.reload(wait_until="domcontentloaded")
                await page.locator("#tab-editor").click()
                await page.locator("#pane-editor").wait_for(state="visible")
                await page.wait_for_function(
                    "() => { const select = document.querySelector('#editor-project'); return !!select && select.options.length > 0; }"
                )
                await page.evaluate("""pid => {
                  const select = document.querySelector('#editor-project');
                  let option = [...select.options].find(item => item.value === pid);
                  if (!option) { option = new Option(pid, pid); select.add(option); }
                  select.value = pid;
                }""", project_id)
                await page.evaluate("window.filmStudioToggle()")
                await page.locator("#film-studio-panel.fs-studio-expanded").wait_for(state="visible")
                await page.locator('#fs-timeline .fs-clip[data-clip="scene-clip"]').wait_for(state="visible")
                await page.locator('#fs-timeline .fs-clip[data-clip="scene-clip"]').click(
                    position={"x": 40, "y": 10}
                )
                await page.locator('#fs-inspector [data-react-clip-inspector="true"]').wait_for(
                    state="attached", timeout=10000
                )
                control_x_after_reload = page.locator('[aria-label="关键帧 1 x1"]')
                await control_x_after_reload.wait_for(state="visible", timeout=10000)
                assert abs(float(await control_x_after_reload.input_value()) - 0.42) < 0.025
                assert fd.read_project_film(project_id)["rev"] == saved_revision
                assert not page_errors, f"browser JavaScript errors: {page_errors}"
            finally:
                await context.close()
                await browser.close()
    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
