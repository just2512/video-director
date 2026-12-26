"""Structured MEDIA_FRAME_TIMEOUT_TELEMETRY extraction and persistence."""
from __future__ import annotations

import copy
import json

import pytest

from video_director import film_render
from video_director.film_render import (
    _FRAME_CAPTURE_TELEMETRY_PREFIX,
    _frame_capture_error,
    _FrameCaptureTelemetryBuffer,
)


class _ConsoleMessage:
    def __init__(self, text: str):
        self.text = text


def _payload(frame: int = 7) -> dict:
    return {
        "kind": "MEDIA_FRAME_TIMEOUT_TELEMETRY",
        "clip": {
            "id": "main-S01-1",
            "tag": "video",
            "at": 0.0,
            "end": 6.094,
            "sourceFps": 30.0,
            "source": (
                "http://127.0.0.1:65535/media?project_id=web-a&"
                "src=..%2Fprivate%2Fsecret.mp4&token=TOPSECRET"
            ),
        },
        "request": {
            "frameNumber": frame,
            "timelineTime": 0.033333,
            "desiredMediaTime": 0.056667,
            "timeTolerance": 0.018667,
            "baselinePresentedFrames": 1,
            "baselineMediaTime": 0.0,
        },
        "video": {
            "currentTime": 20.0696,
            "duration": 33.0233,
            "seeking": False,
            "paused": False,
            "ended": False,
            "readyState": 4,
            "networkState": 1,
            "videoWidth": 2560,
            "videoHeight": 1440,
            "playbackRate": 1.7,
            "muted": True,
            "mediaError": {
                "code": 3,
                "message": "decoder failed at C:\\Users\\private\\secret.mp4",
            },
        },
        "ranges": {
            "buffered": [{"start": 0.0, "end": 33.02}],
            "seekable": [{"start": 0.0, "end": 33.02}],
            "played": [{"start": 0.056, "end": 20.06}],
        },
        "playbackQuality": {
            "totalVideoFrames": 611,
            "droppedVideoFrames": 0,
            "corruptedVideoFrames": 0,
        },
        "page": {
            "visibilityState": "visible",
            "userAgent": "Mozilla/5.0 https://secret.invalid/private",
        },
        "wait": {
            "elapsedMs": 12001.3,
            "callbackCount": 355,
            "callbackPending": True,
            "callbacks": [
                {
                    "atMs": 11595.4,
                    "callbackNow": 13740.0,
                    "expectedDisplayTime": 13756.6,
                    "mediaTime": 19.4,
                    "presentedFrames": 583,
                    "width": 2560,
                    "height": 1440,
                    "processingDuration": 0.1008,
                }
            ],
            "events": [
                {
                    "type": "seeking",
                    "atMs": 0.2,
                    "currentTime": 0.0,
                    "seeking": True,
                    "readyState": 4,
                    "networkState": 1,
                    "mediaErrorCode": 0,
                }
            ],
            "markers": [
                {
                    "name": "frame-wait-registered",
                    "atMs": 0.0,
                    "currentTime": 0.0,
                    "seeking": False,
                    "readyState": 4,
                    "networkState": 1,
                }
            ],
        },
        "unexpected": {
            "path": "C:\\Users\\private\\secret.mp4",
            "url": "https://example.invalid/private?token=TOPSECRET",
        },
    }


def _timeout_message(frame: int = 7, payload: dict | str | None = None) -> str:
    raw = payload if isinstance(payload, str) else json.dumps(
        payload if payload is not None else _payload(frame), separators=(",", ":"))
    return (
        f"第 1 帧失败（时间线帧 {frame}）：视频片段 main-S01-1 在源时间 "
        f"0.056667s 等待新的呈现帧超时；拒绝导出可能过期的画面；"
        f"MEDIA_FRAME_TIMEOUT_TELEMETRY={raw}"
    )


def _error_for(frame: int = 7, payload: dict | str | None = None):
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(frame)
    return _frame_capture_error(
        "FRAME_RENDER_FAILED", _timeout_message(frame, payload), 500, buffer, frame)


def test_timeout_telemetry_extracts_allowlisted_record_and_short_error():
    error = _error_for()
    assert error.code == "FRAME_RENDER_FAILED"
    assert error.status == 500
    record = error.media_frame_timeout_telemetry
    assert record["kind"] == "MEDIA_FRAME_TIMEOUT_TELEMETRY"
    assert record["clip"]["id"] == "main-S01-1"
    assert record["clip"]["sourceFps"] == 30.0
    assert record["request"]["frameNumber"] == 7
    assert record["request"]["desiredMediaTime"] == 0.056667
    assert record["video"]["currentTime"] == 20.0696
    assert record["video"]["readyState"] == 4
    assert record["video"]["mediaError"] == {"code": 3}
    assert record["ranges"]["buffered"] == [{"start": 0.0, "end": 33.02}]
    assert record["playbackQuality"]["totalVideoFrames"] == 611
    assert record["page"] == {"visibilityState": "visible"}
    assert record["wait"]["callbackCount"] == 355
    assert record["wait"]["callbacks"][0]["presentedFrames"] == 583
    assert record["wait"]["events"][0]["type"] == "seeking"
    assert record["wait"]["markers"][0]["name"] == "frame-wait-registered"
    assert not hasattr(error, "frame_capture_telemetry")

    text = str(error)
    assert "MEDIA_FRAME_TIMEOUT_TELEMETRY=" not in text
    assert len(text) < 400
    assert "视频片段 main-S01-1" in text
    assert "等待新的呈现帧超时" in text
    assert text.endswith("拒绝导出可能过期的画面")


