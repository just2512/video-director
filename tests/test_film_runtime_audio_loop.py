"""Real browser coverage for legacy BGM/ambience audio looping in Film Runtime.

The migrated FilmDocument keeps a timeline-spanning ``src_out`` for loopable
audio clips (``data-role="bgm"`` / ``"ambience"`` or explicit ``loop``) while
the underlying media file is shorter.  Film Runtime must wrap the desired
source time into the real loop span; non-loopable audio must keep the requested
source time unchanged.
"""
from __future__ import annotations

import importlib.util
import io
import math
import struct
import threading
import wave
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
WEBUI_ROOT = ROOT / "webui"


def _wav_bytes(seconds: float = 2.0, rate: int = 16000) -> bytes:
    samples = bytearray()
    for index in range(int(seconds * rate)):
        value = int(12000 * math.sin(2 * math.pi * 440 * index / rate))
        samples.extend(struct.pack("<h", value))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(samples))
    return buffer.getvalue()


def _clip(
    clip_id: str,
    role: str,
    *,
    src_in: float = 0.0,
    src_out: float = 4.5,
    explicit_loop: bool = False,
) -> dict:
    attrs = {
        "id": clip_id,
        "src": f"assets/tone.wav#t={src_in},{src_out}",
        "at": "0",
        "volume": "1",
        "data-role": role,
    }
    if explicit_loop:
        attrs["loop"] = ""
    return {
        "id": clip_id,
        "tag": "audio",
        "at": 0,
        "end": src_out - src_in,
        "duration": src_out - src_in,
        "media_url": "/media/tone.wav",
        "src_in": src_in,
        "src_out": src_out,
        "attrs": attrs,
    }


def _payload() -> dict:
    return {
        "exists": True,
        "duration": 5.0,
        "stage": {"width": 64, "height": 64},
        "render_css": "",
        "tracks": [
            {"id": "track-bgm", "attrs": {}, "clips": [_clip("bgm-1", "bgm")]},
            {"id": "track-ambience", "attrs": {}, "clips": [_clip("ambience-1", "ambience", src_in=0.5)]},
            {"id": "track-loop", "attrs": {}, "clips": [_clip("loop-1", "narration", explicit_loop=True)]},
            {"id": "track-sfx", "attrs": {}, "clips": [_clip("sfx-1", "sfx")]},
        ],
    }


def _handler(wav_bytes: bytes):
    class _AudioRuntimeHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(WEBUI_ROOT), **kwargs)

        def do_GET(self):
            if self.path.split("?", 1)[0] == "/media/tone.wav":
                payload = wav_bytes
                range_header = self.headers.get("Range")
                if range_header and range_header.startswith("bytes="):
                    start_text, _, end_text = range_header[6:].partition("-")
                    start = int(start_text) if start_text else 0
                    end = int(end_text) if end_text else len(payload) - 1
                    end = min(end, len(payload) - 1)
                    chunk = payload[start:end + 1]
                    self.send_response(206)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            return super().do_GET()

        def log_message(self, *_args):
            return

    return _AudioRuntimeHandler


def test_real_runtime_wraps_loopable_audio_source_time_and_leaves_non_loopable_unchanged():
    if importlib.util.find_spec("playwright.sync_api") is None:
        pytest.skip("playwright is not installed")
    from playwright.sync_api import sync_playwright

    wav_bytes = _wav_bytes(2.0)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(wav_bytes))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = browser.new_page(viewport={"width": 900, "height": 700})
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            try:
                page.goto(
                    f"http://127.0.0.1:{server.server_port}/static/film-runtime.html",
                    wait_until="load",
                )
                page.evaluate("""() => {
                  window.__filmRuntimeMessages = [];
                  window.addEventListener('message', event => {
                    if (event.origin === window.location.origin) {
                      window.__filmRuntimeMessages.push(event.data);
                    }
                  });
                }""")
                page.evaluate(
                    "(data) => window.postMessage("
                    "{type:'film-runtime:load',data,rev:'audio-loop-rev'},"
                    "window.location.origin)",
                    _payload(),
                )
                page.wait_for_function(
                    "() => window.__filmRuntimeMessages.some("
                    "m => m.type === 'film-runtime:loaded' && m.rev === 'audio-loop-rev')",
                    timeout=10000,
                )
                page.wait_for_function(
                    """() => ['bgm-1','ambience-1','loop-1','sfx-1'].every(id => {
                      const el = document.getElementById(id);
                      return el && Number.isFinite(el.duration) && el.duration > 1.9
                        && el.duration < 2.1 && el.readyState >= 2;
                    })""",
                    timeout=15000,
                )
                # At t=2.5 with a 2.0s source (src_in 0 / 0.5, src_out 4.5):
                #   bgm      -> 0 + ((2.5 - 0) % 2.0)   = 0.5
                #   ambience -> 0.5 + ((3.0 - 0.5) % 1.5) = 1.5
                #   loop     -> 0 + ((2.5 - 0) % 2.0)   = 0.5
                #   sfx      -> non-loopable, desired 2.5 clamps at media end 2.0
                page.evaluate(
                    "() => window.postMessage("
                    "{type:'film-runtime:seek',time:2.5,seekId:1},window.location.origin)"
                )
                page.wait_for_function(
                    """() => {
                      const bgm = document.getElementById('bgm-1');
                      const ambience = document.getElementById('ambience-1');
                      const loop = document.getElementById('loop-1');
                      const sfx = document.getElementById('sfx-1');
                      return Math.abs(bgm.currentTime - 0.5) < 0.08
                        && Math.abs(ambience.currentTime - 1.5) < 0.08
                        && Math.abs(loop.currentTime - 0.5) < 0.08
                        && sfx.currentTime >= 1.9;
                    }""",
                    timeout=10000,
                )
                current_times = page.evaluate(
                    "() => Object.fromEntries(['bgm-1','ambience-1','loop-1','sfx-1']"
                    ".map(id => [id, document.getElementById(id).currentTime]))"
                )
                assert abs(current_times["bgm-1"] - 0.5) < 0.08, current_times
                assert abs(current_times["ambience-1"] - 1.5) < 0.08, current_times
                assert abs(current_times["loop-1"] - 0.5) < 0.08, current_times
                assert current_times["sfx-1"] >= 1.9, current_times
                assert errors == [], errors
            finally:
                page.close()
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
