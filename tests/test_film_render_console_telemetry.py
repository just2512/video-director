from __future__ import annotations

import json

from video_director.film_render import (
    _FRAME_CAPTURE_TELEMETRY_PREFIX,
    _FRAME_CAPTURE_TELEMETRY_MAX_CHARS,
    _FrameCaptureTelemetryBuffer,
    _frame_capture_error,
    _wait_for_render_frame,
)


class _ConsoleMessage:
    def __init__(self, text: str):
        self.text = text


def _emit(buffer: _FrameCaptureTelemetryBuffer, payload: dict) -> None:
    buffer.on_console(_ConsoleMessage(
        _FRAME_CAPTURE_TELEMETRY_PREFIX + json.dumps(payload, separators=(",", ":"))
    ))


def _payload(frame: int = 7, **overrides) -> dict:
    result = {
        "clipId": "clip-7",
        "readyState": 1,
        "videoWidth": 0,
        "videoHeight": 0,
        "currentTime": 9.5,
        "duration": 20.0,
        "ended": False,
        "paused": False,
        "seeking": True,
        "networkState": 2,
        "mediaError": {"code": 3, "message": "decoder failed"},
        "lastPresentedFrames": 4,
        "lastPresentedMediaTime": 9.4,
        "frame": frame,
        "time": 9.5,
        "performanceNowMs": 1234.5,
    }
    result.update(overrides)
    return result


def test_console_buffer_accepts_only_exact_telemetry_prefix():
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(7)
    buffer.on_console(_ConsoleMessage("ordinary console output"))
    buffer.on_console(_ConsoleMessage("prefix " + _FRAME_CAPTURE_TELEMETRY_PREFIX + "{}"))
    assert buffer.for_frame(7) == []


def test_console_buffer_rejects_malformed_and_oversized_payloads():
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(7)
    buffer.on_console(_ConsoleMessage(_FRAME_CAPTURE_TELEMETRY_PREFIX + "{bad json"))
    buffer.on_console(_ConsoleMessage(
        _FRAME_CAPTURE_TELEMETRY_PREFIX + " " * (_FRAME_CAPTURE_TELEMETRY_MAX_CHARS + 1)
    ))
    assert buffer.for_frame(7) == []


def test_console_buffer_collects_multiple_records_for_the_active_frame():
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(7)
    _emit(buffer, _payload())
    _emit(buffer, _payload(currentTime=9.6))
    records = buffer.for_frame(7)
    assert len(records) == 2
    assert [record["currentTime"] for record in records] == [9.5, 9.6]


def test_console_buffer_rejects_stale_or_wrong_frame_records():
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(8)
    _emit(buffer, _payload(frame=7))
    assert buffer.for_frame(8) == []
    assert buffer.for_frame(7) == []


def test_console_buffer_drops_untrusted_strings_and_unknown_fields():
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(7)
    _emit(buffer, _payload(
        clipId="C:\\Users\\private\\video.mp4",
        sourceUrl="https://example.invalid/private.mp4",
        localPath="/home/user/private/video.mp4",
    ))
    record = buffer.for_frame(7)[0]
    serialized = json.dumps(record)
    assert "sourceUrl" not in serialized
    assert "localPath" not in serialized
    assert "example.invalid" not in serialized
    assert "private" not in serialized
    assert "message" not in record.get("mediaError", {})
    assert "clipId" not in record


def test_console_buffer_caps_records_per_frame():
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(7)
    for index in range(20):
        _emit(buffer, _payload(currentTime=float(index)))
    assert len(buffer.for_frame(7)) == 8


def test_no_telemetry_preserves_existing_film_render_error_contract():
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(7)
    error = _frame_capture_error("FRAME_RENDER_FAILED", "original frame failure", 500, buffer, 7)
    assert error.code == "FRAME_RENDER_FAILED"
    assert error.status == 500
    assert str(error) == "original frame failure"
    assert not hasattr(error, "frame_capture_telemetry")


def test_failure_attaches_sanitized_telemetry_without_changing_error_semantics():
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(7)
    _emit(buffer, _payload())
    error = _frame_capture_error("FRAME_RENDER_FAILED", "original frame failure", 422, buffer, 7)
    assert error.code == "FRAME_RENDER_FAILED"
    assert error.status == 422
    assert str(error) == "original frame failure"
    assert error.frame_capture_telemetry == buffer.for_frame(7)
    assert "decoder failed" not in json.dumps(error.frame_capture_telemetry)


class _TimeoutPage:
    def __init__(self, error):
        self.error = error

    def wait_for_function(self, *_args, **_kwargs):
        raise self.error


def test_render_ack_timeout_retains_matching_frame_telemetry():
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(95)
    _emit(buffer, _payload(frame=95, clipId="big-buck-bunny"))
    page_error = RuntimeError("frame acknowledgement timed out")

    try:
        _wait_for_render_frame(_TimeoutPage(page_error), 95, buffer)
    except Exception as error:
        assert error.code == "FILM_RENDER_FAILED"
        assert error.status == 500
        assert str(error) == "影片渲染失败：frame acknowledgement timed out"
        assert error.frame_capture_telemetry == buffer.for_frame(95)
        assert error.__cause__ is page_error
    else:
        raise AssertionError("expected render failure when frame acknowledgement times out")


def test_render_ack_timeout_without_telemetry_preserves_original_exception():
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(95)
    page_error = RuntimeError("frame acknowledgement timed out")

    try:
        _wait_for_render_frame(_TimeoutPage(page_error), 95, buffer)
    except RuntimeError as error:
        assert error is page_error
    else:
        raise AssertionError("expected original Playwright failure")
