from __future__ import annotations

import importlib
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from video_director.plugin_host.state import PLUGIN_STATE_REF


def _start(tmp_path, monkeypatch):
    storage = tmp_path / "composer"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "plugin-api-project"
    project = storage / project_id
    project.mkdir()
    (project / "film.html").write_text(
        "<!doctype html><html><body>plugin api film</body></html>",
        encoding="utf-8",
    )
    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage
    web_server.STORAGE = storage.parent
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return project, server, thread


def _stop(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _request(port: int, method: str, path: str, payload: dict | None = None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_plugins_api_lists_and_toggles_state_without_touching_film(
    tmp_path, monkeypatch,
):
    project, server, thread = _start(tmp_path, monkeypatch)
    try:
        film_before = (project / "film.html").read_bytes()
        port = server.server_port
        path = "/api/editor/film/plugins?project_id=plugin-api-project"

        status, result = _request(port, "GET", path)
        assert status == 200, result
        assert result["ok"] is True
        assert result["project_id"] == "plugin-api-project"
        assert [item["id"] for item in result["plugins"]] == [
            "video-director.color",
            "video-director.edit",
            "video-director.history",
            "video-director.screening",
        ]
        assert all(item["state"] == "enabled" for item in result["plugins"])
        assert result["diagnostics"] == []

        status, result = _request(port, "POST", "/api/editor/film/plugins", {
            "project_id": "plugin-api-project",
            "plugin_id": "video-director.screening",
            "action": "disable",
        })
        assert status == 200, result
        states = {item["id"]: item["state"] for item in result["plugins"]}
        assert states["video-director.screening"] == "disabled"
        stored = json.loads(
            (project / PLUGIN_STATE_REF).read_text(encoding="utf-8"))
        assert stored["disabled"] == ["video-director.screening"]
        assert (project / "film.html").read_bytes() == film_before

        status, result = _request(port, "GET", path)
        states = {item["id"]: item["state"] for item in result["plugins"]}
        assert states["video-director.screening"] == "disabled"

        status, result = _request(port, "POST", "/api/editor/film/plugins", {
            "project_id": "plugin-api-project",
            "plugin_id": "video-director.screening",
            "action": "enable",
        })
        assert status == 200, result
        assert all(item["state"] == "enabled" for item in result["plugins"])
        assert (project / "film.html").read_bytes() == film_before
    finally:
        _stop(server, thread)


def test_plugins_api_rejects_bad_requests_and_unknown_plugin(tmp_path, monkeypatch):
    _project, server, thread = _start(tmp_path, monkeypatch)
    try:
        port = server.server_port
        status, result = _request(port, "POST", "/api/editor/film/plugins", {
            "project_id": "plugin-api-project",
            "plugin_id": "video-director.color",
            "action": "toggle",
        })
        assert status == 400, result
        assert result["code"] == "INVALID_PLUGIN_REQUEST"

        status, result = _request(port, "POST", "/api/editor/film/plugins", {
            "project_id": "plugin-api-project",
            "plugin_id": "",
            "action": "enable",
        })
        assert status == 400, result
        assert result["code"] == "INVALID_PLUGIN_REQUEST"

        status, result = _request(port, "POST", "/api/editor/film/plugins", {
            "project_id": "plugin-api-project",
            "plugin_id": "video-director.missing",
            "action": "enable",
        })
        assert status == 404, result
        assert result["code"] == "UNKNOWN_PLUGIN"

        status, result = _request(port, "POST", "/api/editor/film/plugins", {
            "project_id": "plugin-api-project",
            "plugin_id": "Bad ID!",
            "action": "enable",
        })
        assert status == 422, result
        assert result["code"] == "INVALID_PLUGIN_ID"
    finally:
        _stop(server, thread)


def test_plugins_api_missing_project_and_corrupt_state_fail_closed(
    tmp_path, monkeypatch,
):
    project, server, thread = _start(tmp_path, monkeypatch)
    try:
        port = server.server_port
        status, result = _request(
            port, "GET",
            "/api/editor/film/plugins?project_id=missing-project",
        )
        assert status == 409, result
        assert result["code"] == "PLUGIN_PATH_UNSAFE"

        state_path = project / PLUGIN_STATE_REF
        state_path.parent.mkdir(parents=True)
        state_path.write_text("{not json", encoding="utf-8")
        before = state_path.read_bytes()

        status, result = _request(
            port, "GET",
            "/api/editor/film/plugins?project_id=plugin-api-project",
        )
        assert status == 422, result
        assert result["code"] == "INVALID_PLUGIN_STATE"

        status, result = _request(port, "POST", "/api/editor/film/plugins", {
            "project_id": "plugin-api-project",
            "plugin_id": "video-director.color",
            "action": "disable",
        })
        assert status == 422, result
        assert result["code"] == "INVALID_PLUGIN_STATE"
        assert state_path.read_bytes() == before
    finally:
        _stop(server, thread)
