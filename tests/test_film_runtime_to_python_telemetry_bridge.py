from __future__ import annotations

from pathlib import Path
import re
import subprocess

import playwright.sync_api as playwright_sync_api
import pytest
from playwright.sync_api import sync_playwright

from video_director.film_render import (
    _FrameCaptureTelemetryBuffer,
    _frame_capture_error,
)


def test_production_runtime_console_event_reaches_python_frame_buffer():
    """Execute the production capture guard in Chromium and feed its real console event to Python."""
    runtime_path = (
        Path(__file__).resolve().parents[1]
        / "webui"
        / "static"
        / "js"
        / "film-runtime.js"
    )
    source = runtime_path.read_text(encoding="utf-8")
    function_start = source.index("  function syncRenderCaptureCanvas(")
    function_end = source.index("\n  async function renderFrame(message){", function_start)

    # Execute the complete production function, not a hand-cut body fragment.
    # Keeping the original declaration avoids brace-boundary syntax drift.
    function_source = source[function_start:function_end]
    assert "MEDIA_FRAME_CAPTURE_TELEMETRY=" in function_source
    assert "throw new Error(" in function_source

    telemetry = _FrameCaptureTelemetryBuffer()
    telemetry.begin_frame(95)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            page = browser.new_page()
            console_messages = []

            def capture_console(message):
                try:
                    console_messages.append(message.text)
                except Exception as exc:
                    console_messages.append(f"<console-message-error:{type(exc).__name__}>")
                telemetry.on_console(message)

            page.on("console", capture_console)
            error_message = page.evaluate(
                """(functionSource) => {
                    const state = {currentRenderFrame: 95, time: 95 / 30};
                    const video = document.createElement('video');
                    Object.defineProperty(video, 'readyState', {
                        configurable: true, value: 1
                    });
                    video.style.display = 'block';
                    const entry = {
                        clip: {tag: 'video', id: 'clip-95'},
                        el: video,
                        active: true,
                        lastPresentedFrames: 94,
                        lastPresentedMediaTime: 3.1
                    };
                    let message = '';
                    try {
                        const syncRenderCaptureCanvas = new Function(
                            'state', functionSource + '; return syncRenderCaptureCanvas;'
                        )(state);
                        syncRenderCaptureCanvas(entry);
                    } catch (error) {
                        message = String(error && error.message || error);
                    }
                    return message;
                }""",
                function_source,
            )
        finally:
            browser.close()

    assert "has no drawable dimensions after frame confirmation" in error_message
    records = telemetry.for_frame(95)
    assert len(records) == 1, (
        "expected one sanitized frame-95 telemetry record; "
        f"error={error_message!r}; console_messages={console_messages!r}"
    )
    assert records[0]["frame"] == 95
    assert records[0]["clipId"] == "clip-95"
    assert records[0]["readyState"] == 1
    assert telemetry.for_frame(94) == []

    render_error = _frame_capture_error(
        "FRAME_RENDER_FAILED",
        error_message,
        500,
        telemetry,
        95,
    )
    assert render_error.code == "FRAME_RENDER_FAILED"
    assert render_error.status == 500
    assert str(render_error) == error_message
    assert render_error.frame_capture_telemetry == records


