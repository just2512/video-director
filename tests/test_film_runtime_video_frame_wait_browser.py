"""Real Chromium checks for precise offline video frame capture across playback speeds."""
from __future__ import annotations

import asyncio
import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from video_director import film_document as fd
from video_director import renderer

SOURCE_FPS = 24
SOURCE_DURATION = 8.0
TARGET_MEDIA_TIME = 4.0


def _make_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, speed: str):
    storage = tmp_path / "composer"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "rvfc-speed-test"
    project = storage / project_id
    (project / "assets").mkdir(parents=True)
    ffmpeg = renderer._ffmpeg()
    completed = subprocess.run(
        [
            ffmpeg, "-y", "-v", "error", "-f", "lavfi",
            "-i", f"testsrc=size=160x90:rate={SOURCE_FPS}:duration={int(SOURCE_DURATION)}",
            "-an", "-c:v", "libvpx", "-deadline", "realtime", "-cpu-used", "8",
            "-b:v", "100k", "-pix_fmt", "yuv420p", "-r", str(SOURCE_FPS),
            str(project / "assets" / "video.webm"),
        ],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    film_html = f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=320,height=180">
<style>html,body{{margin:0;width:100%;height:100%;overflow:hidden;background:#000}}
#clip{{position:absolute;left:0;top:0;width:320px;height:180px}}</style></head>
<body><section id="video-track" data-label="video">
<video id="clip" src="assets/video.webm#t=0,{SOURCE_DURATION:g}" at="0" speed="{speed}"></video>
</section></body></html>"""
    (project / fd.FILM_NAME).write_text(film_html, encoding="utf-8")
    state = fd.read_project_film(project_id)
    payload = fd.film_payload(project_id, state)
    for track in payload.get("tracks", []):
        for clip in track.get("clips", []):
            if clip.get("tag") == "video":
                clip["source_fps"] = float(SOURCE_FPS)
    return storage, payload, state["rev"]


def _start_runtime_server(storage: Path):
    import importlib

    import webui.server as web_server

    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


async def _open_runtime(page, server_port: int, payload: dict, revision: str) -> None:
    await page.goto(
        f"http://127.0.0.1:{server_port}/static/film-runtime.html",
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


async def _render_frame(page, time: float, frame: int) -> dict:
    await page.evaluate(
        "(args) => window.postMessage({type:'film-runtime:render-frame',time:args.time,frame:args.frame},"
        "window.location.origin)",
        {"time": time, "frame": frame},
    )
    await page.wait_for_function(
        "(frame) => window.__filmRuntimeMessages.some(m => m.type==='film-runtime:frame-ready'"
        " && m.frame===frame)",
        arg=frame, timeout=25000,
    )
    messages = await page.evaluate(
        "(frame) => window.__filmRuntimeMessages.filter(m => m.type==='film-runtime:frame-ready'"
        " && m.frame===frame)",
        frame,
    )
    return messages[-1]


def _video_state(page):
    return page.evaluate("""() => {
      const video = document.querySelector('video[data-clip-id="clip"]');
      return video ? {
        playbackRate: video.playbackRate,
        currentTime: video.currentTime,
        paused: video.paused,
        ended: video.ended,
      } : null;
    }""")


def _run_success_case(tmp_path, monkeypatch, speed: str):
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    storage, payload, revision = _make_project(tmp_path, monkeypatch, speed)
    server, thread = _start_runtime_server(storage)
    numeric_speed = float(speed)

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 400, "height": 300})
            try:
                await _open_runtime(page, server.server_port, payload, revision)
                message = await _render_frame(page, TARGET_MEDIA_TIME / numeric_speed, 1)
                assert not message.get("error"), message
                state = await _video_state(page)
                assert state is not None
                assert state["playbackRate"] == pytest.approx(numeric_speed)
                return message
            finally:
                await browser.close()

    try:
        return asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("speed", ["1", "2.515", "4"])
def test_offline_capture_presents_exact_frame_at_playback_speeds(tmp_path, monkeypatch, speed):
    message = _run_success_case(tmp_path, monkeypatch, speed)
    assert message.get("error") is None
    assert message.get("frame") == 1


def test_playback_rate_is_restored_when_frame_playback_is_rejected(tmp_path, monkeypatch):
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    storage, payload, revision = _make_project(tmp_path, monkeypatch, "2.515")
    server, thread = _start_runtime_server(storage)

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 400, "height": 300})
            try:
                await _open_runtime(page, server.server_port, payload, revision)
                await page.evaluate("""() => {
                  window.__originalPlay = HTMLMediaElement.prototype.play;
                  HTMLMediaElement.prototype.play = function() {
                    return Promise.reject(new Error('forced playback failure'));
                  };
                }""")
                message = await _render_frame(page, TARGET_MEDIA_TIME / 2.515, 1)
                assert "无法推进视频呈现帧" in (message.get("error") or ""), message
                state = await _video_state(page)
                assert state["playbackRate"] == pytest.approx(2.515)
            finally:
                await browser.close()

    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_playback_rate_is_restored_when_offline_seek_assignment_fails(tmp_path, monkeypatch):
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    storage, payload, revision = _make_project(tmp_path, monkeypatch, "2.515")
    server, thread = _start_runtime_server(storage)

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 400, "height": 300})
            try:
                await _open_runtime(page, server.server_port, payload, revision)
                await page.evaluate("""() => {
                  const video = document.querySelector('video[data-clip-id="clip"]');
                  const descriptor = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'currentTime');
                  Object.defineProperty(video, 'currentTime', {
                    configurable: true,
                    get() { return descriptor.get.call(video); },
                    set() { throw new Error('forced seek assignment failure'); },
                  });
                }""")
                message = await _render_frame(page, TARGET_MEDIA_TIME / 2.515, 1)
                assert "无法定位素材时间" in (message.get("error") or ""), message
                state = await _video_state(page)
                assert state["playbackRate"] == pytest.approx(2.515)
            finally:
                await browser.close()

    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_playback_rate_is_restored_when_frame_wait_times_out(tmp_path, monkeypatch):
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    storage, payload, revision = _make_project(tmp_path, monkeypatch, "2.515")
    server, thread = _start_runtime_server(storage)

    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 400, "height": 300})
            try:
                await _open_runtime(page, server.server_port, payload, revision)
                await page.evaluate("""() => {
                  const original = HTMLVideoElement.prototype.requestVideoFrameCallback;
                  HTMLVideoElement.prototype.requestVideoFrameCallback = function(callback) {
                    return original.call(this, (now, metadata) => callback.call(this, now, Object.assign(
                      {}, metadata || {}, {mediaTime: 0}
                    )));
                  };
                }""")
                message = await _render_frame(page, TARGET_MEDIA_TIME / 2.515, 1)
                assert "MEDIA_FRAME_TIMEOUT_TELEMETRY=" in (message.get("error") or ""), message
                state = await _video_state(page)
                assert state["playbackRate"] == pytest.approx(2.515)
            finally:
                await browser.close()

    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