def test_timeout_telemetry_drops_unknown_fields_and_untrusted_strings():
    error = _error_for()
    serialized = json.dumps(error.media_frame_timeout_telemetry, ensure_ascii=False)
    for forbidden in (
        "source\"", "http://", "https://", "127.0.0.1", "TOPSECRET",
        "secret", "private", "C:\\\\", "userAgent", "Mozilla",
        "message", "unexpected", "decoder failed",
    ):
        assert forbidden not in serialized, (forbidden, serialized)
    assert set(error.media_frame_timeout_telemetry) == {
        "kind", "clip", "request", "video", "ranges",
        "playbackQuality", "page", "wait",
    }


def test_timeout_telemetry_rejects_malformed_json_and_keeps_failure_semantics():
    text = _timeout_message(7, "{not valid json")
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(7)
    error = _frame_capture_error("FRAME_RENDER_FAILED", text, 500, buffer, 7)
    assert not hasattr(error, "media_frame_timeout_telemetry")
    assert error.code == "FRAME_RENDER_FAILED"
    assert "MEDIA_FRAME_TIMEOUT_TELEMETRY=" not in str(error)
    assert "等待新的呈现帧超时" in str(error)


def test_timeout_telemetry_rejects_oversized_json():
    payload = _payload()
    payload["unexpected"] = "x" * film_render._MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_JSON_CHARS
    text = _timeout_message(7, payload)
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(7)
    error = _frame_capture_error("FRAME_RENDER_FAILED", text, 500, buffer, 7)
    assert not hasattr(error, "media_frame_timeout_telemetry")
    assert error.code == "FRAME_RENDER_FAILED"
    assert "MEDIA_FRAME_TIMEOUT_TELEMETRY=" not in str(error)
    assert len(str(error)) < 400


def test_timeout_telemetry_rejects_wrong_frame_number():
    text = _timeout_message(7, _payload(frame=8))
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(7)
    error = _frame_capture_error("FRAME_RENDER_FAILED", text, 500, buffer, 7)
    assert not hasattr(error, "media_frame_timeout_telemetry")
    assert error.code == "FRAME_RENDER_FAILED"
    assert "MEDIA_FRAME_TIMEOUT_TELEMETRY=" not in str(error)
    assert "等待新的呈现帧超时" in str(error)


@pytest.mark.parametrize("mutate", [
    lambda payload: payload.update({"kind": "OTHER_TELEMETRY"}),
    lambda payload: payload["video"].update({"currentTime": "not-a-number"}),
    lambda payload: payload["video"].update({"readyState": 99}),
    lambda payload: payload["request"].update({"frameNumber": "7"}),
    lambda payload: payload["request"].update({"desiredMediaTime": -1.0}),
    lambda payload: payload["wait"].update({"callbacks": "not-a-list"}),
    lambda payload: payload["ranges"].update({"buffered": [{"start": "x", "end": 1}]}),
    lambda payload: payload["clip"].update({"sourceFps": 1e9}),
])
def test_timeout_telemetry_rejects_wrong_kind_types_and_ranges(mutate):
    payload = _payload()
    mutate(payload)
    error = _error_for(7, payload)
    assert not hasattr(error, "media_frame_timeout_telemetry")


def test_timeout_telemetry_rejects_nonstandard_json_constants():
    raw = json.dumps(_payload(), separators=(",", ":")).replace(
        "\"currentTime\":20.0696", "\"currentTime\":NaN")
    error = _error_for(7, raw)
    assert not hasattr(error, "media_frame_timeout_telemetry")


def test_timeout_telemetry_rejects_marker_with_identifier_prefix():
    text = _timeout_message(7).replace(
        "MEDIA_FRAME_TIMEOUT_TELEMETRY=", "XMEDIA_FRAME_TIMEOUT_TELEMETRY=")
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(7)
    error = _frame_capture_error("FRAME_RENDER_FAILED", text, 500, buffer, 7)
    assert not hasattr(error, "media_frame_timeout_telemetry")


