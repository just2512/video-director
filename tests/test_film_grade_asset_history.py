"""LUT import -> manifest -> closure -> history restore lifecycle."""
from __future__ import annotations

import hashlib
import io
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image

from video_director import film_document as fd
from video_director import project_history
from video_director.film_dependency_closure import compute_dependency_closure
from video_director.project_version_store import ProjectVersionStore


def _film() -> str:
    return '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=64,height=64"></head>
<body><section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,1" at="0"></section></body></html>'''


def _storage(tmp_path, monkeypatch) -> Path:
    storage = tmp_path / "composer"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project = storage / "grade-lut-project"
    (project / "img").mkdir(parents=True)
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (40, 80, 120)).save(buffer, format="PNG")
    (project / "img" / "p.png").write_bytes(buffer.getvalue())
    (project / "film.html").write_text(_film(), encoding="utf-8")
    return storage


def _import_lut(port: int, project_id: str, data: bytes, filename: str = "look.cube"):
    boundary = "----grade-lut-test"
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"project_id\"\r\n\r\n"
        f"{project_id}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
        f"filename=\"{filename}\"\r\nContent-Type: text/plain\r\n\r\n"
    ).encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/editor/film/grade-lut",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_lut_import_manifest_closure_history_restore(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = storage / "grade-lut-project"
    import webui.server as web_server
    web_server = __import__("importlib").reload(web_server)
    web_server.COMPOSER_ROOT = storage
    web_server.STORAGE = storage.parent
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        lut_text = "LUT_1D_SIZE 2\n0 0 0\n1 1 1\n"
        status, imported = _import_lut(server.server_port, "grade-lut-project",
                                       lut_text.encode("utf-8"))
        assert status == 200, imported
        asset_id = imported["asset_id"]
        lut_relative = imported["file"]
        written = (project / lut_relative).read_bytes()
        assert written.decode("utf-8").startswith("LUT_1D_SIZE 2")
        assert hashlib.sha256(written).hexdigest() == imported["sha256"]
        manifest = json.loads((project / "assets" / "manifest.json").read_text(encoding="utf-8"))
        entry = next(item for item in manifest if item["id"] == asset_id)
        assert entry["type"] == "lut"
        assert entry["sha256"] == imported["sha256"]

        revision = fd.read_project_film("grade-lut-project")["rev"]
        edited = fd.edit_project_film(
            "grade-lut-project", revision,
            [{"op": "set", "clip": "i1", "field": "data-film-grade",
              "value": {"version": 1, "basic": {"exposure_ev": 0.25},
                        "lut": {"asset_id": asset_id, "strength": 0.8}}}],
            require_base=True, source="grade-asset-history-test",
        )
        assert edited.get("ok") is True

        closure = compute_dependency_closure("grade-lut-project")
        node = next(
            (item for item in closure["nodes"] if item["ref"] == lut_relative), None)
        assert node is not None and node["status"] == "PRESENT", closure.get("missing")
        assert node["sha256"] == entry["sha256"]

        saved = project_history.save_project_version(
            "grade-lut-project", label="grade-lut-test")
        store = ProjectVersionStore("grade-lut-project")
        verify = store.verify()
        assert verify["problems"] == [] and verify["git_problems"] == []

        lut_bytes_before = (project / lut_relative).read_bytes()
        (project / lut_relative).write_bytes(b"LUT_1D_SIZE 2\n1 1 1\n0 0 0\n")
        restored = project_history.restore_project_version(
            "grade-lut-project", saved["version_id"])
        assert restored["restore_status"] == "COMPLETE"
        assert (project / lut_relative).read_bytes() == lut_bytes_before

        (project / lut_relative).unlink()
        missing = compute_dependency_closure("grade-lut-project")
        assert any(item["ref"] == lut_relative for item in missing["missing"])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_lut_import_rejects_corrupt_file_and_keeps_manifest(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    import webui.server as web_server
    web_server = __import__("importlib").reload(web_server)
    web_server.COMPOSER_ROOT = storage
    web_server.STORAGE = storage.parent
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        before = (storage / "grade-lut-project" / "assets").exists()
        status, payload = _import_lut(
            server.server_port, "grade-lut-project",
            b"LUT_3D_SIZE 2\n0 0 0\n", filename="broken.cube")
        assert status == 422, payload
        assert payload["code"] == "LUT_ROW_COUNT_MISMATCH"
        manifest_path = storage / "grade-lut-project" / "assets" / "manifest.json"
        if before:
            assert not manifest_path.exists() or not json.loads(
                manifest_path.read_text(encoding="utf-8"))
        status, payload = _import_lut(
            server.server_port, "grade-lut-project",
            b"not a lut", filename="not-a.cube")
        assert status == 422
        assert payload["code"] == "LUT_MISSING_SIZE"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
