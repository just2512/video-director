from __future__ import annotations

import importlib
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from video_director import film_document as fd


BASE_FILM = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=1920,height=1080"></head>
<body><section id="video-main">
<video id="clip-a" src="../assets/a.mp4#t=0,2" at="0"></video>
</section></body></html>"""


def _write_film(storage_root, project_id: str, *, unmatched: bool):
    project_root = storage_root / project_id
    project_root.mkdir(parents=True)
    document = fd.parse_film(BASE_FILM)
    if unmatched:
        document["tracks"][0]["clips"].append(fd.create_unmatched_slot(
            "People crossing a night street",
            3,
            at=2,
            reason="NO_CANDIDATE",
            clip_id="slot-1",
        ))
    film_path = project_root / fd.FILM_NAME
    film_path.write_bytes(fd.serialize_film(document).encode("utf-8"))
    return fd.read_project_film(project_id)


def _post_json(url: str, payload: dict):
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Connection": "close"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read().decode("utf-8"))


def _serve(monkeypatch, storage_root):
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage_root))
    import webui.server as web_server

    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage_root
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


@pytest.mark.parametrize("request_mode", [None, "placeholder"])
def test_render_http_route_blocks_unmatched_before_creating_workflow_run(
    tmp_path, monkeypatch, request_mode
):
    storage_root = tmp_path / "composer"
    storage_root.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage_root))
    project_id = "unmatched-export-http"
    state = _write_film(storage_root, project_id, unmatched=True)

    from video_director import workflow_run as wf

    start_run_calls = []

    def capture_start_run(*args, **kwargs):
        start_run_calls.append((args, kwargs))
        return "unexpected-run-id"

    monkeypatch.setattr(wf, "start_run", capture_start_run)
    server, thread = _serve(monkeypatch, storage_root)
    payload = {
        "project_id": project_id,
        "expected_revision": state["rev"],
    }
    if request_mode is not None:
        # Placeholder export is not implemented yet; an unsupported mode must
        # not silently turn a formal export into a non-final placeholder render.
        payload["unmatched_export_mode"] = request_mode

    try:
        status, response = _post_json(
            f"http://127.0.0.1:{server.server_port}/api/editor/film/render",
            payload,
        )
        assert status == 409, response
        assert response["ok"] is False
        assert response["code"] == "UNMATCHED_SLOTS_PRESENT"
        assert response["unmatched_slots"] == [{
            "code": "UNMATCHED_SLOT_PRESENT",
            "severity": "BLOCKING",
            "clip_id": "slot-1",
            "track_id": "video-main",
            "at": 2.0,
            "duration": 3.0,
            "requirement": "People crossing a night street",
            "reason": "NO_CANDIDATE",
            "track_index": 0,
            "clip_index": 1,
            "blocking": True,
        }]
        assert "run_id" not in response
        serialized = json.dumps(response, ensure_ascii=False)
        assert "../assets/" not in serialized
        assert "data-asset-id" not in serialized
        assert start_run_calls == []
        assert not (storage_root / project_id / "render").exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_workflow_entrypoint_blocks_unmatched_when_called_without_http_route(
    tmp_path, monkeypatch
):
    storage_root = tmp_path / "composer"
    storage_root.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage_root))
    project_id = "unmatched-export-direct"
    state = _write_film(storage_root, project_id, unmatched=True)

    from video_director import workflow_run as wf

    start_run_calls = []
    monkeypatch.setattr(
        wf,
        "start_run",
        lambda *args, **kwargs: start_run_calls.append((args, kwargs)),
    )

    with pytest.raises(fd.FilmError) as rejected:
        wf.run_film_render_async(project_id, state["rev"], fps=30)

    assert rejected.value.code == "UNMATCHED_SLOTS_PRESENT"
    assert rejected.value.status == 409
    assert rejected.value.details["unmatched_slots"][0]["clip_id"] == "slot-1"
    assert start_run_calls == []
    assert not (storage_root / project_id / "render").exists()


def test_workflow_entrypoint_keeps_ordinary_film_render_available(
    tmp_path, monkeypatch
):
    storage_root = tmp_path / "composer"
    storage_root.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage_root))
    project_id = "ordinary-film-export"
    state = _write_film(storage_root, project_id, unmatched=False)

    from video_director import workflow_run as wf

    start_run_calls = []
    thread_calls = []

    def capture_start_run(*args, **kwargs):
        start_run_calls.append((args, kwargs))
        return "ordinary-run-id"

    class CapturedThread:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs
            self.started = False
            thread_calls.append(self)

        def start(self):
            self.started = True

    monkeypatch.setattr(wf, "start_run", capture_start_run)
    monkeypatch.setattr(wf.threading, "Thread", CapturedThread)

    run_id = wf.run_film_render_async(project_id, state["rev"], fps=30)

    assert run_id == "ordinary-run-id"
    assert len(start_run_calls) == 1
    assert start_run_calls[0][0][0] == "film_render_final"
    assert len(thread_calls) == 1
    assert thread_calls[0].started is True


def test_public_renderer_entry_blocks_unmatched_cli_and_direct_call(
    tmp_path, monkeypatch
):
    storage_root = tmp_path / "composer"
    storage_root.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage_root))
    project_id = "unmatched-export-renderer"
    state = _write_film(storage_root, project_id, unmatched=True)

    from video_director.film_render import FilmRenderError, render_project_film

    with pytest.raises(FilmRenderError) as rejected:
        render_project_film(project_id, state["rev"], fps=30)

    assert rejected.value.code == "UNMATCHED_SLOTS_PRESENT"
    assert rejected.value.status == 409
    assert rejected.value.details["unmatched_slots"][0]["clip_id"] == "slot-1"
    assert not (storage_root / project_id / "render").exists()
