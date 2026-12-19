"""Server-side source-range contract for Studio Source Monitor inserts."""
from __future__ import annotations

import base64
import importlib
import json
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from video_director import film_document as fd

PROJECT_ID = "film-source-range-api"
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)

SAMPLE = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=640,height=360"><meta name="film-fps" content="30"></head>
<body>
<section id="video-main" data-label="主画面">
<video id="video-before" src="../assets/a.webm#t=0,2" at="0"></video>
</section>
<section id="video-locked" data-label="锁定画面" data-kind="video" locked>
<video id="video-locked-clip" src="../assets/a.webm#t=0,1" at="0"></video>
</section>
<section id="audio-bed" data-label="BGM" data-kind="audio">
<audio id="audio-before" src="../assets/music.wav#t=0,2" at="0"></audio>
</section>
</body></html>'''


def _resolve_ffmpeg() -> tuple[str, str]:
    from video_director import prober

    candidates = []
    ffmpeg = prober._resolve_ffmpeg()
    if ffmpeg:
        candidates.append(Path(ffmpeg))
    which = shutil.which("ffmpeg")
    if which:
        candidates.append(Path(which))
    candidates.extend(
        Path("D:/autocut/tools/ffmpeg-btbn").glob("*/bin/ffmpeg.exe")
    )
    for candidate in candidates:
        if candidate.is_file():
            probe = candidate.with_name("ffprobe.exe")
            return str(candidate), str(probe if probe.is_file() else candidate)
    raise RuntimeError("ffmpeg is required for the real-media source-range check")


@pytest.fixture()
def source_env(tmp_path, monkeypatch):
    ffmpeg, ffprobe = _resolve_ffmpeg()
    monkeypatch.setenv("IMAGEIO_FFMPEG_EXE", ffmpeg)
    monkeypatch.setenv("FFPROBE_EXE", ffprobe)
    storage_root = tmp_path / "storage"
    project_root = storage_root / PROJECT_ID
    assets = project_root / "assets"
    assets.mkdir(parents=True)
    subprocess.run(
        [ffmpeg, "-y", "-f", "lavfi", "-i", "testsrc=size=64x64:rate=10:duration=2",
         "-c:v", "libvpx", "-b:v", "200k", str(assets / "source.webm")],
        check=True, capture_output=True, timeout=120,
    )
    (assets / "still.png").write_bytes(PNG_1PX)
    (assets / "music.wav").write_bytes(b"RIFF")
    (project_root / fd.FILM_NAME).write_text(SAMPLE, encoding="utf-8")
    (assets / "manifest.json").write_text(json.dumps([
        {"id": "source-video", "type": "video", "file": "assets/source.webm",
         "duration": 2.0, "description": "源视频"},
        {"id": "source-image", "type": "image", "file": "assets/still.png",
         "description": "源图片"},
        {"id": "source-audio", "type": "audio", "file": "assets/music.wav",
         "duration": 2.0, "description": "源音频"},
    ]), encoding="utf-8")
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage_root))
    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage_root
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {
            "server": server,
            "port": server.server_port,
            "storage_root": storage_root,
            "film_path": project_root / fd.FILM_NAME,
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _request(env, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{env['port']}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _state():
    return fd.read_project_film(PROJECT_ID)


def _insert(env, base: str, **overrides) -> tuple[int, dict]:
    payload = {
        "project_id": PROJECT_ID,
        "base": base,
        "asset_id": "source-video",
        "placement_mode": "ripple",
        "track_id": "video-main",
        "at": 0,
        "source_in": 0.5,
        "source_out": 1.5,
    }
    payload.update(overrides)
    return _request(env, "POST", "/api/editor/film/insert-asset", payload)


def _inserted_clip(response: dict) -> dict:
    clips = [clip for track in response["tracks"] for clip in track["clips"]]
    return next(clip for clip in clips if clip["id"] == response["inserted_clip_id"])


def test_asset_info_reports_server_media_duration(source_env):
    status, body = _request(
        source_env, "GET",
        f"/api/editor/film/asset-info?project_id={PROJECT_ID}&asset_id=source-video",
    )
    assert status == 200, body
    assert body["kind"] == "video"
    assert body["duration"] == pytest.approx(2.0, abs=0.06)
    assert body["url"].startswith("/api/editor/film/media?")
    assert body["src"] == "assets/source.webm"


def test_valid_video_source_range_writes_one_revision_and_one_undo(source_env):
    initial = _state()
    initial_bytes = source_env["film_path"].read_bytes()
    status, body = _insert(source_env, initial["rev"])
    assert status == 200, body
    clip = _inserted_clip(body)
    assert clip["tag"] == "video"
    assert clip["attrs"]["src"].endswith("#t=0.5,1.5")
    assert fd.clip_duration(clip) == pytest.approx(1.0)
    assert body["rev"] != initial["rev"]
    assert _state()["rev"] == body["rev"]

    undo_status, undo_body = _request(
        source_env, "POST", "/api/editor/film/undo",
        {"project_id": PROJECT_ID, "base": body["rev"]},
    )
    assert undo_status == 200, undo_body
    assert source_env["film_path"].read_bytes() == initial_bytes
    restored = _state()
    assert restored["rev"] == initial["rev"]


def test_source_range_snaps_to_film_fps(source_env):
    status, body = _insert(
        source_env, _state()["rev"], source_in=0.51, source_out=1.51,
    )
    assert status == 200, body
    clip = _inserted_clip(body)
    assert clip["attrs"]["src"].endswith("#t=0.5,1.5")


def test_untrusted_browser_duration_is_ignored(source_env):
    status, body = _insert(
        source_env, _state()["rev"], duration=9999, still_duration=9999,
        source_in=0.5, source_out=1.5,
    )
    assert status == 200, body
    clip = _inserted_clip(body)
    assert fd.clip_duration(clip) == pytest.approx(1.0)
    assert clip["attrs"]["src"].endswith("#t=0.5,1.5")

    # A claimed long duration cannot widen the real 2s asset.
    status, body = _insert(
        source_env, _state()["rev"], duration=9999, source_out=2.5,
    )
    assert status == 422, body
    assert body["code"] == "SOURCE_RANGE_OUT_OF_BOUNDS"


def test_out_of_duration_in_ge_out_and_negative_ranges_fail_closed(source_env):
    initial = _state()
    initial_bytes = source_env["film_path"].read_bytes()
    for overrides, code in [
        ({"source_out": 3.0}, "SOURCE_RANGE_OUT_OF_BOUNDS"),
        ({"source_in": 1.5, "source_out": 1.0}, "INVALID_SOURCE_RANGE"),
        ({"source_in": -0.5, "source_out": 1.0}, "INVALID_NUMBER"),
    ]:
        status, body = _insert(source_env, initial["rev"], **overrides)
        assert status in {400, 422}, (overrides, status, body)
        assert body["code"] == code, (overrides, body)
        assert _state()["rev"] == initial["rev"]
        assert source_env["film_path"].read_bytes() == initial_bytes


def test_stale_base_and_locked_target_write_nothing(source_env):
    initial = _state()
    initial_bytes = source_env["film_path"].read_bytes()

    status, body = _insert(source_env, "stale-revision")
    assert status == 409, body
    assert body["code"] == "REVISION_CONFLICT"

    status, body = _insert(source_env, initial["rev"], track_id="video-locked")
    assert status == 409, body
    assert body["code"] == "TRACK_LOCKED"

    status, body = _insert(source_env, initial["rev"], track_id="missing-track")
    assert status == 422, body
    assert body["code"] == "TRACK_NOT_FOUND"

    assert _state()["rev"] == initial["rev"]
    assert source_env["film_path"].read_bytes() == initial_bytes


def test_image_source_rules_use_still_duration(source_env):
    status, body = _insert(
        source_env, _state()["rev"], asset_id="source-image",
        still_duration=3.0, source_in=0, source_out=3.0,
    )
    assert status == 200, body
    clip = _inserted_clip(body)
    assert clip["tag"] == "img"
    assert clip["attrs"]["src"].endswith("#t=0,3")
    assert fd.clip_duration(clip) == pytest.approx(3.0)

    base = _state()["rev"]
    for overrides, code in [
        ({"source_in": 1.0, "source_out": 3.0}, "INVALID_SOURCE_RANGE"),
        ({"source_in": 0, "source_out": 2.0, "still_duration": 3.0}, "INVALID_SOURCE_RANGE"),
    ]:
        status, body = _insert(
            source_env, base, asset_id="source-image", **overrides,
        )
        assert status == 422, (overrides, status, body)
        assert body["code"] == code


def test_locked_clip_and_wrong_track_kind_write_nothing(source_env):
    locked = fd.edit_project_film(
        PROJECT_ID, _state()["rev"],
        [{"op": "clip_lock", "clip": "video-before", "locked": True}],
        require_base=True, source="studio",
    )
    assert locked["ops"]
    locked_rev = _state()["rev"]
    locked_bytes = source_env["film_path"].read_bytes()

    status, body = _insert(source_env, locked_rev)
    assert status == 409, body
    assert body["code"] == "CLIP_LOCKED"
    assert _state()["rev"] == locked_rev
    assert source_env["film_path"].read_bytes() == locked_bytes

    status, body = _insert(source_env, locked_rev, track_id="audio-bed")
    assert status == 422, body
    assert body["code"] == "INSERT_TRACK_KIND_MISMATCH"
    assert _state()["rev"] == locked_rev
    assert source_env["film_path"].read_bytes() == locked_bytes


def test_audio_source_range_is_rejected(source_env):
    status, body = _request(
        source_env, "GET",
        f"/api/editor/film/asset-info?project_id={PROJECT_ID}&asset_id=source-audio",
    )
    assert status == 422, body
    assert body["code"] == "ASSET_TYPE_UNSUPPORTED"
    status, body = _insert(
        source_env, _state()["rev"], asset_id="source-audio",
        source_in=0, source_out=1,
    )
    assert status == 422, body
    assert body["code"] == "ASSET_TYPE_UNSUPPORTED"
