"""HTTP API tests for atomic annotated review-item capture (Screening backend).

The geometry-annotation route must call the existing ``capture_film_frame``
Chromium path, persist the content-addressed screenshot and the review item in
one locked transaction, report resource snapshots, and leave no filesystem
side effects on rejected requests.  Comment/question items keep the existing
no-screenshot path.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from PIL import Image

from video_director import config
from video_director import film_document as fd
from video_director import project_history as history
from video_director import project_review_state as review_state
from video_director import renderer
from webui import server as web_server

PROJECT_ID = "p1"

FILM_CAPTURE = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style></head>
<body><section id="video-track" data-label="video">
<video id="v1" src="media/a.webm#t=0,2" at="0"
 style="left:0px;top:0px;width:160px;height:90px"></video>
</section><section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,2" at="2"
 style="left:0px;top:0px;width:160px;height:90px">
</section></body></html>'''

FILM_IMAGE = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style></head>
<body><section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,4" at="0"
 style="left:0px;top:0px;width:160px;height:90px">
</section></body></html>'''


def _request(base_url: str, path: str, *, method: str = "GET", payload: dict | None = None):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request = Request(
        base_url + path,
        data=body,
        headers={"Content-Type": "application/json"} if body is not None else {},
        method=method,
    )
    try:
        with urlopen(request, timeout=90) as response:
            raw = response.read()
            return response.status, json.loads(raw.decode("utf-8")) if raw else {}
    except HTTPError as response:
        raw = response.read()
        return response.code, json.loads(raw.decode("utf-8")) if raw else {}


@contextmanager
def _running_server(tmp_path, monkeypatch):
    root = tmp_path / "composer"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(root))
    monkeypatch.setattr(web_server, "STORAGE", root.parent)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield root, f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def _make_project(root: Path, pid: str = PROJECT_ID, *, film: str | None = FILM_CAPTURE) -> Path:
    project = root / pid
    project.mkdir(parents=True, exist_ok=True)
    if film is not None:
        (project / "film.html").write_text(film, encoding="utf-8")
    (project / "img").mkdir(exist_ok=True)
    Image.new("RGB", (160, 90), (200, 40, 40)).save(project / "img" / "p.png")
    return project


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _ffmpeg_or_skip() -> str:
    exe = renderer._ffmpeg()
    if not (Path(exe).is_file() or shutil.which(exe)):
        pytest.skip("FFmpeg is unavailable in this environment")
    return exe


def _write_video_fixture(project: Path) -> None:
    ffmpeg = _ffmpeg_or_skip()
    media = project / "media" / "a.webm"
    media.parent.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(
        [
            ffmpeg, "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc=size=160x90:rate=10:duration=2",
            "-an", "-c:v", "libvpx", "-deadline", "realtime", "-cpu-used", "8",
            "-b:v", "200k", str(media),
        ],
        capture_output=True, text=True, timeout=120, check=False,
    )
    if completed.returncode != 0 or not media.is_file():
        pytest.skip("FFmpeg could not generate the video fixture: "
                    + (completed.stderr or "")[-400:])


def _fs_snapshot(root: Path) -> list[tuple[str, str, int]]:
    if not root.exists():
        return []
    out: list[tuple[str, str, int]] = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        try:
            info = path.lstat()
        except OSError:
            continue
        kind = "dir" if path.is_dir() else "file"
        out.append((rel, kind, info.st_size if kind == "file" else 0))
    return out


def _make_directory_link(link: Path, target: Path) -> bool:
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True, check=False,
        )
        return result.returncode == 0
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except OSError:
        return False


def _png_bytes(color=(30, 120, 200)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 18), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _fake_capture_factory(png_bytes: bytes):
    digest = _sha(png_bytes)

    def capture(project_id, expected_revision, time, *, clip_id=None):
        return {
            "ok": True,
            "project_id": project_id,
            "revision": expected_revision,
            "time": time,
            "duration": 4.0,
            "png_bytes": png_bytes,
            "sha256": digest,
            "resource_snapshot": {"resource_count": 0, "resources": []},
            "active_clip_id": clip_id or "i1",
            "active_clip_kind": "img",
            "active_clip_title": None,
            "active_clips": [],
            "sample_times": [time],
            "determinism_status": "PASS",
        }
    return capture


def test_review_item_captures_real_chromium_frame_and_persists_atomically(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("r")
    pytest.importorskip("playwright.sync_api")
    with _running_server(tmp_path, monkeypatch) as (root, base):
        project = _make_project(root)
        _write_video_fixture(project)
        state = fd.read_project_film(PROJECT_ID)
        revision = state["rev"]
        film_before = (project / "film.html").read_bytes()

        status, body = _request(base, "/api/editor/film/review-item", method="POST", payload={
            "project_id": PROJECT_ID,
            "expected_revision": revision,
            "item": {
                "id": "rv-1",
                "type": "annotation",
                "film_revision": revision,
                "clip_id": "v1",
                "time": 1.0,
                "geometry": {"kind": "point", "x": 0.5, "y": 0.5},
            },
        })
        assert status == 200, body
        assert body["ok"] is True and body["revision"] == revision
        saved = body["item"]
        assert saved["film_revision"] == revision
        assert saved["clip_id"] == "v1"
        assert saved["time"] == 1.0
        assert saved["geometry"] == {"kind": "point", "x": 0.5, "y": 0.5}
        screenshot = saved["screenshot"]
        assert screenshot["path"] == f"screenshots/{screenshot['sha256']}.png"
        shot_path = project / review_state.REVIEWS_REL / screenshot["path"]
        png_bytes = shot_path.read_bytes()
        assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        assert _sha(png_bytes) == screenshot["sha256"]
        with Image.open(io.BytesIO(png_bytes)) as image:
            assert image.size == (160, 90)

        snapshot = saved["resource_snapshot"]
        resources = {entry["src"]: entry for entry in snapshot["resources"]}
        assert "media/a.webm" in resources
        assert resources["media/a.webm"]["sha256"] == _sha((project / "media" / "a.webm").read_bytes())
        assert len(resources["media/a.webm"]["sha256"]) == 64

        # FilmDocument stays authoritative and never embeds PNG binary.
        assert (project / "film.html").read_bytes() == film_before
        assert b"\x89PNG" not in film_before
        assert b"base64" not in film_before

        status, snapshot_body = _request(
            base, f"/api/editor/film/review-state?project_id={PROJECT_ID}")
        assert status == 200
        assert snapshot_body["revision"] == revision
        assert snapshot_body["state"]["items"][0]["screenshot"] == screenshot

        # Project History save/restore preserves the committed screenshot bytes.
        store = history.ProjectVersionStore(PROJECT_ID)
        version = store.save()
        ref = f"{review_state.REVIEWS_REL}/{screenshot['path']}"
        assert ref in {entry["ref"] for entry in version["entries"]}
        assert version["closure_status"] == "COMPLETE"
        shot_path.write_bytes(b"tampered-after-save")
        restored = store.restore(version["version_id"])
        assert restored["restore_status"] == "COMPLETE"
        assert shot_path.read_bytes() == png_bytes
        assert _sha(shot_path.read_bytes()) == screenshot["sha256"]
        assert (project / "film.html").read_bytes() == film_before


def test_review_item_http_reuses_identical_screenshot_without_rewriting(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("r")
    from video_director import film_render

    with _running_server(tmp_path, monkeypatch) as (root, base):
        project = _make_project(root, film=FILM_IMAGE)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        png = _png_bytes()
        fake = _fake_capture_factory(png)
        monkeypatch.setattr(film_render, "capture_film_frame", fake)
        status, first = _request(base, "/api/editor/film/review-item", method="POST", payload={
            "project_id": PROJECT_ID,
            "expected_revision": revision,
            "item": {
                "id": "rv-a", "type": "annotation", "film_revision": revision,
                "clip_id": "i1", "time": 1.0,
                "geometry": {"kind": "point", "x": 0.25, "y": 0.75},
            },
        })
        assert status == 200, first
        shot_path = project / review_state.REVIEWS_REL / first["item"]["screenshot"]["path"]
        stat_before = shot_path.stat()
        status, second = _request(base, "/api/editor/film/review-item", method="POST", payload={
            "project_id": PROJECT_ID,
            "expected_revision": revision,
            "item": {
                "id": "rv-b", "type": "annotation", "film_revision": revision,
                "clip_id": "i1", "time": 1.0,
                "geometry": {"kind": "rect", "x": 0.1, "y": 0.1, "width": 0.2, "height": 0.2},
            },
        })
        assert status == 200, second
        assert second["item"]["screenshot"] == first["item"]["screenshot"]
        assert len(second["items"]) == 2
        assert shot_path.read_bytes() == png
        assert shot_path.stat().st_mtime_ns == stat_before.st_mtime_ns
        assert shot_path.stat().st_ino == stat_before.st_ino


def test_review_item_comment_and_question_keep_no_screenshot_path(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("r")
    with _running_server(tmp_path, monkeypatch) as (root, base):
        project = _make_project(root, film=FILM_IMAGE)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        film_before = (project / "film.html").read_bytes()

        status, body = _request(base, "/api/editor/film/review-item", method="POST", payload={
            "project_id": PROJECT_ID,
            "expected_revision": revision,
            "item": {
                "id": "comment-1",
                "type": "comment",
                "film_revision": revision,
                "time": 1.0,
                "text": "检查这个镜头",
            },
        })
        assert status == 200, body
        saved = body["item"]
        assert saved["type"] == "comment"
        assert "screenshot" not in saved
        assert "resource_snapshot" not in saved
        assert not (project / review_state.REVIEWS_REL / "screenshots").exists()

        # The pre-existing /review-state route still accepts questions.
        status, legacy = _request(base, "/api/editor/film/review-state", method="POST", payload={
            "project_id": PROJECT_ID,
            "expected_revision": revision,
            "item": {
                "id": "question-1",
                "type": "question",
                "film_revision": revision,
                "time": 2.0,
                "text": "这里的字幕是否越界？",
            },
        })
        assert status == 200, legacy
        assert "screenshot" not in legacy["items"][-1]
        assert (project / "film.html").read_bytes() == film_before


def test_review_item_rejections_leave_no_side_effects(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("r")
    with _running_server(tmp_path, monkeypatch) as (root, base):
        project = _make_project(root)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        film_before = (project / "film.html").read_bytes()
        before_project = _fs_snapshot(project)
        before_root = _fs_snapshot(root)

        geometry = {"kind": "point", "x": 0.5, "y": 0.5}
        cases = [
            ({"project_id": PROJECT_ID, "expected_revision": "0" * 40,
              "item": {"id": "stale", "type": "annotation", "film_revision": "0" * 40,
                       "clip_id": "v1", "time": 1.0, "geometry": geometry}},
             409, "REVISION_CONFLICT"),
            ({"project_id": PROJECT_ID, "expected_revision": revision,
              "item": {"id": "mismatch", "type": "annotation", "film_revision": "0" * 40,
                       "clip_id": "v1", "time": 1.0, "geometry": geometry}},
             422, "ITEM_REVISION_MISMATCH"),
            ({"project_id": PROJECT_ID, "expected_revision": revision,
              "item": {"id": "neg-time", "type": "annotation", "film_revision": revision,
                       "clip_id": "v1", "time": -1.0, "geometry": geometry}},
             422, "INVALID_REVIEW_STATE"),
            ({"project_id": PROJECT_ID, "expected_revision": revision,
              "item": {"id": "far-time", "type": "annotation", "film_revision": revision,
                       "clip_id": "v1", "time": 99.0, "geometry": geometry}},
             422, "INVALID_CAPTURE_TIME"),
            ({"project_id": PROJECT_ID, "expected_revision": revision,
              "item": {"id": "inactive", "type": "annotation", "film_revision": revision,
                       "clip_id": "v1", "time": 2.5, "geometry": geometry}},
             422, "CLIP_NOT_ACTIVE"),
            ({"project_id": PROJECT_ID, "expected_revision": revision,
              "item": {"id": "missing-clip", "type": "annotation", "film_revision": revision,
                       "clip_id": "nope", "time": 1.0, "geometry": geometry}},
             422, "CLIP_NOT_FOUND"),
            ({"project_id": PROJECT_ID, "expected_revision": revision,
              "item": {"id": "bad-geometry", "type": "annotation", "film_revision": revision,
                       "clip_id": "v1", "time": 1.0, "geometry": {"kind": "rect", "x": 2}}},
             422, "INVALID_REVIEW_STATE"),
            ({"project_id": PROJECT_ID, "expected_revision": revision,
              "item": {"id": "bad-id", "type": "annotation", "film_revision": revision,
                       "clip_id": "v1", "time": 1.0, "geometry": geometry, "unknown": 1}},
             422, "INVALID_REVIEW_STATE"),
            ({"project_id": PROJECT_ID, "item": {}},
             400, "INVALID_REVIEW_REQUEST"),
        ]
        for payload, expected_status, expected_code in cases:
            status, body = _request(
                base, "/api/editor/film/review-item", method="POST", payload=payload)
            assert status == expected_status, (payload, status, body)
            assert body["ok"] is False
            assert body["code"] == expected_code, (payload, body)
            assert _fs_snapshot(project) == before_project
            assert _fs_snapshot(root) == before_root
            assert not (project / ".video-director").exists()
            assert not (project / "plans").exists()
            assert (project / "film.html").read_bytes() == film_before

        # Uninitialized project: no film.html -> no review or screenshot files.
        empty = _make_project(root, pid="uninitialized-project", film=None)
        before_empty = _fs_snapshot(empty)
        status, body = _request(base, "/api/editor/film/review-item", method="POST", payload={
            "project_id": "uninitialized-project",
            "expected_revision": "0" * 40,
            "item": {
                "id": "uninit", "type": "annotation", "film_revision": "0" * 40,
                "time": 0.5, "geometry": geometry,
            },
        })
        assert status == 409, body
        assert body["code"] == "FILM_NOT_INITIALIZED"
        assert _fs_snapshot(empty) == before_empty


def test_review_item_rejects_project_root_junction(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("r")
    with _running_server(tmp_path, monkeypatch) as (root, base):
        project = _make_project(root, pid="target")
        revision = fd.read_project_film("target")["rev"]
        alias = root / "alias"
        if not _make_directory_link(alias, project):
            pytest.skip("directory links are unavailable on this runner")
        before_project = _fs_snapshot(project)

        status, body = _request(base, "/api/editor/film/review-item", method="POST", payload={
            "project_id": "alias",
            "expected_revision": revision,
            "item": {
                "id": "alias-item", "type": "annotation", "film_revision": revision,
                "clip_id": "v1", "time": 1.0,
                "geometry": {"kind": "point", "x": 0.5, "y": 0.5},
            },
        })
        assert status == 409, body
        assert body["code"] == "REVIEW_PATH_UNSAFE"
        assert _fs_snapshot(project) == before_project
        assert not (project / ".video-director").exists()


def test_item_write_failure_rolls_back_only_new_unreferenced_screenshot(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("r")
    root = tmp_path / "composer"
    root.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(root))
    project = _make_project(root, film=FILM_IMAGE)
    revision = fd.read_project_film(PROJECT_ID)["rev"]
    png = _png_bytes()
    record = {"path": f"screenshots/{_sha(png)}.png", "sha256": _sha(png)}
    shot_path = project / review_state.REVIEWS_REL / record["path"]
    item = {
        "id": "rollback-1",
        "type": "annotation",
        "film_revision": revision,
        "clip_id": "i1",
        "time": 1.0,
        "geometry": {"kind": "point", "x": 0.5, "y": 0.5},
    }

    # Failure after screenshot persistence must remove the newly created,
    # unreferenced screenshot file.
    original_write = review_state._write_review_state_locked

    def fail_write(*_args, **_kwargs):
        raise RuntimeError("simulated review-state write failure")

    monkeypatch.setattr(review_state, "_write_review_state_locked", fail_write)
    with pytest.raises(RuntimeError):
        review_state.create_review_item_for_revision(
            PROJECT_ID, revision, item, capture_frame=_fake_capture_factory(png))
    assert not shot_path.exists()
    assert not (project / review_state.REVIEWS_REL / review_state.REVIEW_STATE_NAME).exists()

    # A successful item persists; a later failing write reusing identical
    # content-addressed bytes must never delete the pre-existing screenshot.
    monkeypatch.setattr(review_state, "_write_review_state_locked", original_write)
    created = review_state.create_review_item_for_revision(
        PROJECT_ID, revision, item, capture_frame=_fake_capture_factory(png))
    assert created["item"]["screenshot"] == record
    assert shot_path.read_bytes() == png

    monkeypatch.setattr(review_state, "_write_review_state_locked", fail_write)
    second = dict(item, id="rollback-2")
    with pytest.raises(RuntimeError):
        review_state.create_review_item_for_revision(
            PROJECT_ID, revision, second, capture_frame=_fake_capture_factory(png))
    assert shot_path.read_bytes() == png
    assert _sha(shot_path.read_bytes()) == record["sha256"]
    retained = review_state.read_review_state(PROJECT_ID)["items"]
    assert [entry["id"] for entry in retained] == ["rollback-1"]


def test_existing_corrupt_content_addressed_screenshot_is_not_overwritten_or_deleted(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("r")
    root = tmp_path / "composer"
    root.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(root))
    project = _make_project(root, film=FILM_IMAGE)
    revision = fd.read_project_film(PROJECT_ID)["rev"]
    png = _png_bytes()
    digest = _sha(png)
    shot_dir = project / review_state.REVIEWS_REL / "screenshots"
    shot_dir.mkdir(parents=True)
    shot_path = shot_dir / f"{digest}.png"
    shot_path.write_bytes(b"PRE-EXISTING-TAMPERED-CONTENT")

    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.create_review_item_for_revision(
            PROJECT_ID, revision,
            {
                "id": "tamper", "type": "annotation", "film_revision": revision,
                "clip_id": "i1", "time": 1.0,
                "geometry": {"kind": "point", "x": 0.5, "y": 0.5},
            },
            capture_frame=_fake_capture_factory(png),
        )
    assert raised.value.code == "INVALID_REVIEW_STATE"
    assert shot_path.read_bytes() == b"PRE-EXISTING-TAMPERED-CONTENT"
    assert not (project / review_state.REVIEWS_REL / review_state.REVIEW_STATE_NAME).exists()
