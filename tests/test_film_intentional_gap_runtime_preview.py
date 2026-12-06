from __future__ import annotations

import json
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]
WEBUI_ROOT = ROOT / "webui"


class _GapRuntimeHandler(SimpleHTTPRequestHandler):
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
                    "id": "gap-preview-1",
                    "tag": "gap",
                    "at": 0.5,
                    "end": 3.0,
                    "duration": 2.5,
                    "media_url": None,
                    "src_in": None,
                    "src_out": None,
                    "attrs": {
                        "at": "0.5",
                        "data-gap-duration": "2.5",
                        "data-source-id": "composition-gap-1",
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
      runtimeFrame.contentWindow.postMessage({type:'film-runtime:load',data:__PAYLOAD__,rev:'rev-gap'},window.location.origin);
    }else if(event.data.rev==='rev-gap'){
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


def test_real_runtime_renders_opaque_black_gap_without_loading_media_and_hides_at_end():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GapRuntimeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = browser.new_page(viewport={"width": 900, "height": 700})
            requests = []
            page.on("request", lambda request: requests.append(request.url))
            try:
                page.goto(f"http://127.0.0.1:{server.server_port}/", wait_until="domcontentloaded")
                page.wait_for_function("window.__runtimeDocumentReady===true", timeout=10000)
                frame = page.frame_locator("#runtime")
                gap = frame.locator(".fs-runtime-gap[data-clip-id='gap-preview-1']")
                gap.wait_for(state="visible")
                assert gap.get_attribute("src") is None
                assert gap.get_attribute("data-asset-id") is None
                assert gap.get_attribute("aria-label") == "有意留白（黑场）"
                style = gap.evaluate("element => getComputedStyle(element)")
                assert style["display"] == "block"
                assert style["backgroundColor"] == "rgb(0, 0, 0)"
                rect = gap.evaluate("element => element.getBoundingClientRect().toJSON()")
                assert rect["width"] == 640
                assert rect["height"] == 360
                assert not any("/api/editor/film/media" in url for url in requests)

                page.locator("#runtime").evaluate(
                    "frame => frame.contentWindow.postMessage({type:'film-runtime:seek',time:3.0,seekId:2},location.origin)"
                )
                gap.wait_for(state="hidden", timeout=5000)
            finally:
                page.close()
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
