"""HTTP API contract tests for revision-bound review evidence in Film AI commands."""
from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import struct
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image

from video_director import film_document as fd
from video_director import project_review_state as review_state

PROJECT_ID = "ai-evidence-p1"
OTHER_PROJECT_ID = "ai-evidence-p2"

FILM_HTML = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style></head>
<body>
<section id="video-main" data-label="主画面">
<video id="clip-a" src="media/a.webm#t=0,2" at="0"
 style="left:0px;top:0px;width:160px;height:90px"></video>
<video id="clip-b" src="media/a.webm#t=0,2" at="2"
 style="left:0px;top:0px;width:160px;height:90px"></video>
</section>
</body></html>'''

VALID_PNG = (lambda: (lambda b: (Image.new("RGB", (24, 16), (30, 120, 200)).save(b, format="PNG"), b.getvalue())[1])(io.BytesIO()))()
VALID_SHA = hashlib.sha256(VALID_PNG).hexdigest()

MODEL_OUTPUT = json.dumps({
    "summary": "把 clip-a 标题改为已复核",
    "operations": [{"op": "set", "clip": "clip-a", "field": "title", "value": "已复核"}],
}, ensure_ascii=False)


def _request(base_url: str, path: str, *, method: str = "GET", payload: dict | None = None):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        base_url + path,
        data=body,
        headers={"Content-Type": "application/json"} if body is not None else {},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read()
            return response.status, json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as response:
        raw = response.read()
        return response.code, json.loads(raw.decode("utf-8")) if raw else {}


@contextmanager
def _running_server(tmp_path, monkeypatch):
    storage = tmp_path / "composer"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    import webui.server as web_server
    web_server = web_server
    monkeypatch.setattr(web_server, "STORAGE", storage.parent)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield storage, f"http://127.0.0.1:{httpd.server_port}", web_server
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _make_project(storage: Path, pid: str = PROJECT_ID) -> Path:
    project = storage / pid
    media = project / "media"
    media.mkdir(parents=True, exist_ok=True)
    (media / "a.webm").write_bytes(b"")
    (project / "film.html").write_text(FILM_HTML, encoding="utf-8")
    return project


def _capture_factory(clip_id: str = "clip-a", png_bytes: bytes = VALID_PNG):
    digest = hashlib.sha256(png_bytes).hexdigest()

    def capture(project_id, expected_revision, time, *, clip_id=None):
        return {
            "ok": True,
            "project_id": project_id,
            "revision": expected_revision,
            "time": time,
            "duration": 4.0,
            "png_bytes": png_bytes,
            "sha256": digest,
            "resource_snapshot": {
                "resource_count": 1,
                "resources": [{"ref": "media/a.webm", "sha256": digest}],
            },
            "active_clip_id": clip_id or "clip-a",
            "active_clip_kind": "video",
            "active_clip_title": None,
            "active_clips": [],
            "sample_times": [time],
            "determinism_status": "PASS",
        }

    return capture


def _add_annotation(
    project: Path,
    pid: str,
    revision: str,
    item_id: str,
    *,
    clip_id: str = "clip-a",
    frame_time: float = 0.5,
    geometry: dict | None = None,
    png_bytes: bytes = VALID_PNG,
) -> dict:
    geometry = geometry or {"kind": "point", "x": 0.5, "y": 0.5}
    outcome = review_state.create_review_item_for_revision(
        pid,
        revision,
        {
            "id": item_id,
            "type": "annotation",
            "film_revision": revision,
            "clip_id": clip_id,
            "time": frame_time,
            "geometry": geometry,
        },
        capture_frame=_capture_factory(clip_id=clip_id, png_bytes=png_bytes),
    )
    return outcome["item"]


def _add_text_item(project: Path, pid: str, revision: str, item_id: str, item_type: str) -> dict:
    outcome = review_state.create_review_item_for_revision(
        pid,
        revision,
        {
            "id": item_id,
            "type": item_type,
            "film_revision": revision,
            "clip_id": "clip-a",
            "time": 0.5,
            "text": "审看评论",
        },
    )
    return outcome["item"]


def _read_review_state_file(project: Path) -> dict:
    path = project / review_state.REVIEW_STATE_REF
    return json.loads(path.read_text(encoding="utf-8"))


def _write_review_state_file(project: Path, payload: dict) -> None:
    path = project / review_state.REVIEW_STATE_REF
    path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf-8")


class _TextOnlyLLM:
    def __init__(self, output: str = MODEL_OUTPUT):
        self.output = output
        self.prompts: list[str] = []
        self.stream_calls = 0

    def generate(self, prompt: str):
        self.prompts.append(prompt)
        return self.output

    def generate_stream(self, prompt: str, **kwargs):
        self.stream_calls += 1
        self.prompts.append(prompt)
        raise AssertionError("text-only fake must not stream")


class _VisionLLM:
    def __init__(self, output: str = MODEL_OUTPUT):
        self.output = output
        self.calls: list[dict] = []
        self.generate_calls = 0
        self.generate_stream_calls = 0

    def generate(self, prompt: str):
        self.generate_calls += 1
        raise AssertionError("vision path must not call generate()")

    def generate_stream(self, prompt: str, **kwargs):
        self.generate_stream_calls += 1
        raise AssertionError("vision path must not call generate_stream()")

    def generate_with_images(self, prompt, images, **kwargs):
        self.calls.append({"prompt": prompt, "images": list(images), "kwargs": dict(kwargs)})
        return self.output


class _VisionRejectLLM:
    def __init__(self):
        self.generate_calls = 0
        self.generate_stream_calls = 0
        self.vision_calls = 0

    def generate(self, prompt: str):
        self.generate_calls += 1
        return MODEL_OUTPUT

    def generate_stream(self, prompt: str, **kwargs):
        self.generate_stream_calls += 1
        return MODEL_OUTPUT

    def generate_with_images(self, prompt, images, **kwargs):
        self.vision_calls += 1
        error = RuntimeError("model does not support image input")
        error.code = "VISION_INPUT_UNSUPPORTED"
        raise error


def _read_sse_events(response, stop_on: set[str] | None = None):
    events: list[dict] = []
    current_event = None
    data_lines: list[str] = []
    while True:
        line = response.readline()
        if not line:
            break
        if line in (b"\n", b"\r\n"):
            if current_event:
                events.append({
                    "event": current_event,
                    "data": json.loads("\n".join(data_lines)) if data_lines else {},
                })
                if stop_on and current_event in stop_on:
                    break
            current_event, data_lines = None, []
        elif line.startswith(b"event:"):
            current_event = line[len(b"event:"):].decode("utf-8").strip()
        elif line.startswith(b"data:"):
            data_lines.append(line[len(b"data:"):].decode("utf-8").strip())
    return events


def _proposal_ids_for(web_server, pid: str) -> set[str]:
    with web_server._FILM_PROPOSALS._lock:
        return {
            proposal_id
            for proposal_id, item in web_server._FILM_PROPOSALS._items.items()
            if item["project_id"] == pid
        }


def _read_one_sse_event(response):
    event_name = None
    data_lines: list[str] = []
    while True:
        line = response.readline()
        if not line:
            if event_name:
                return event_name, json.loads("\n".join(data_lines)) if data_lines else {}
            return None
        if line in (b"\n", b"\r\n"):
            if event_name:
                return event_name, json.loads("\n".join(data_lines)) if data_lines else {}
            event_name, data_lines = None, []
        elif line.startswith(b"event:"):
            event_name = line[len(b"event:"):].decode("utf-8").strip()
        elif line.startswith(b"data:"):
            data_lines.append(line[len(b"data:"):].decode("utf-8").strip())


def _post_command(base: str, pid: str, revision: str, **extra) -> tuple[int, dict]:
    payload = {
        "project_id": pid,
        "base": revision,
        "message": "请根据当前审看标注提出一个安全修改。",
    }
    payload.update(extra)
    return _request(base, "/api/editor/film/command", method="POST", payload=payload)


def test_command_without_review_item_keeps_legacy_text_generation(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch) as (storage, base, web_server):
        project = _make_project(storage)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        film_before = (project / "film.html").read_bytes()
        llm = _TextOnlyLLM()
        monkeypatch.setattr(web_server.vd_llm, "get_llm", lambda: llm)

        status, body = _post_command(base, PROJECT_ID, revision)
        assert status == 200, body
        assert body["ok"] is True
        assert body["proposal"]["base_revision"] == revision
        assert body["proposal"]["operations"][0]["field"] == "title"
        assert len(llm.prompts) == 1
        assert "审看证据" not in llm.prompts[0]
        assert (project / "film.html").read_bytes() == film_before
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision


def test_command_with_valid_annotation_passes_real_png_and_metadata_to_vision_provider(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch) as (storage, base, web_server):
        project = _make_project(storage)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        item = _add_annotation(project, PROJECT_ID, revision, "rv-valid")
        film_before = (project / "film.html").read_bytes()
        llm = _VisionLLM()
        monkeypatch.setattr(web_server.vd_llm, "get_llm", lambda: llm)

        status, body = _post_command(
            base, PROJECT_ID, revision, review_item_id="rv-valid", selected_clip_id="clip-a")
        assert status == 200, body
        assert body["ok"] is True and "proposal" in body
        proposal = body["proposal"]
        assert proposal["base_revision"] == revision
        assert proposal["operations"] == [{"op": "set", "clip": "clip-a", "field": "title", "value": "已复核"}]
        assert len(llm.calls) == 1
        call = llm.calls[0]
        assert call["images"] == [VALID_PNG]
        assert "rv-valid" in call["prompt"]
        assert "clip-a" in call["prompt"]
        assert revision in call["prompt"]
        assert '"kind":"point"' in call["prompt"].replace(" ", "")
        assert item["screenshot"]["sha256"] in call["prompt"]
        assert str(project) not in call["prompt"]
        assert llm.generate_calls == 0 and llm.generate_stream_calls == 0
        # Proposal remains unapplied until explicit approval.
        assert (project / "film.html").read_bytes() == film_before
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision

        apply_status, applied = _request(
            base, "/api/editor/film/apply-proposal", method="POST", payload={
                "project_id": PROJECT_ID,
                "base_revision": revision,
                "proposal_id": proposal["id"],
            })
        assert apply_status == 200, applied
        assert fd.read_project_film(PROJECT_ID)["rev"] != revision


def test_comment_and_question_review_items_cannot_be_ai_evidence(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch) as (storage, base, web_server):
        project = _make_project(storage)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        _add_text_item(project, PROJECT_ID, revision, "rv-comment", "comment")
        _add_text_item(project, PROJECT_ID, revision, "rv-question", "question")
        llm = _VisionLLM()
        monkeypatch.setattr(web_server.vd_llm, "get_llm", lambda: llm)

        for item_id in ("rv-comment", "rv-question"):
            status, body = _post_command(
                base, PROJECT_ID, revision, review_item_id=item_id, selected_clip_id="clip-a")
            assert status == 422, body
            assert body["ok"] is False
            assert body["code"] == "REVIEW_EVIDENCE_NOT_ANNOTATION"
        assert llm.calls == []


def test_stale_revision_and_cross_project_review_items_are_rejected(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch) as (storage, base, web_server):
        project = _make_project(storage)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        _add_annotation(project, PROJECT_ID, revision, "rv-old-rev")
        new_revision = fd.edit_project_film(
            PROJECT_ID, revision,
            [{"op": "set", "clip": "clip-a", "field": "title", "value": "changed"}],
            require_base=True, source="test_revision",
        )["rev"]
        assert new_revision != revision

        other = _make_project(storage, OTHER_PROJECT_ID)
        other_revision = fd.read_project_film(OTHER_PROJECT_ID)["rev"]
        _add_annotation(other, OTHER_PROJECT_ID, other_revision, "rv-other-project")

        llm = _VisionLLM()
        monkeypatch.setattr(web_server.vd_llm, "get_llm", lambda: llm)

        status, body = _post_command(
            base, PROJECT_ID, new_revision, review_item_id="rv-old-rev", selected_clip_id="clip-a")
        assert status == 409, body
        assert body["code"] == "REVISION_CONFLICT"

        status, body = _post_command(
            base, PROJECT_ID, new_revision, review_item_id="rv-other-project", selected_clip_id="clip-a")
        assert status == 422, body
        assert body["code"] == "REVIEW_EVIDENCE_NOT_FOUND"
        assert llm.calls == []


def test_clip_mismatch_time_out_of_clip_and_request_time_mismatch_are_rejected(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch) as (storage, base, web_server):
        project = _make_project(storage)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        _add_annotation(project, PROJECT_ID, revision, "rv-ok", clip_id="clip-a", frame_time=0.5)
        _add_annotation(project, PROJECT_ID, revision, "rv-out-of-clip", clip_id="clip-a", frame_time=2.5)
        llm = _VisionLLM()
        monkeypatch.setattr(web_server.vd_llm, "get_llm", lambda: llm)

        status, body = _post_command(
            base, PROJECT_ID, revision, review_item_id="rv-ok", selected_clip_id="clip-b")
        assert status == 422, body
        assert body["code"] == "REVIEW_EVIDENCE_CLIP_MISMATCH"

        status, body = _post_command(
            base, PROJECT_ID, revision, review_item_id="rv-out-of-clip", selected_clip_id="clip-a")
        assert status == 422, body
        assert body["code"] == "REVIEW_EVIDENCE_TIME_OUT_OF_RANGE"

        status, body = _post_command(
            base, PROJECT_ID, revision, review_item_id="rv-ok", selected_clip_id="clip-a",
            frame_time=0.75)
        assert status == 422, body
        assert body["code"] == "REVIEW_EVIDENCE_TIME_MISMATCH"
        assert llm.calls == []


def test_tampered_screenshot_sha_corrupt_png_and_path_traversal_are_rejected(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch) as (storage, base, web_server):
        llm = _VisionLLM()
        monkeypatch.setattr(web_server.vd_llm, "get_llm", lambda: llm)

        # 1. SHA no longer matches file bytes.
        project = _make_project(storage)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        _add_annotation(project, PROJECT_ID, revision, "rv-sha")
        payload = _read_review_state_file(project)
        payload["items"][0]["screenshot"]["sha256"] = "0" * 64
        _write_review_state_file(project, payload)
        status, body = _post_command(
            base, PROJECT_ID, revision, review_item_id="rv-sha", selected_clip_id="clip-a")
        assert status == 422, body
        assert body["ok"] is False
        assert body["code"] in {"REVIEW_EVIDENCE_SCREENSHOT_INVALID", "INVALID_REVIEW_STATE"}

        # 2. Corrupt PNG with a recomputed matching SHA and filename.
        project2 = storage / "ai-evidence-p3"
        project2.mkdir(parents=True)
        (project2 / "media").mkdir(parents=True, exist_ok=True)
        (project2 / "media" / "a.webm").write_bytes(b"")
        (project2 / "film.html").write_text(FILM_HTML, encoding="utf-8")
        revision2 = fd.read_project_film("ai-evidence-p3")["rev"]
        _add_annotation(project2, "ai-evidence-p3", revision2, "rv-corrupt")
        corrupt = b"not-a-valid-png-payload"
        corrupt_sha = hashlib.sha256(corrupt).hexdigest()
        screenshots = project2 / review_state.REVIEWS_REL / "screenshots"
        old_shot = next(screenshots.glob("*.png"))
        old_shot.unlink()
        (screenshots / f"{corrupt_sha}.png").write_bytes(corrupt)
        payload2 = _read_review_state_file(project2)
        payload2["items"][0]["screenshot"] = {
            "path": f"screenshots/{corrupt_sha}.png", "sha256": corrupt_sha,
        }
        _write_review_state_file(project2, payload2)
        status, body = _post_command(
            base, "ai-evidence-p3", revision2, review_item_id="rv-corrupt", selected_clip_id="clip-a")
        assert status == 422, body
        assert body["ok"] is False
        assert body["code"] in {"REVIEW_EVIDENCE_SCREENSHOT_INVALID", "INVALID_REVIEW_STATE"}

        # 3. Path traversal in persisted screenshot metadata.
        project4 = storage / "ai-evidence-p4"
        project4.mkdir(parents=True)
        (project4 / "media").mkdir(parents=True, exist_ok=True)
        (project4 / "media" / "a.webm").write_bytes(b"")
        (project4 / "film.html").write_text(FILM_HTML, encoding="utf-8")
        revision4 = fd.read_project_film("ai-evidence-p4")["rev"]
        _add_annotation(project4, "ai-evidence-p4", revision4, "rv-traversal")
        payload4 = _read_review_state_file(project4)
        payload4["items"][0]["screenshot"]["path"] = "../outside.png"
        _write_review_state_file(project4, payload4)
        status, body = _post_command(
            base, "ai-evidence-p4", revision4, review_item_id="rv-traversal", selected_clip_id="clip-a")
        assert status == 422, body
        assert body["ok"] is False
        assert body["code"] in {
            "REVIEW_EVIDENCE_SCREENSHOT_INVALID", "REVIEW_EVIDENCE_UNSAFE", "INVALID_REVIEW_STATE",
        }
        assert llm.calls == []


def test_vision_unsupported_provider_fails_explicitly_without_text_fallback(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch) as (storage, base, web_server):
        project = _make_project(storage)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        _add_annotation(project, PROJECT_ID, revision, "rv-unsupported")
        film_before = (project / "film.html").read_bytes()

        # Provider without generate_with_images: never called for text.
        text_only = _TextOnlyLLM()
        monkeypatch.setattr(web_server.vd_llm, "get_llm", lambda: text_only)
        status, body = _post_command(
            base, PROJECT_ID, revision, review_item_id="rv-unsupported", selected_clip_id="clip-a")
        assert status == 422, body
        assert body["ok"] is False and body["code"] == "VISION_INPUT_UNSUPPORTED"
        assert text_only.prompts == []

        # Provider that explicitly rejects images: never retried as text.
        reject = _VisionRejectLLM()
        monkeypatch.setattr(web_server.vd_llm, "get_llm", lambda: reject)
        status, body = _post_command(
            base, PROJECT_ID, revision, review_item_id="rv-unsupported", selected_clip_id="clip-a")
        assert status == 422, body
        assert body["ok"] is False and body["code"] == "VISION_INPUT_UNSUPPORTED"
        assert reject.vision_calls == 1
        assert reject.generate_calls == 0 and reject.generate_stream_calls == 0
        assert (project / "film.html").read_bytes() == film_before
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision


def test_streaming_command_with_evidence_forwards_tokens_and_keeps_proposal_unapplied(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch) as (storage, base, web_server):
        project = _make_project(storage)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        _add_annotation(project, PROJECT_ID, revision, "rv-stream")
        fragments = [MODEL_OUTPUT[:30], MODEL_OUTPUT[30:]]
        seen = {"opens": 0, "deltas": []}

        class StreamingVisionLLM:
            def generate(self, prompt: str):
                raise AssertionError("streaming vision path must not call generate()")

            def generate_stream(self, prompt: str, **kwargs):
                raise AssertionError("streaming vision path must not call generate_stream()")

            def generate_with_images(self, prompt, images, *, system=None, on_delta=None,
                                     on_stream_open=None, cancel_event=None):
                assert images == [VALID_PNG]
                assert "rv-stream" in prompt
                if callable(on_stream_open):
                    seen["opens"] += 1
                    on_stream_open(object())
                for fragment in fragments:
                    if callable(on_delta):
                        seen["deltas"].append(fragment)
                        on_delta(fragment)
                return "".join(fragments)

        llm = StreamingVisionLLM()
        monkeypatch.setattr(web_server.vd_llm, "get_llm", lambda: llm)
        request_id = "review-evidence-stream-1"
        request = urllib.request.Request(
            f"{base}/api/editor/film/command",
            data=json.dumps({
                "project_id": PROJECT_ID,
                "base": revision,
                "message": "根据审看标注调整标题",
                "review_item_id": "rv-stream",
                "selected_clip_id": "clip-a",
                "stream": True,
                "request_id": request_id,
            }, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            assert response.status == 200
            events = _read_sse_events(response, stop_on={"result", "error"})
        assert seen["opens"] == 1
        assert seen["deltas"] == fragments
        result_events = [item for item in events if item["event"] == "result"]
        assert result_events, events
        result = result_events[-1]["data"]
        assert result["ok"] is True
        assert result["proposal"]["base_revision"] == revision
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision


def test_streaming_evidence_failure_emits_error_and_leaves_no_proposal(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch) as (storage, base, web_server):
        project = _make_project(storage)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        _add_annotation(project, PROJECT_ID, revision, "rv-stream-fail")
        llm = _VisionRejectLLM()
        monkeypatch.setattr(web_server.vd_llm, "get_llm", lambda: llm)
        proposals_before = _proposal_ids_for(web_server, PROJECT_ID)
        request_id = "review-evidence-stream-fail-1"
        request = urllib.request.Request(
            f"{base}/api/editor/film/command",
            data=json.dumps({
                "project_id": PROJECT_ID,
                "base": revision,
                "message": "根据审看标注调整标题",
                "review_item_id": "rv-stream-fail",
                "selected_clip_id": "clip-a",
                "stream": True,
                "request_id": request_id,
            }, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            assert response.status == 200
            events = _read_sse_events(response, stop_on={"result", "error"})
        error_events = [item for item in events if item["event"] == "error"]
        assert error_events, events
        assert error_events[-1]["data"]["code"] == "VISION_INPUT_UNSUPPORTED"
        assert not [item for item in events if item["event"] == "result"]
        assert reject_calls(llm) == (1, 0, 0)
        assert _proposal_ids_for(web_server, PROJECT_ID) == proposals_before
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision


def test_cancel_during_streaming_evidence_stops_provider_without_proposal(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch) as (storage, base, web_server):
        project = _make_project(storage)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        _add_annotation(project, PROJECT_ID, revision, "rv-cancel")
        film_before = (project / "film.html").read_bytes()
        proposals_before = _proposal_ids_for(web_server, PROJECT_ID)
        provider_entered = threading.Event()
        provider_closed = threading.Event()
        seen = {"images": None}

        class ClosableStream:
            def close(self):
                provider_closed.set()

        class CancellableVisionLLM:
            supports_stream_cancellation = True

            def generate(self, prompt):
                raise AssertionError("cancelled vision path must not fall back to text")

            def generate_stream(self, prompt, **kwargs):
                raise AssertionError("cancelled vision path must not use text stream")

            def generate_with_images(self, prompt, images, *, system=None, on_delta=None,
                                     on_stream_open=None, cancel_event=None):
                seen["images"] = list(images)
                assert callable(on_delta) and callable(on_stream_open) and cancel_event is not None
                stream = ClosableStream()
                on_stream_open(stream)
                on_delta('{"summary":"partial')
                provider_entered.set()
                if not cancel_event.wait(timeout=5):
                    raise RuntimeError("server did not propagate cancellation upstream")
                return MODEL_OUTPUT

        llm = CancellableVisionLLM()
        monkeypatch.setattr(web_server.vd_llm, "get_llm", lambda: llm)
        request_id = "review-evidence-cancel-1"
        request = urllib.request.Request(
            f"{base}/api/editor/film/command",
            data=json.dumps({
                "project_id": PROJECT_ID,
                "base": revision,
                "message": "根据审看标注调整标题",
                "review_item_id": "rv-cancel",
                "selected_clip_id": "clip-a",
                "stream": True,
                "request_id": request_id,
            }, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
            method="POST",
        )
        events: list[tuple[str, dict]] = []
        with urllib.request.urlopen(request, timeout=30) as response:
            assert response.status == 200
            first = _read_one_sse_event(response)
            while first and first[0] == "progress":
                events.append(first)
                first = _read_one_sse_event(response)
            assert first and first[0] == "token", first
            events.append(first)
            assert provider_entered.wait(timeout=3)
            status, cancel_result = _request(
                base, "/api/editor/film/command/cancel", method="POST", payload={
                    "project_id": PROJECT_ID, "request_id": request_id,
                })
            assert status == 200 and cancel_result == {
                "ok": True, "cancel_requested": True, "stream_found": True,
            }, cancel_result
            while True:
                item = _read_one_sse_event(response)
                if not item:
                    break
                events.append(item)
        assert seen["images"] == [VALID_PNG]
        assert provider_closed.wait(timeout=3)
        assert not any(name in {"result", "error"} for name, _ in events), events
        assert (PROJECT_ID, request_id) not in web_server._FILM_AI_ACTIVE_STREAMS
        assert _proposal_ids_for(web_server, PROJECT_ID) == proposals_before
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision
        assert (project / "film.html").read_bytes() == film_before


def test_disconnect_during_streaming_evidence_discards_undelivered_proposal(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch) as (storage, base, web_server):
        monkeypatch.setattr(web_server, "FILM_AI_STREAM_PROGRESS_INTERVAL_SECONDS", 0.05)
        project = _make_project(storage)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        _add_annotation(project, PROJECT_ID, revision, "rv-disconnect")
        film_before = (project / "film.html").read_bytes()
        proposals_before = _proposal_ids_for(web_server, PROJECT_ID)
        upstream_closed = threading.Event()
        provider_returned = threading.Event()
        seen = {"images": None}

        class ClosableStream:
            def close(self):
                upstream_closed.set()

        class DisconnectVisionLLM:
            supports_stream_cancellation = True

            def generate(self, prompt):
                raise AssertionError("disconnect vision path must not fall back to text")

            def generate_stream(self, prompt, **kwargs):
                raise AssertionError("disconnect vision path must not use text stream")

            def generate_with_images(self, prompt, images, *, system=None, on_delta=None,
                                     on_stream_open=None, cancel_event=None):
                seen["images"] = list(images)
                assert callable(on_delta) and callable(on_stream_open) and cancel_event is not None
                on_stream_open(ClosableStream())
                on_delta(MODEL_OUTPUT)
                cancel_event.wait(timeout=5)
                provider_returned.set()
                return MODEL_OUTPUT

        llm = DisconnectVisionLLM()
        monkeypatch.setattr(web_server.vd_llm, "get_llm", lambda: llm)
        request_id = "review-evidence-disconnect-1"
        request = urllib.request.Request(
            f"{base}/api/editor/film/command",
            data=json.dumps({
                "project_id": PROJECT_ID,
                "base": revision,
                "message": "根据审看标注调整标题",
                "review_item_id": "rv-disconnect",
                "selected_clip_id": "clip-a",
                "stream": True,
                "request_id": request_id,
            }, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
            method="POST",
        )
        response = None
        try:
            response = urllib.request.urlopen(request, timeout=30)
            assert response.status == 200
            while True:
                event = _read_one_sse_event(response)
                assert event is not None
                if event[0] == "token":
                    assert event[1].get("fragment") == MODEL_OUTPUT
                    break
            candidates = [response]
            current = response
            seen_ids = {id(current)}
            for _ in range(6):
                next_value = getattr(current, "fp", None)
                if next_value is None:
                    next_value = getattr(current, "raw", None)
                if next_value is None:
                    next_value = getattr(current, "_sock", None)
                if next_value is None or id(next_value) in seen_ids:
                    break
                candidates.append(next_value)
                seen_ids.add(id(next_value))
                current = next_value
            sock = next(
                (item for item in candidates if callable(getattr(item, "setsockopt", None))), None)
            assert sock is not None, "could not access test response socket"
            sock.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER,
                struct.pack("hh" if os.name == "nt" else "ii", 1, 0))
            response.close()
            response = None
            assert upstream_closed.wait(timeout=3), "disconnect did not close upstream stream"
            assert provider_returned.wait(timeout=3), "provider did not finish after disconnect"
            deadline = time.monotonic() + 5
            key = (PROJECT_ID, request_id)
            while time.monotonic() < deadline and key in web_server._FILM_AI_ACTIVE_STREAMS:
                time.sleep(0.02)
            assert key not in web_server._FILM_AI_ACTIVE_STREAMS
            assert seen["images"] == [VALID_PNG]
            assert _proposal_ids_for(web_server, PROJECT_ID) == proposals_before
            assert fd.read_project_film(PROJECT_ID)["rev"] == revision
            assert (project / "film.html").read_bytes() == film_before
        finally:
            if response is not None:
                response.close()
            upstream_closed.set()
            provider_returned.set()


def reject_calls(llm: _VisionRejectLLM) -> tuple[int, int, int]:
    return llm.vision_calls, llm.generate_calls, llm.generate_stream_calls
