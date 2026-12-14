from __future__ import annotations

import asyncio
import json
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[1]
WEBUI_ROOT = ROOT / "webui"


class _RuntimeHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(WEBUI_ROOT), **kwargs)

    def do_GET(self):
        if self.path.split("?", 1)[0] != "/":
            return super().do_GET()
        payload = {
            "exists": True,
            "duration": 4.0,
            "stage": {"width": 640, "height": 360},
            "tracks": [{
                "id": "video-main",
                "attrs": {},
                "clips": [{
                    "id": "unmatched-1",
                    "tag": "unmatched",
                    "at": 0.5,
                    "end": 3.0,
                    "duration": 2.5,
                    "media_url": None,
                    "attrs": {
                        "at": "0.5",
                        "data-unmatched-duration": "2.5",
                        "data-unmatched-requirement": "Close-up of the ceremonial helmet",
                        "data-unmatched-reason": "NO_CANDIDATE",
                        "style": "opacity:0;clip-path:inset(50%);z-index:-100;left:900px;top:-900px;width:0px;height:0px",
                    },
                }],
            }],
        }
        encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
        body = ("""<!doctype html><html><head><meta charset=utf-8></head><body>
<iframe id=runtime src=/static/film-runtime.html style=width:640px;height:360px;border:0></iframe>
<script>
window.__runtimeDocumentReady=false;
window.__runtimeLoadSent=false;
const runtimeFrame=document.getElementById('runtime');
window.addEventListener('message',event=>{
  if(event.source!==runtimeFrame.contentWindow||!event.data)return;
  if(event.data.type==='film-runtime:ready'){
    if(!window.__runtimeLoadSent){
      window.__runtimeLoadSent=true;
      runtimeFrame.contentWindow.postMessage({type:'film-runtime:load',data:__PAYLOAD__,rev:'rev-unmatched'},window.location.origin);
    }else if(event.data.rev==='rev-unmatched'){
      runtimeFrame.contentWindow.postMessage({type:'film-runtime:seek',time:1.0,seekId:1},window.location.origin);
      window.__runtimeDocumentReady=true;
    }
  }
});
</script></body></html>""").replace("__PAYLOAD__", encoded).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


def test_real_runtime_renders_source_less_unmatched_slate_and_respects_slot_duration():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RuntimeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 900, "height": 700})
            try:
                await page.goto(
                    f"http://127.0.0.1:{server.server_port}/", wait_until="domcontentloaded")
                await page.wait_for_function(
                    "window.__runtimeDocumentReady===true", timeout=10000)
                frame = page.frame_locator("#runtime")
                slate = frame.locator(".fs-runtime-unmatched[data-clip-id='unmatched-1']")
                await slate.wait_for(state="visible")
                assert (await slate.inner_text()).find("Close-up of the ceremonial helmet") >= 0
                assert (await slate.inner_text()).find("NO_CANDIDATE") >= 0
                assert await slate.get_attribute("src") is None
                assert await slate.get_attribute("data-asset-id") is None
                assert await slate.get_attribute("aria-label") == (
                    "\u672a\u5339\u914d\u7d20\u6750\uff1aClose-up of the ceremonial helmet"
                )
                style = await slate.evaluate("element => getComputedStyle(element)")
                assert style["display"] == "flex"
                assert "repeating-linear-gradient" in style["backgroundImage"]
                assert style["opacity"] == "1"
                assert style["clipPath"] != "inset(50%)"

                await page.locator("#runtime").evaluate(
                    "frame => frame.contentWindow.postMessage("
                    "{type:'film-runtime:seek',time:3.5,seekId:1},location.origin)")
                await page.wait_for_function(
                    "document.querySelector('#runtime').contentWindow.document"
                    ".querySelector('.fs-runtime-unmatched').style.display==='none'", timeout=5000)
            finally:
                await page.close()
                await browser.close()

    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_studio_timeline_and_inspector_expose_unmatched_requirement_without_asset_fields():
    source = (ROOT / "remotion_runtime" / "src" / "StudioCanvasInspector.tsx").read_text(encoding="utf-8")
    store = (ROOT / "remotion_runtime" / "src" / "film-store.ts").read_text(encoding="utf-8")
    assert "unmatchedRequirement:String(clipAttrs[\"data-unmatched-requirement\"] || \"\")" in source
    assert "unmatchedReason:String(clipAttrs[\"data-unmatched-reason\"] || \"UNSPECIFIED\")" in source
    assert "fs-clip-unmatched" in source
    assert "fs-unmatched-inspector" in source
    assert "unmatchedRequirement: string; unmatchedReason: string;" in store
    assert "clip.tag === \"unmatched\"" in source

def test_react_timeline_clip_body_renders_unmatched_requirement_reason_and_time():
    source = (
        ROOT / "remotion_runtime" / "src" / "StudioCanvasInspector.tsx"
    ).read_text(encoding="utf-8")
    timeline = source.split('track.clips.map((clip) => (', 1)[1]
    unmatched_branch = timeline.split('clip.tag === "unmatched" ? <>', 1)[1].split(
        '</> : clip.tag === "gap" ? <>', 1
    )[0]

    assert 'className="fs-clip-title"' in unmatched_branch
    assert 'clip.unmatchedRequirement ||' in unmatched_branch
    assert 'className="fs-clip-subtitle"' in unmatched_branch
    assert "clip.atLabel" in unmatched_branch
    assert "clip.durationLabel" in unmatched_branch
    assert "clip.unmatchedReason" in unmatched_branch
