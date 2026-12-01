from __future__ import annotations

from pathlib import Path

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
    function_start = source.index("  function syncRenderCaptureCanvas(entry){")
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

    assert "没有可绘制的解码图像" in error_message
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