def test_timeout_telemetry_caps_per_frame_arrays():
    payload = _payload()
    payload["ranges"]["buffered"] = [
        {"start": float(index), "end": float(index) + 1} for index in range(20)
    ]
    payload["wait"]["callbacks"] = [
        {"atMs": float(index), "mediaTime": float(index), "presentedFrames": index}
        for index in range(30)
    ]
    payload["wait"]["events"] = [
        {"type": "progress", "atMs": float(index)} for index in range(40)
    ]
    payload["wait"]["markers"] = [
        {"name": "frame-wait-registered", "atMs": float(index)} for index in range(20)
    ]
    error = _error_for(7, payload)
    record = error.media_frame_timeout_telemetry
    assert len(record["ranges"]["buffered"]) == film_render._MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_RANGES
    assert record["ranges"]["buffered"][0]["start"] == 0.0
    assert len(record["wait"]["callbacks"]) == film_render._MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_CALLBACKS
    assert record["wait"]["callbacks"][-1]["presentedFrames"] == 29
    assert len(record["wait"]["events"]) == film_render._MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_EVENTS
    assert record["wait"]["events"][-1]["atMs"] == 39.0
    assert len(record["wait"]["markers"]) == film_render._MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_MARKERS
    assert record["wait"]["markers"][-1]["atMs"] == 19.0
    encoded = json.dumps(record, ensure_ascii=False, allow_nan=False)
    assert len(encoded) <= film_render._MEDIA_FRAME_TIMEOUT_TELEMETRY_MAX_OUTPUT_CHARS


def test_timeout_telemetry_preserves_frame_capture_telemetry():
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(7)
    buffer.on_console(_ConsoleMessage(
        _FRAME_CAPTURE_TELEMETRY_PREFIX + json.dumps({
            "clipId": "main-S01-1", "frame": 7, "time": 0.23,
            "readyState": 4, "videoWidth": 2560, "videoHeight": 1440,
        })
    ))
    expected_capture = buffer.for_frame(7)
    error = _frame_capture_error(
        "FRAME_RENDER_FAILED", _timeout_message(7), 500, buffer, 7)
    assert error.frame_capture_telemetry == expected_capture
    assert error.media_frame_timeout_telemetry["request"]["frameNumber"] == 7
    assert "MEDIA_FRAME_TIMEOUT_TELEMETRY=" not in str(error)


def test_timeout_telemetry_no_marker_keeps_existing_contract():
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(7)
    error = _frame_capture_error(
        "FRAME_RENDER_FAILED", "第 1 帧失败：plain failure", 500, buffer, 7)
    assert error.code == "FRAME_RENDER_FAILED"
    assert error.status == 500
    assert str(error) == "第 1 帧失败：plain failure"
    assert not hasattr(error, "media_frame_timeout_telemetry")
    assert not hasattr(error, "frame_capture_telemetry")


@pytest.fixture()
def _iso_storage(tmp_path, monkeypatch):
    from video_director import config
    (tmp_path / "composer").mkdir()
    monkeypatch.setattr(config, "composer_storage_root",
                        lambda: tmp_path / "composer")
    yield


def _run_failed_render(monkeypatch, error):
    from video_director import workflow_run as wf
    def fail_render(*_args, **_kwargs):
        raise error
    monkeypatch.setattr(film_render, "render_project_film", fail_render)
    run_id = wf.start_run("film_render_final", project_id="wf-timeout", steps=["render", "verify"])
    wf._film_render_worker(run_id, "wf-timeout", "revision-1", 30)
    return wf.get_run(run_id)


def test_film_render_worker_persists_timeout_telemetry_separately(_iso_storage, monkeypatch):
    error = _error_for(7)
    expected = copy.deepcopy(error.media_frame_timeout_telemetry)
    saved = _run_failed_render(monkeypatch, error)
    assert saved["status"] == "FAILED"
    assert saved["result"] == {"media_frame_timeout_telemetry": expected}
    assert "MEDIA_FRAME_TIMEOUT_TELEMETRY=" not in saved["error"]
    assert "TOPSECRET" not in saved["error"]
    assert len(saved["error"]) < 400


def test_film_render_worker_persists_both_telemetry_fields(_iso_storage, monkeypatch):
    buffer = _FrameCaptureTelemetryBuffer()
    buffer.begin_frame(7)
    buffer.on_console(_ConsoleMessage(
        _FRAME_CAPTURE_TELEMETRY_PREFIX + json.dumps({
            "clipId": "main-S01-1", "frame": 7, "readyState": 4,
        })
    ))
    error = _frame_capture_error(
        "FRAME_RENDER_FAILED", _timeout_message(7), 500, buffer, 7)
    expected_capture = copy.deepcopy(error.frame_capture_telemetry)
    expected_timeout = copy.deepcopy(error.media_frame_timeout_telemetry)
    saved = _run_failed_render(monkeypatch, error)
    assert saved["result"] == {
        "frame_capture_telemetry": expected_capture,
        "media_frame_timeout_telemetry": expected_timeout,
    }


def test_film_render_worker_skips_unsanitized_or_invalid_timeout_attribute(_iso_storage, monkeypatch):
    error = film_render.FilmRenderError("FRAME_RENDER_FAILED", "原始渲染失败", 500)
    error.media_frame_timeout_telemetry = {
        "kind": "MEDIA_FRAME_TIMEOUT_TELEMETRY",
        "clip": {"id": "clip-1", "source": "https://example.invalid/private"},
        "request": {"frameNumber": "bad"},
    }
    saved = _run_failed_render(monkeypatch, error)
    assert saved["status"] == "FAILED"
    assert saved["error"] == "原始渲染失败"
    assert saved["result"] == {}
