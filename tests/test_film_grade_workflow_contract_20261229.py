"""Regression: a valid >4 MiB .cube LUT must reach the shared render payload.

The LUT importer accepts 3D LUTs up to 64x64x64 and files up to
color_lut.MAX_CUBE_BYTES (8 MiB).  A 55x55x55 cube is ~4.5 MiB, so it imports
and Studio preview serves it through /api/editor/film/media, but the render
payload only inlined LUT files up to 4 MiB.  offline look/render then tried to
fetch the LUT through the render HTTP server, which serves only the immutable
resource snapshot (clip sources, not LUT assets), and failed with HTTP 404.
Preview and render therefore disagreed for a valid imported LUT.
"""
from __future__ import annotations

import hashlib
import io
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest
from PIL import Image

from video_director import color_lut
from video_director import film_document as fd
from video_director import film_render

FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=320,height=180">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#000}</style></head>
<body><section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,1" at="0"
 style="left:0px;top:0px;width:320px;height:180px;object-fit:fill">
</section></body></html>'''

LUT_SIZE = 55
# Constant 0.2 / 0.4 / 0.6 outputs round exactly to 51 / 102 / 153 in 8-bit.
LUT_ROW = "0.200000 0.400000 0.600000"
LUT_TEXT = f"LUT_3D_SIZE {LUT_SIZE}\n" + "\n".join([LUT_ROW] * (LUT_SIZE ** 3))
EXPECTED_PIXEL = (51, 102, 153)
FOUR_MIB = 4 * 1024 * 1024


def _import_lut(port: int, project_id: str, data: bytes, filename: str):
    boundary = "----grade-large-lut-test"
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
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _center_pixel(png: bytes) -> tuple[int, int, int]:
    with Image.open(io.BytesIO(png)) as image:
        rgb = image.convert("RGB")
        return rgb.getpixel((rgb.width // 2, rgb.height // 2))


def test_large_valid_cube_lut_over_four_mib_is_projected_and_renders(tmp_path, monkeypatch):
    lut_bytes = LUT_TEXT.encode("utf-8")
    assert FOUR_MIB < len(lut_bytes) <= color_lut.MAX_CUBE_BYTES
    assert color_lut.parse_cube(LUT_TEXT)["kind"] == "3d"

    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "grade-large-lut"
    project = storage / project_id
    (project / "img").mkdir(parents=True)
    buffer = io.BytesIO()
    Image.new("RGB", (320, 180), (128, 64, 32)).save(buffer, format="PNG")
    (project / "img" / "p.png").write_bytes(buffer.getvalue())
    (project / fd.FILM_NAME).write_text(FILM, encoding="utf-8")

    import webui.server as web_server
    web_server = __import__("importlib").reload(web_server)
    web_server.COMPOSER_ROOT = storage
    web_server.STORAGE = storage.parent
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, imported = _import_lut(
            server.server_port, project_id, lut_bytes, "constant.cube")
        assert status == 200, imported
        assert imported["kind"] == "3d" and imported["size"] == LUT_SIZE
        asset_id = imported["asset_id"]
        assert imported["sha256"] == hashlib.sha256(lut_bytes).hexdigest()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    revision = fd.read_project_film(project_id)["rev"]
    edited = fd.edit_project_film(
        project_id, revision,
        [{"op": "set", "clip": "i1", "field": "data-film-grade",
          "value": {"version": 1, "basic": {"exposure_ev": 0.0},
                    "lut": {"asset_id": asset_id, "strength": 1.0}}}],
        require_base=True, source="grade-large-lut-test",
    )
    assert edited.get("ok") is True

    payload = fd.film_payload(project_id, fd.read_project_film(project_id))
    clip = payload["tracks"][0]["clips"][0]
    assert clip["grade_lut_sha256"] == imported["sha256"]
    # Preview and the offline look/render share this exact inline payload.
    assert clip["grade_lut_data"] == LUT_TEXT

    pytest.importorskip("playwright.sync_api")
    look = film_render.look_project_film(
        project_id, expected_revision=edited["rev"],
        times=[0.0], publish_sheet=False, include_frame_pngs=True,
    )
    assert look["ok"] is True
    assert _center_pixel(look["frame_pngs"][0.0]) == EXPECTED_PIXEL
