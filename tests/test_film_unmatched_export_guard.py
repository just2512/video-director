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


def _write_film(storage_root, project_id: str, *, unmatched: bool, monkeypatch):
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage_root))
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


def _shutdown(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_render_http_route_blocks_unmatched_before_creating_workflow_run(
    tmp_path, monkeypatch
):
    storage_root = tmp_path / "composer"
    storage_root.mkdir()
    project_id = "unmatched-export-http"
    state = _write_film(storage_root, project_id, unmatched=True, monkeypatch=monkeypatch)

    from video_director import workflow_run as wf

    start_run_calls = []
    monkeypatch.setattr(
        wf,
        "start_run",
        lambda *args, **kwargs: start_run_calls.append((args, kwargs)),
    )
    server, thread = _serve(monkeypatch, storage_root)
    try:
        status, response = _post_json(
            f"http://127.0.0.1:{server.server_port}/api/editor/film/render",
            {"project_id": project_id, "expected_revision": state["rev"]},
        )
        assert status == 409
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
        encoded = json.dumps(response, ensure_ascii=False)
        assert "../assets/" not in encoded
        assert "data-asset-id" not in encoded
        assert start_run_calls == []
        assert not (storage_root / project_id / "render").exists()
        assert not (storage_root / project_id / "qc").exists()
    finally:
        _shutdown(server, thread)


def test_workflow_entrypoint_blocks_unmatched_when_called_without_http_route(
    tmp_path, monkeypatch
):
    storage_root = tmp_path / "composer"
    storage_root.mkdir()
    project_id = "unmatched-export-direct"
    state = _write_film(storage_root, project_id, unmatched=True, monkeypatch=monkeypatch)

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
    project_id = "ordinary-film-export"
    state = _write_film(storage_root, project_id, unmatched=False, monkeypatch=monkeypatch)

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
    project_id = "unmatched-export-renderer"
    state = _write_film(storage_root, project_id, unmatched=True, monkeypatch=monkeypatch)

    from video_director.film_render import FilmRenderError, render_project_film

    with pytest.raises(FilmRenderError) as rejected:
        render_project_film(project_id, state["rev"], fps=30)

    assert rejected.value.code == "UNMATCHED_SLOTS_PRESENT"
    assert rejected.value.status == 409
    assert rejected.value.details["unmatched_slots"][0]["clip_id"] == "slot-1"
    assert not (storage_root / project_id / "render").exists()


def test_placeholder_mode_requires_explicit_mode_and_registers_non_final_run(
    tmp_path, monkeypatch
):
    storage_root = tmp_path / "composer"
    storage_root.mkdir()
    project_id = "placeholder-mode-explicit"
    state = _write_film(storage_root, project_id, unmatched=True, monkeypatch=monkeypatch)

    from video_director import workflow_run as wf

    workflow_calls = []

    def capture_workflow(*args, **kwargs):
        workflow_calls.append((args, kwargs))
        return "placeholder-run-id"

    monkeypatch.setattr(wf, "run_film_render_async", capture_workflow)
    server, thread = _serve(monkeypatch, storage_root)
    try:
        status, response = _post_json(
            f"http://127.0.0.1:{server.server_port}/api/editor/film/render",
            {
                "project_id": project_id,
                "expected_revision": state["rev"],
                "unmatched_export_mode": "placeholder",
            },
        )
        assert status == 202
        assert response["ok"] is True
        assert response["delivery_mode"] == "NON_FINAL"
        assert response["run_id"] == "placeholder-run-id"
        assert workflow_calls[0][0][:2] == (project_id, state["rev"])
        assert workflow_calls[0][1]["unmatched_export_mode"] == "placeholder"
        assert not (storage_root / project_id / "render" / f"film-final-{state['rev']}.mp4").exists()
    finally:
        _shutdown(server, thread)


def test_workflow_placeholder_mode_registers_separate_run_kind(
    tmp_path, monkeypatch
):
    storage_root = tmp_path / "composer"
    storage_root.mkdir()
    project_id = "placeholder-workflow-direct"
    state = _write_film(storage_root, project_id, unmatched=True, monkeypatch=monkeypatch)

    from video_director import workflow_run as wf

    start_run_calls = []
    thread_calls = []

    def capture_start_run(*args, **kwargs):
        start_run_calls.append((args, kwargs))
        return "placeholder-direct-run"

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
    run_id = wf.run_film_render_async(
        project_id,
        state["rev"],
        fps=30,
        unmatched_export_mode="placeholder",
    )

    assert run_id == "placeholder-direct-run"
    assert start_run_calls[0][0][0] == "film_render_placeholder"
    assert thread_calls[0].kwargs["args"][-1] == "placeholder"
    assert thread_calls[0].started is True


def test_placeholder_mode_rejects_invalid_unmatched_before_run_allocation(
    tmp_path, monkeypatch
):
    storage_root = tmp_path / "composer"
    storage_root.mkdir()
    project_id = "placeholder-mode-invalid"
    state = _write_film(storage_root, project_id, unmatched=True, monkeypatch=monkeypatch)
    document = state["doc"]
    document["tracks"][0]["clips"][1]["attrs"]["data-unmatched-duration"] = "0"
    film_path = storage_root / project_id / fd.FILM_NAME
    film_path.write_bytes(fd.serialize_film(document).encode("utf-8"))
    state = fd.read_project_film(project_id)

    from video_director import workflow_run as wf

    start_run_calls = []
    monkeypatch.setattr(
        wf,
        "start_run",
        lambda *args, **kwargs: start_run_calls.append((args, kwargs)),
    )
    server, thread = _serve(monkeypatch, storage_root)
    try:
        status, response = _post_json(
            f"http://127.0.0.1:{server.server_port}/api/editor/film/render",
            {
                "project_id": project_id,
                "expected_revision": state["rev"],
            },
        )
        assert status == 409
        assert response["code"] == "UNMATCHED_SLOTS_PRESENT"
        assert start_run_calls == []
        assert not (storage_root / project_id / "render").exists()
        assert not (storage_root / project_id / "qc").exists()

        status, response = _post_json(
            f"http://127.0.0.1:{server.server_port}/api/editor/film/render",
            {
                "project_id": project_id,
                "expected_revision": state["rev"],
                "unmatched_export_mode": "placeholder",
            },
        )
        assert status == 422
        assert response["code"] == "UNMATCHED_SLOT_INVALID"
        assert response["unmatched_slots"][0]["code"] == "UNMATCHED_SLOT_INVALID"
        assert start_run_calls == []
        assert not (storage_root / project_id / "render").exists()
        assert not (storage_root / project_id / "qc").exists()
    finally:
        _shutdown(server, thread)


def test_public_renderer_rejects_invalid_unmatched_in_placeholder_mode(
    tmp_path, monkeypatch
):
    storage_root = tmp_path / "composer"
    storage_root.mkdir()
    project_id = "placeholder-renderer-invalid"
    state = _write_film(storage_root, project_id, unmatched=True, monkeypatch=monkeypatch)
    document = state["doc"]
    document["tracks"][0]["clips"][1]["attrs"]["data-unmatched-duration"] = "0"
    film_path = storage_root / project_id / fd.FILM_NAME
    film_path.write_bytes(fd.serialize_film(document).encode("utf-8"))
    state = fd.read_project_film(project_id)

    from video_director.film_render import FilmRenderError, render_project_film

    with pytest.raises(FilmRenderError) as rejected:
        render_project_film(
            project_id,
            expected_revision=state["rev"],
            unmatched_export_mode="placeholder",
        )

    assert rejected.value.code == "UNMATCHED_SLOT_INVALID"
    assert rejected.value.status == 422
    assert not (storage_root / project_id / "render").exists()


def test_placeholder_mode_requires_at_least_one_unmatched_slot(
    tmp_path, monkeypatch
):
    storage_root = tmp_path / "composer"
    storage_root.mkdir()
    project_id = "placeholder-without-unmatched"
    state = _write_film(storage_root, project_id, unmatched=False, monkeypatch=monkeypatch)

    from video_director import workflow_run as wf

    start_run_calls = []
    monkeypatch.setattr(
        wf,
        "start_run",
        lambda *args, **kwargs: start_run_calls.append((args, kwargs)),
    )
    with pytest.raises(fd.FilmError) as rejected:
        wf.run_film_render_async(
            project_id,
            state["rev"],
            fps=30,
            unmatched_export_mode="placeholder",
        )

    assert rejected.value.code == "PLACEHOLDER_REQUIRES_UNMATCHED"
    assert rejected.value.status == 422
    assert start_run_calls == []
    assert not (storage_root / project_id / "render").exists()


def test_workflow_preflight_rechecks_revision_under_project_lock(
    tmp_path, monkeypatch
):
    storage_root = tmp_path / "composer"
    storage_root.mkdir()
    project_id = "unmatched-export-lock-race"
    state = _write_film(storage_root, project_id, unmatched=False, monkeypatch=monkeypatch)

    from video_director import workflow_run as wf
    from video_director.project_lock import project_lock as real_project_lock

    lock_attempted = threading.Event()
    finished = threading.Event()
    errors = []
    start_run_calls = []

    def observed_project_lock(pid):
        lock_attempted.set()
        return real_project_lock(pid)

    def invoke_export():
        try:
            wf.run_film_render_async(project_id, state["rev"], fps=30)
        except Exception as exc:
            errors.append(exc)
        finally:
            finished.set()

    monkeypatch.setattr(wf, "project_lock", observed_project_lock)
    monkeypatch.setattr(
        wf,
        "start_run",
        lambda *args, **kwargs: start_run_calls.append((args, kwargs)),
    )

    with real_project_lock(project_id):
        worker = threading.Thread(target=invoke_export, daemon=True)
        worker.start()
        assert lock_attempted.wait(timeout=5)

        # Simulate a valid FilmDocument writer committing while holding the
        # same project lock. The queued export must see this new revision.
        current = fd.read_project_film(project_id)
        document = current["doc"]
        document["tracks"][0]["clips"].append(fd.create_unmatched_slot(
            "A newly unresolved close-up",
            2,
            at=2,
            reason="NO_CANDIDATE",
            clip_id="slot-created-during-preflight",
        ))
        film_path = storage_root / project_id / fd.FILM_NAME
        film_path.write_bytes(fd.serialize_film(document).encode("utf-8"))

    assert finished.wait(timeout=5)
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], fd.FilmError)
    assert errors[0].code == "REVISION_CONFLICT"
    assert start_run_calls == []
    assert not (storage_root / project_id / "render").exists()