def test_full_render_captures_telemetry_from_decoded_video(tmp_path, monkeypatch):
    """Exercise the real FilmDocument renderer and Playwright console bridge with decoded media."""
    from video_director import config, film_document as fd, film_render, renderer

    try:
        ffmpeg = renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - host-dependent media binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(tmp_path / "composer"))
    project_id = "telemetry-capture-initial-frame-e2e"
    project = config.project_dir(project_id)
    assets = project / "assets"
    assets.mkdir(parents=True, exist_ok=True)

    source_video = assets / "decoded-footage.webm"
    generated = subprocess.run(
        [
            ffmpeg, "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=0x203050:s=160x90:r=25:d=4",
            "-an", "-c:v", "libvpx", "-pix_fmt", "yuv420p",
            "-deadline", "realtime", "-cpu-used", "8",
            "-lag-in-frames", "0", "-auto-alt-ref", "0",
            "-g", "1", "-keyint_min", "1", "-f", "webm",
            str(source_video),
        ],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert generated.returncode == 0, generated.stderr[-2000:]
    assert source_video.is_file() and source_video.stat().st_size > 0

    film_html = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#111}</style>
</head><body>
<section id="video-track" data-label="主画面"></section>
<section id="still-track" data-label="贴图"></section>
<section id="title-track" data-label="标题"></section>
<section id="subtitle-track" data-label="字幕"></section>
<section id="narration-track" data-label="旁白"></section>
<section id="music-track" data-label="背景音乐"></section>
<section id="sfx-track" data-label="音效"></section>
</body></html>"""
    (project / fd.FILM_NAME).write_text(film_html, encoding="utf-8")
    initial = fd.read_project_film(project_id)
    assert initial["exists"] is True

    inserted = fd.edit_project_film(
        project_id,
        initial["rev"],
        [{
            "op": "insert",
            "track_id": "video-track",
            "clip": {
                "id": "telemetry-clip-initial",
                "tag": "video",
                "source_fps": 25,
                "attrs": {
                    "src": "assets/decoded-footage.webm#t=0,4",
                    "at": "0",
                    "style": "left:0px;top:0px;width:160px;height:90px",
                },
            },
        }],
    )
    assert inserted.get("ok") is True, inserted

    # Let Chromium genuinely decode and present its initial video frame. Only
    # after requestVideoFrameCallback returns metadata for a decoded frame do
    # we inject a canvas-capture width failure. Keeping this bridge test at the
    # initial frame avoids coupling telemetry plumbing to cross-platform seek
    # and continuous-playback timing. Frame-95 guard metadata remains covered
    # by the direct production-function test above.
    fault_script = r"""
(() => {
  const prototype = HTMLVideoElement.prototype;
  const original = prototype.requestVideoFrameCallback;
  if (typeof original !== "function") {
    throw new Error("requestVideoFrameCallback is unavailable");
  }
  prototype.requestVideoFrameCallback = function(callback) {
    const video = this;
    return original.call(video, (now, metadata) => {
      const mediaTime = Number(metadata && metadata.mediaTime);
      if (
        !video.__telemetryCaptureFaultInjected &&
        Number.isFinite(mediaTime) &&
        video.readyState >= 2
      ) {
        // The frame callback is real and decoded, but simulate Chromium losing
        // drawable dimensions at the capture boundary. Both the element and
        // RVFC metadata report the invalid width so the current fallback path
        // must reject rather than silently accept a stale/black frame.
        Object.defineProperty(video, "videoWidth", {
          configurable: true,
          get() { return 0; }
        });
        Object.defineProperty(video, "__telemetryCaptureFaultInjected", {
          configurable: true,
          value: true
        });
        callback.call(video, now, { ...metadata, width: 0 });
        return;
      }
      callback.call(video, now, metadata);
    });
  };

})();
"""

    real_sync_playwright = sync_playwright

    class _BrowserProxy:
        def __init__(self, browser):
            self._browser = browser

        def new_page(self, *args, **kwargs):
            page = self._browser.new_page(*args, **kwargs)
            page.add_init_script(fault_script)
            return page

        def __getattr__(self, name):
            return getattr(self._browser, name)

    class _ChromiumProxy:
        def __init__(self, chromium):
            self._chromium = chromium

        def launch(self, *args, **kwargs):
            return _BrowserProxy(self._chromium.launch(*args, **kwargs))

    class _PlaywrightContextProxy:
        def __init__(self):
            self._context = real_sync_playwright()

        def __enter__(self):
            self._playwright = self._context.__enter__()
            self.chromium = _ChromiumProxy(self._playwright.chromium)
            return self

        def __exit__(self, *exc_info):
            return self._context.__exit__(*exc_info)

    monkeypatch.setattr(
        playwright_sync_api,
        "sync_playwright",
        _PlaywrightContextProxy,
    )

    with pytest.raises(film_render.FilmRenderError) as raised:
        film_render.render_project_film(
            project_id,
            expected_revision=inserted["rev"],
            fps=25,
        )

    error = raised.value
    assert error.code == "FRAME_RENDER_FAILED"
    assert re.search(r"第 [0-2] 帧失败", str(error)), str(error)
    assert "telemetry-clip-initial" in str(error)

    records = getattr(error, "frame_capture_telemetry", None)
    assert isinstance(records, list) and len(records) == 1, records
    record = records[0]
    assert record["clipId"] == "telemetry-clip-initial"
    # Chromium may deliver the first decoded frame callback at frame 0 or
    # shortly after startup. Verify the captured frame is still in the initial
    # 120 ms window instead of assuming a scheduler-specific exact frame.
    assert 0 <= record["frame"] <= 2
    expected_media_time = record["frame"] / 25
    assert record["time"] == pytest.approx(expected_media_time, abs=0.002)
    assert record["currentTime"] == pytest.approx(expected_media_time, abs=0.04)
    assert record["readyState"] >= 2
    assert record["videoWidth"] == 0
    assert record["videoHeight"] == 90
