from __future__ import annotations

import importlib
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from PIL import Image

from video_director import film_document as fd


def _project(storage, project_id: str) -> None:
    project = storage / project_id
    (project / "images").mkdir(parents=True)
    image = Image.new("RGB", (64, 64))
    image.putdata([
        (240, 20, 20) if x < 32 else (20, 20, 240)
        for y in range(64) for x in range(64)
    ])
    image.save(project / "images" / "split.png")
    (project / "film.html").write_text(
        """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=64,height=64"></head>
<body><section id="image-track" data-label="image">
<img id="scopes-clip" src="images/split.png#t=0,1" at="0"
 style="left:0px;top:0px;width:64px;height:64px;object-fit:fill"></section></body></html>""",
        encoding="utf-8",
    )


def _post(port: int, payload: dict) -> tuple[int, dict]:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/editor/film/scopes",
        data=json.dumps(payload, allow_nan=True).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_scopes_api_uses_revision_bound_runtime_frame_without_contact_sheet(tmp_path, monkeypatch):
    storage = tmp_path / "composer"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "scope-api-project"
    _project(storage, project_id)
    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage
    web_server.STORAGE = storage.parent
    state = fd.read_project_film(project_id)
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, result = _post(server.server_port, {
            "project_id": project_id,
            "expected_revision": state["rev"],
            "time": 0.5,
        })
        assert status == 200, result
        assert result["ok"] is True
        assert result["revision"] == state["rev"]
        assert result["time"] == 0.5
        assert result["determinism_status"] == "PASS"
        assert isinstance(result["resource_snapshot"], dict)
        scopes = result["scopes"]
        assert scopes["source"] == "film-runtime-composited-frame"
        assert scopes["color_domain"] == "display-referred-srgb-encoded"
        assert scopes["source_dimensions"] == {"width": 64, "height": 64}
        assert scopes["sample_dimensions"] == {"width": 64, "height": 64}
        assert sum(scopes["histogram"]["red"]) == scopes["sample_pixels"]
        assert sum(scopes["histogram"]["blue"]) == scopes["sample_pixels"]
        assert not (storage / project_id / ".film" / "cache" / "look").exists()

        stale_status, stale = _post(server.server_port, {
            "project_id": project_id,
            "expected_revision": "0" * 64,
            "time": 0.5,
        })
        assert stale_status == 409, stale
        assert stale["code"] == "REVISION_CONFLICT"

        invalid_status, invalid = _post(server.server_port, {
            "project_id": project_id,
            "expected_revision": state["rev"],
            "time": float("nan"),
        })
        assert invalid_status == 422, invalid
        assert invalid["code"] == "INVALID_SCOPE_TIME"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
