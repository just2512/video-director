"""HTTP API tests for read-only Screening Revision A/B history access.

``GET /api/editor/film/history/versions`` and
``POST /api/editor/film/history/compare`` must answer only from saved History
content-addressed data: uninitialized queries create nothing, initialized
queries leave every project byte unchanged, corrupt/unpinned versions fail
closed, and comparable revisions render real historical A/B frames from each
saved version's own HistoryRenderSnapshot (never the live workspace).

The rendering tests use real Chromium and real History CAS fixtures.  Any
blocked/failed compare returns a non-2xx response with ``ok: false`` and no
image data anywhere.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import subprocess
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from PIL import Image

from video_director import film_document as fd
from video_director import film_history_render as history_render
from video_director import film_render
from video_director import history_read_service as read_service
from video_director import project_version_store as store_module
from webui import server as web_server

PROJECT_ID = "p1"
A_COLOR = (220, 30, 30)
B_COLOR = (30, 200, 40)
C_COLOR = (30, 40, 220)
D_COLOR = (230, 200, 30)
_STYLE = "left:0px;top:0px;width:160px;height:90px"
_PNG_PREFIX = "data:image/png;base64,"


def _request(base_url: str, path: str, *, method: str = "GET", payload: dict | None = None):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request = Request(
        base_url + path,
        data=body,
        headers={"Content-Type": "application/json"} if body is not None else {},
        method=method,
    )
    try:
        with urlopen(request, timeout=120) as response:
            raw = response.read()
            return response.status, json.loads(raw.decode("utf-8")) if raw else {}
    except HTTPError as response:
        raw = response.read()
        return response.code, json.loads(raw.decode("utf-8")) if raw else {}


@contextmanager
def _running_server(tmp_path, monkeypatch):
    root = tmp_path / "storage"
    root.mkdir(parents=True, exist_ok=True)
    run_temp = tmp_path / "run-temp"
    run_temp.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(root))
    monkeypatch.setenv("VIDEO_DIRECTOR_RUN_TEMP", str(run_temp))
    monkeypatch.setattr(web_server, "STORAGE", root.parent)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield root, f"http://127.0.0.1:{httpd.server_port}", run_temp
    finally:
        httpd.shutdown()
        httpd.server_close()


def _film(
        scene_src: str = "scenes/a.html", label: str = "scene", *,
        at: str = "0", width: int = 160, height: int = 90,
        fps: int | None = None) -> str:
    viewport = f'<meta name="viewport" content="width={width},height={height}">'
    fps_meta = f'<meta name="film-fps" content="{fps}">' if fps is not None else ""
    clip_style = f"left:0px;top:0px;width:{width}px;height:{height}px"
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        f"{viewport}{fps_meta}"
        '<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style>'
        f'</head><body><section id="scene" data-label="{label}">'
        f'<iframe id="scene-frame" src="{scene_src}#t=0,2" at="{at}" '
        f'style="{clip_style}"></iframe></section></body></html>'
    )


def _scene(color: tuple[int, int, int]) -> str:
    r, g, b = color
    css = f"rgb({r},{g},{b})"
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        f'<style>html,body{{margin:0;width:100%;height:100%;background:{css};overflow:hidden}}'
        f'#background{{position:fixed;inset:0;background:{css}}}</style></head>'
        '<body><div id="background"></div><script>'
        'window.film={duration:2,ready:Promise.resolve(),frame:function(t){'
        f'document.getElementById("background").style.backgroundColor="{css}";'
        '}};</script></body></html>'
    )


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(root: Path, rel: str, data: bytes) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _make_project(storage: Path, pid: str = PROJECT_ID, *,
                  film_text: str | None = None,
                  scene_color: tuple[int, int, int] = A_COLOR) -> Path:
    root = storage / pid
    root.mkdir(parents=True, exist_ok=True)
    _write(root, "film.html", (film_text or _film()).encode("utf-8"))
    _write(root, "scenes/a.html", _scene(scene_color).encode("utf-8"))
    fd.parse_film((root / "film.html").read_text(encoding="utf-8"))
    return root


def _init_user_git(root: Path) -> Path:
    subprocess.run(["git", "init", "--quiet", os.fspath(root)], check=True, capture_output=True)
    return _write(root, ".git/claude-sentinel", b"do-not-touch\n")


def _save(pid: str = PROJECT_ID, label: str | None = None) -> dict:
    return store_module.ProjectVersionStore(pid).save(label=label)


def _fingerprint(root: Path) -> dict[str, tuple]:
    state: dict[str, tuple] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            state[rel] = ("link", os.readlink(path))
        elif path.is_dir():
            state[rel] = ("dir",)
        elif path.is_file():
            data = path.read_bytes()
            state[rel] = ("file", len(data), _sha(data))
        else:
            state[rel] = ("other",)
    return state


def _codes(result: dict) -> list[str]:
    return [reason["code"] for reason in result["reasons"]]


def _entries(pid: str, version_id: str) -> dict[str, dict]:
    manifest = read_service.read_manifest(pid, version_id)
    return {entry["ref"]: entry for entry in manifest["entries"]}


def _cas_path(project_root: Path, entry: dict) -> Path:
    base = project_root / ".video-director" / "history" / "objects"
    if entry.get("kind") == "media":
        base = base / "media"
    return base / entry["cas"]


def _center_pixel(png_bytes: bytes) -> tuple[int, int, int]:
    with Image.open(io.BytesIO(png_bytes)) as image:
        rgb = image.convert("RGB")
        return rgb.getpixel((rgb.width // 2, rgb.height // 2))


def _assert_color(actual: tuple[int, int, int], expected: tuple[int, int, int],
                  tolerance: int = 24) -> None:
    assert all(abs(int(a) - int(e)) <= tolerance
               for a, e in zip(actual, expected)), (actual, expected)


def _decode_side_png(side: dict) -> bytes:
    image = side["image"]
    assert image["mime_type"] == "image/png"
    data_url = image["data_url"]
    assert data_url.startswith(_PNG_PREFIX)
    raw = base64.b64decode(data_url[len(_PNG_PREFIX):], validate=True)
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(raw) == image["byte_length"]
    assert _sha(raw) == image["sha256"]
    with Image.open(io.BytesIO(raw)) as decoded:
        decoded.verify()
    return raw


def _assert_side_snapshot_matches_manifest(side: dict, version_id: str) -> None:
    manifest = read_service.read_manifest(PROJECT_ID, version_id)
    entries = {entry["ref"]: entry for entry in manifest["entries"]}
    report = side["resource_snapshot"]
    assert report["project_id"] == PROJECT_ID
    assert report["version_id"] == version_id
    resources = {entry["src"]: entry for entry in report["resources"]}
    assert {"film.html", "scenes/a.html"} <= set(resources)
    for ref in ("film.html", "scenes/a.html"):
        assert resources[ref]["sha256"] == entries[ref]["sha256"]
        assert resources[ref]["size_bytes"] == entries[ref]["size_bytes"]
    for entry in report["resources"]:
        assert len(entry["sha256"]) == 64
        assert entry["size_bytes"] > 0


def _assert_ready_side(side: dict, version_id: str, time_seconds: float) -> None:
    assert side["version_id"] == version_id
    assert side["status"] == "READY" and side["code"] == "READY"
    assert side["error"] is None
    assert side["source"] == "history" and side["provenance"] == "history"
    manifest = read_service.read_manifest(PROJECT_ID, version_id)
    assert side["revision"] == manifest["film_revision"]
    assert side["time"] == time_seconds
    assert side["active_clip_id"] == "scene-frame"
    assert [clip["clip_id"] for clip in side["active_clips"]] == ["scene-frame"]
    assert side["determinism_status"] == "PASS"
    assert side["snapshot_code"] is None and side["ref"] is None
    _assert_side_snapshot_matches_manifest(side, version_id)


def _assert_no_image_data(payload: dict) -> None:
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "data:image" not in serialized
    assert _PNG_PREFIX not in serialized
    images = payload.get("images") or {}
    for side_name in ("base", "target"):
        side = images.get(side_name)
        if isinstance(side, dict):
            assert side.get("image") is None


def _assert_no_abs_paths(payload: dict, *paths: Path) -> None:
    serialized = json.dumps(payload, ensure_ascii=False)
    for path in paths:
        assert str(path) not in serialized
        assert str(path).replace("\\", "/") not in serialized


def test_versions_uninitialized_is_read_only_and_creates_nothing(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("h")
    with _running_server(tmp_path, monkeypatch) as (storage, base, run_temp):
        root = _make_project(storage)
        sentinel = _init_user_git(root)
        before = _fingerprint(root)

        status, body = _request(
            base, f"/api/editor/film/history/versions?project_id={PROJECT_ID}")
        assert status == 200, body
        assert body == {
            "ok": True, "project_id": PROJECT_ID,
            "status": "UNINITIALIZED", "versions": [],
        }
        assert not (root / ".video-director").exists()
        assert not (root / "plans").exists()
        assert _fingerprint(root) == before
        assert sentinel.read_bytes() == b"do-not-touch\n"

        status, missing = _request(base, "/api/editor/film/history/versions")
        assert status == 400 and missing["code"] == "PROJECT_ID_REQUIRED"


def test_versions_initialized_lists_saved_versions_read_only(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("h")
    with _running_server(tmp_path, monkeypatch) as (storage, base, run_temp):
        root = _make_project(storage, film_text=_film(fps=30))
        sentinel = _init_user_git(root)
        first = _save(label="v1")
        (root / "film.html").write_text(_film(fps=24), encoding="utf-8")
        fd.parse_film((root / "film.html").read_text(encoding="utf-8"))
        second = _save(label="v2")
        before = _fingerprint(root)

        status, body = _request(
            base, f"/api/editor/film/history/versions?project_id={PROJECT_ID}")
        assert status == 200, body
        assert body["ok"] is True and body["status"] == "READY"
        rows = {row["version_id"]: row for row in body["versions"]}
        assert set(rows) == {first["version_id"], second["version_id"]}
        assert rows[first["version_id"]]["label"] == "v1"
        assert rows[second["version_id"]]["label"] == "v2"
        assert rows[second["version_id"]]["is_head"] is True
        assert rows[first["version_id"]]["is_head"] is False
        assert rows[first["version_id"]]["closure_status"] == "COMPLETE"
        assert len(rows[first["version_id"]]["film_revision"]) > 0
        assert str(storage) not in json.dumps(body, ensure_ascii=False)
        assert str(root) not in json.dumps(body, ensure_ascii=False)

        assert _fingerprint(root) == before
        assert sentinel.read_bytes() == b"do-not-touch\n"


def test_versions_corrupt_history_fails_closed(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("h")
    with _running_server(tmp_path, monkeypatch) as (storage, base, run_temp):
        root = _make_project(storage)
        _save()
        (root / ".video-director" / "history" / "format.json").write_text(
            json.dumps({"format_version": 999}), encoding="utf-8")
        before = _fingerprint(root)

        status, body = _request(
            base, f"/api/editor/film/history/versions?project_id={PROJECT_ID}")
        assert status == 422, body
        assert body["ok"] is False
        assert body["code"] == read_service.HISTORY_READ_INVALID
        assert str(storage) not in json.dumps(body, ensure_ascii=False)
        assert _fingerprint(root) == before


def test_compare_input_validation_is_path_safe_and_side_effect_free(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("h")
    with _running_server(tmp_path, monkeypatch) as (storage, base, run_temp):
        root = _make_project(storage)
        before = _fingerprint(root)
        valid_a = "a" * 40
        valid_b = "b" * 40

        status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
            "project_id": PROJECT_ID, "version_a": valid_a, "version_b": valid_b,
        })
        assert status == 400 and body["code"] == "INVALID_COMPARE_REQUEST"

        for bad_versions in (
            ("abc", valid_b),
            ("A" * 40, valid_b),
            ("../" + "a" * 37, valid_b),
            (valid_a, "0" * 41),
            ("a" * 39, valid_b),
        ):
            status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
                "project_id": PROJECT_ID, "version_a": bad_versions[0],
                "version_b": bad_versions[1], "time": 0.5,
            })
            assert status == 422, (bad_versions, body)
            assert body["code"] == "INVALID_VERSION_ID"

        for bad_time in (-1.0, "0.5", True, None):
            status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
                "project_id": PROJECT_ID, "version_a": valid_a,
                "version_b": valid_b, "time": bad_time,
            })
            assert status == 422, (bad_time, body)
            assert body["code"] == "INVALID_COMPARE_TIME"
            assert body["ok"] is False

        status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
            "project_id": "../outside", "version_a": valid_a,
            "version_b": valid_b, "time": 0.5,
        })
        assert status == 400 and body["code"] == "INVALID_FILM_REQUEST"
        assert not (storage.parent / "outside").exists()
        assert _fingerprint(root) == before


def test_compare_uninitialized_and_unpinned_versions_fail_closed(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("h")
    with _running_server(tmp_path, monkeypatch) as (storage, base, run_temp):
        root = _make_project(storage)
        before = _fingerprint(root)

        status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
            "project_id": PROJECT_ID, "version_a": "a" * 40,
            "version_b": "b" * 40, "time": 0.5,
        })
        assert status == 409, body
        assert body["ok"] is False and body["code"] == "HISTORY_VERSION_UNREADABLE"
        assert not (root / ".video-director").exists()
        assert not (root / "plans").exists()
        assert _fingerprint(root) == before

        saved = _save()
        before_init = _fingerprint(root)
        status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
            "project_id": PROJECT_ID, "version_a": saved["version_id"],
            "version_b": "c" * 40, "time": 0.5,
        })
        assert status == 409, body
        assert body["code"] == "HISTORY_VERSION_UNREADABLE"
        assert body["ok"] is False
        assert str(storage) not in json.dumps(body, ensure_ascii=False)
        assert _fingerprint(root) == before_init

        # A well-formed but unknown 40-hex version stays fail-closed.
        status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
            "project_id": PROJECT_ID, "version_a": saved["version_id"],
            "version_b": "0" * 40, "time": 0.5,
        })
        assert status == 409, body
        assert body["ok"] is False and body["code"] == "HISTORY_VERSION_UNREADABLE"
        _assert_no_image_data(body)
        assert _fingerprint(root) == before_init


def test_compare_same_version_returns_ready_historical_images(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("h")
    with _running_server(tmp_path, monkeypatch) as (storage, base, run_temp):
        root = _make_project(storage, film_text=_film(fps=30), scene_color=A_COLOR)
        sentinel = _init_user_git(root)
        saved = _save()
        version = saved["version_id"]
        before = _fingerprint(root)

        status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
            "project_id": PROJECT_ID, "version_a": version,
            "version_b": version, "time": 0.5,
        })
        assert status == 200, body
        assert body["ok"] is True
        assert body["status"] == "COMPARABLE" and body["comparable"] is True
        assert body["reasons"] == []
        assert [pair["clip_id"] for pair in body["mapping"]] == ["scene-frame"]
        assert body["base"]["stage"] == {"width": 160, "height": 90}
        assert body["base"]["fps"] == 30
        assert body["base"]["duration"] == 2.0
        assert body["time_seconds"] == 0.5

        images = body["images"]
        assert images["schema"] == "video-director-history-ab-images/1"
        assert images["status"] == "READY" and images["code"] == "READY"
        assert images["time_seconds"] == 0.5
        for side_name in ("base", "target"):
            side = images[side_name]
            _assert_ready_side(side, version, 0.5)
            png_bytes = _decode_side_png(side)
            _assert_color(_center_pixel(png_bytes), A_COLOR)
        assert images["base"]["image"]["sha256"] == images["target"]["image"]["sha256"]
        assert images["base"]["image"]["data_url"] == images["target"]["image"]["data_url"]

        _assert_no_abs_paths(body, storage, root, run_temp)
        assert _fingerprint(root) == before
        assert sentinel.read_bytes() == b"do-not-touch\n"
        assert list(run_temp.iterdir()) == []


def test_compare_renders_historical_a_b_images_not_live(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("h")
    with _running_server(tmp_path, monkeypatch) as (storage, base, run_temp):
        root = _make_project(storage, scene_color=A_COLOR)
        sentinel = _init_user_git(root)
        version_a = _save(label="a")["version_id"]
        (root / "scenes" / "a.html").write_text(_scene(B_COLOR), encoding="utf-8")
        version_b = _save(label="b")["version_id"]

        # Live workspace is changed to a third scene without saving any version.
        (root / "scenes" / "a.html").write_text(_scene(C_COLOR), encoding="utf-8")
        (root / "scenes" / "live.html").write_text(_scene(D_COLOR), encoding="utf-8")
        (root / "film.html").write_text(
            _film("scenes/live.html", label="live"), encoding="utf-8")
        fd.parse_film((root / "film.html").read_text(encoding="utf-8"))
        live_before = (root / "film.html").read_bytes()
        live_revision = fd.read_project_film(PROJECT_ID)["rev"]
        live = film_render.capture_film_frame(PROJECT_ID, live_revision, 0.5)
        pixel_live = _center_pixel(live["png_bytes"])
        _assert_color(pixel_live, D_COLOR)
        before = _fingerprint(root)

        status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
            "project_id": PROJECT_ID, "version_a": version_a,
            "version_b": version_b, "time": 0.5,
        })
        assert status == 200, body
        assert body["ok"] is True
        assert body["status"] == "COMPARABLE" and body["comparable"] is True
        assert body["reasons"] == []
        images = body["images"]
        assert images["schema"] == "video-director-history-ab-images/1"
        assert images["status"] == "READY" and images["code"] == "READY"
        assert images["time_seconds"] == 0.5
        base_side, target_side = images["base"], images["target"]
        assert base_side["version_id"] == version_a
        assert target_side["version_id"] == version_b
        _assert_ready_side(base_side, version_a, 0.5)
        _assert_ready_side(target_side, version_b, 0.5)

        base_png = _decode_side_png(base_side)
        target_png = _decode_side_png(target_side)
        pixel_a = _center_pixel(base_png)
        pixel_b = _center_pixel(target_png)
        _assert_color(pixel_a, A_COLOR)
        _assert_color(pixel_b, B_COLOR)
        assert base_side["image"]["sha256"] != target_side["image"]["sha256"]
        assert pixel_a != pixel_live and pixel_b != pixel_live

        entries_a = _entries(PROJECT_ID, version_a)
        entries_b = _entries(PROJECT_ID, version_b)
        report_a = {item["src"]: item for item in base_side["resource_snapshot"]["resources"]}
        report_b = {item["src"]: item for item in target_side["resource_snapshot"]["resources"]}
        assert report_a["scenes/a.html"]["sha256"] == entries_a["scenes/a.html"]["sha256"]
        assert report_b["scenes/a.html"]["sha256"] == entries_b["scenes/a.html"]["sha256"]
        assert report_a["scenes/a.html"]["sha256"] != report_b["scenes/a.html"]["sha256"]
        assert report_a["scenes/a.html"]["sha256"] == _sha(_scene(A_COLOR).encode("utf-8"))
        assert report_b["scenes/a.html"]["sha256"] == _sha(_scene(B_COLOR).encode("utf-8"))
        assert report_a["scenes/a.html"]["sha256"] != _sha(_scene(C_COLOR).encode("utf-8"))
        assert report_a["film.html"]["sha256"] == entries_a["film.html"]["sha256"]
        assert report_b["film.html"]["sha256"] == entries_b["film.html"]["sha256"]

        _assert_no_abs_paths(body, storage, root, run_temp)
        assert (root / "film.html").read_bytes() == live_before
        assert _fingerprint(root) == before
        assert sentinel.read_bytes() == b"do-not-touch\n"
        assert list(run_temp.iterdir()) == []


def test_compare_missing_historical_cas_object_blocks_without_image(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("h")
    with _running_server(tmp_path, monkeypatch) as (storage, base, run_temp):
        root = _make_project(storage, scene_color=A_COLOR)
        version_a = _save(label="a")["version_id"]
        (root / "scenes" / "a.html").write_text(_scene(B_COLOR), encoding="utf-8")
        version_b = _save(label="b")["version_id"]

        entry = _entries(PROJECT_ID, version_a)["scenes/a.html"]
        cas_path = _cas_path(root, entry)
        assert cas_path.is_file()
        cas_path.unlink()
        before = _fingerprint(root)

        status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
            "project_id": PROJECT_ID, "version_a": version_a,
            "version_b": version_b, "time": 0.5,
        })
        assert status == 409, body
        assert body["ok"] is False
        assert body["code"] == "HISTORICAL_AB_RENDER_BLOCKED"
        assert body["error"]
        _assert_no_image_data(body)
        images = body["images"]
        assert images["schema"] == "video-director-history-ab-images/1"
        assert images["status"] == "BLOCKED"
        assert images["code"] == "HISTORICAL_AB_RENDER_BLOCKED"
        base_side = images["base"]
        assert base_side["version_id"] == version_a
        assert base_side["status"] == "BLOCKED"
        assert base_side["snapshot_code"] in {"MISSING_OBJECT", "CORRUPT_OBJECT"}
        assert base_side["error"]
        assert base_side["image"] is None
        target_side = images["target"]
        if target_side["status"] == "READY":
            assert target_side["image"] is None
            assert target_side["image_withheld"] is True
        else:
            assert target_side["status"] == "BLOCKED"
        _assert_no_abs_paths(body, storage, root, run_temp)
        assert _fingerprint(root) == before
        assert list(run_temp.iterdir()) == []


def test_compare_corrupt_historical_cas_object_blocks_without_image(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("h")
    with _running_server(tmp_path, monkeypatch) as (storage, base, run_temp):
        root = _make_project(storage, scene_color=A_COLOR)
        version_a = _save(label="a")["version_id"]
        (root / "scenes" / "a.html").write_text(_scene(B_COLOR), encoding="utf-8")
        version_b = _save(label="b")["version_id"]

        entry = _entries(PROJECT_ID, version_b)["scenes/a.html"]
        cas_path = _cas_path(root, entry)
        original = cas_path.read_bytes()
        cas_path.write_bytes(b"X" * len(original))
        before = _fingerprint(root)

        status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
            "project_id": PROJECT_ID, "version_a": version_a,
            "version_b": version_b, "time": 0.5,
        })
        assert status == 409, body
        assert body["ok"] is False
        assert body["code"] == "HISTORICAL_AB_RENDER_BLOCKED"
        _assert_no_image_data(body)
        images = body["images"]
        assert images["status"] == "BLOCKED"
        assert images["code"] == "HISTORICAL_AB_RENDER_BLOCKED"
        target_side = images["target"]
        assert target_side["version_id"] == version_b
        assert target_side["status"] == "BLOCKED"
        assert target_side["snapshot_code"] in {"CORRUPT_OBJECT", "MISSING_OBJECT"}
        assert target_side["image"] is None
        base_side = images["base"]
        if base_side["status"] == "READY":
            assert base_side["image"] is None
            assert base_side["image_withheld"] is True
        else:
            assert base_side["status"] == "BLOCKED"
        _assert_no_abs_paths(body, storage, root, run_temp)
        assert _fingerprint(root) == before
        assert list(run_temp.iterdir()) == []


def test_compare_time_beyond_historical_duration_returns_422_without_image(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("h")
    with _running_server(tmp_path, monkeypatch) as (storage, base, run_temp):
        root = _make_project(storage, scene_color=A_COLOR)
        version_a = _save(label="a")["version_id"]
        (root / "scenes" / "a.html").write_text(_scene(B_COLOR), encoding="utf-8")
        version_b = _save(label="b")["version_id"]
        before = _fingerprint(root)

        for out_of_range in (2.0, 10.0):
            status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
                "project_id": PROJECT_ID, "version_a": version_a,
                "version_b": version_b, "time": out_of_range,
            })
            assert status == 422, body
            assert body["ok"] is False
            assert body["code"] == "INVALID_COMPARE_TIME"
            assert body["error"]
            assert "TIME_OUT_OF_RANGE" in _codes(body)
            _assert_no_image_data(body)
            assert body["images"]["status"] == "BLOCKED"
            assert body["images"]["code"] == "INVALID_COMPARE_TIME"
            assert body["images"]["base"] is None and body["images"]["target"] is None
        assert _fingerprint(root) == before
        assert list(run_temp.iterdir()) == []


def test_compare_visual_only_difference_is_ready_with_real_images(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("h")
    with _running_server(tmp_path, monkeypatch) as (storage, base, run_temp):
        root = _make_project(storage, scene_color=A_COLOR)
        first = _save()["version_id"]
        (root / "scenes" / "a.html").write_text(_scene(B_COLOR), encoding="utf-8")
        second = _save()["version_id"]
        before = _fingerprint(root)

        status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
            "project_id": PROJECT_ID, "version_a": first,
            "version_b": second, "time": 0.5,
        })
        assert status == 200, body
        assert body["status"] == "COMPARABLE" and body["reasons"] == []
        assert body["images"]["status"] == "READY"
        assert body["images"]["base"]["version_id"] == first
        assert body["images"]["target"]["version_id"] == second
        _assert_color(_center_pixel(_decode_side_png(body["images"]["base"])), A_COLOR)
        _assert_color(_center_pixel(_decode_side_png(body["images"]["target"])), B_COLOR)
        assert _fingerprint(root) == before


def test_compare_incomparable_mapping_returns_not_applicable_without_rendering(
        tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("h")
    with _running_server(tmp_path, monkeypatch) as (storage, base, run_temp):
        root = _make_project(storage)
        first = _save()["version_id"]
        (root / "film.html").write_text(_film(at="0.2"), encoding="utf-8")
        fd.parse_film((root / "film.html").read_text(encoding="utf-8"))
        second = _save()["version_id"]
        before = _fingerprint(root)

        def _must_not_render(*args, **kwargs):
            raise AssertionError("NOT_COMPARABLE compare must not render")

        monkeypatch.setattr(history_render, "render_film_history_frame", _must_not_render)
        status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
            "project_id": PROJECT_ID, "version_a": first,
            "version_b": second, "time": 0.5,
        })
        assert status == 200, body
        assert body["ok"] is True
        assert body["status"] == "NOT_COMPARABLE"
        assert body["comparable"] is False
        assert "TIMING_CHANGED" in _codes(body)
        images = body["images"]
        assert images["schema"] == "video-director-history-ab-images/1"
        assert images["status"] == "NOT_APPLICABLE"
        assert images["code"] == "NOT_COMPARABLE"
        assert images["reason"]
        assert images["time_seconds"] == 0.5
        assert images["base"] is None and images["target"] is None
        _assert_no_image_data(body)
        assert _fingerprint(root) == before
        assert list(run_temp.iterdir()) == []


def test_compare_fps_and_stage_mismatch_are_not_comparable(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("h")
    with _running_server(tmp_path, monkeypatch) as (storage, base, run_temp):
        root = _make_project(storage, film_text=_film(fps=30))
        first = _save()["version_id"]
        (root / "film.html").write_text(_film(fps=24), encoding="utf-8")
        fd.parse_film((root / "film.html").read_text(encoding="utf-8"))
        second = _save()["version_id"]
        before = _fingerprint(root)

        status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
            "project_id": PROJECT_ID, "version_a": first,
            "version_b": second, "time": 0.5,
        })
        assert status == 200, body
        assert body["comparable"] is False
        assert "FPS_MISMATCH" in _codes(body)
        assert body["images"]["status"] == "NOT_APPLICABLE"
        assert body["images"]["code"] == "NOT_COMPARABLE"
        assert _fingerprint(root) == before

        (root / "film.html").write_text(
            _film(width=320, height=180, fps=24), encoding="utf-8")
        fd.parse_film((root / "film.html").read_text(encoding="utf-8"))
        third = _save()["version_id"]
        status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
            "project_id": PROJECT_ID, "version_a": second,
            "version_b": third, "time": 0.5,
        })
        assert status == 200, body
        assert body["comparable"] is False
        assert "STAGE_MISMATCH" in _codes(body)
        assert body["images"]["status"] == "NOT_APPLICABLE"
        assert body["images"]["code"] == "NOT_COMPARABLE"


def test_compare_corrupt_history_cas_fails_closed_without_side_effects(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("h")
    with _running_server(tmp_path, monkeypatch) as (storage, base, run_temp):
        root = _make_project(storage)
        saved = _save()
        version = saved["version_id"]
        manifest = read_service.read_manifest(PROJECT_ID, version)
        entry = next(item for item in manifest["entries"] if item["ref"] == "film.html")
        cas_base = root / ".video-director" / "history" / "objects"
        if entry["kind"] == "media":
            cas_base = cas_base / "media"
        cas_path = cas_base / entry["cas"]
        cas_path.write_bytes(b"corrupt-history-object")
        before = _fingerprint(root)

        status, body = _request(base, "/api/editor/film/history/compare", method="POST", payload={
            "project_id": PROJECT_ID, "version_a": version,
            "version_b": version, "time": 0.5,
        })
        assert status == 409, body
        assert body["ok"] is False
        assert body["code"] == "HISTORY_VERSION_UNREADABLE"
        _assert_no_image_data(body)
        serialized = json.dumps(body, ensure_ascii=False)
        assert str(storage) not in serialized
        assert str(root) not in serialized
        assert _fingerprint(root) == before