def test_http_default_export_blocks_invalid_unmatched_slot_without_leaking_source(
    tmp_path, monkeypatch
):
    storage_root = tmp_path / "composer"
    storage_root.mkdir()
    project_id = "unmatched-export-invalid-slot"
    state = _write_film(storage_root, project_id, unmatched=True, monkeypatch=monkeypatch)

    # The parser accepts the persisted structure, while the QC contract
    # classifies a non-positive explicit duration as an invalid UNMATCHED slot.
    document = state["doc"]
    document["tracks"][0]["clips"][1]["attrs"]["data-unmatched-duration"] = "0"
    film_path = storage_root / project_id / fd.FILM_NAME
    film_path.write_bytes(fd.serialize_film(document).encode("utf-8"))
    state = fd.read_project_film(project_id)

    from video_director import workflow_run as wf

    start_run_calls = []
    monkeypatch.setattr(
        wf,
        "start_run",
        lambda *args, **kwargs: start_run_calls.append((args, kwargs)),
    )
    server, thread = _serve(monkeypatch, storage_root)
    try:
        status, response = _post_json(
            f"http://127.0.0.1:{server.server_port}/api/editor/film/render",
            {"project_id": project_id, "expected_revision": state["rev"]},
        )
        assert status == 409
        assert response["code"] == "UNMATCHED_SLOTS_PRESENT"
        assert response["unmatched_slots"][0]["code"] == "UNMATCHED_SLOT_INVALID"
        assert response["unmatched_slots"][0]["severity"] == "ERROR"
        assert "attrs.data-unmatched-duration" in response["unmatched_slots"][0]["invalid_fields"]
        encoded = json.dumps(response, ensure_ascii=False)
        assert "../assets/" not in encoded
        assert "data-asset-id" not in encoded
        assert start_run_calls == []
        assert not (storage_root / project_id / "render").exists()
        assert not (storage_root / project_id / "qc").exists()
    finally:
        _shutdown(server, thread)
