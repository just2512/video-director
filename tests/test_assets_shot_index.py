"""P0 project-manifest ingress tests for local FFmpeg shot indexing."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from video_director import assets, config, shot_index


@pytest.fixture
def media_files(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "composer_storage_root", lambda: tmp_path / "composer")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        from video_director.prober import _resolve_ffmpeg
        ffmpeg = _resolve_ffmpeg()
    if not ffmpeg or not Path(ffmpeg).is_file():
        pytest.skip("FFmpeg is not available on this runner")

    video = tmp_path / "project-upload.mp4"
    image = tmp_path / "project-still.png"
    subprocess.run(
        [
            ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i",
            "testsrc=duration=2:size=320x240:rate=10",
            "-pix_fmt", "yuv420p", str(video),
        ],
        check=True, capture_output=True,
    )
    subprocess.run(
        [
            ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i",
            "color=c=red:s=320x240:d=0.04", "-frames:v", "1", str(image),
        ],
        check=True, capture_output=True,
    )
    return video, image


def test_build_manifest_indexes_project_video_and_persists_compact_state(media_files):
    video, _image = media_files

    manifest, order = assets.build_manifest([str(video)], [])

    assert order == ["project-upload"]
    asset = manifest["project-upload"]
    state = asset.shot_index
    assert state["status"] == "READY"
    assert state["shot_count"] >= 1
    assert len(state["asset_sha256"]) == 64

    cache_root = (
        config.composer_storage_root()
        / "assets"
        / "shot-index"
        / state["cache_key"]
    )
    index_path = cache_root / "index.json"
    assert index_path.is_file()
    payload = json.loads(index_path.read_text(encoding="utf-8"))
    assert payload["asset_sha256"] == state["asset_sha256"]
    assert len(payload["shots"]) == state["shot_count"]
    assert all(
        (cache_root / "frames" / item["keyframe_file"]).is_file()
        for item in payload["shots"]
    )

    serialized = json.loads(asset.model_dump_json())
    saved_state = serialized["shot_index"]
    assert saved_state == state
    assert "keyframe_path" not in saved_state
    assert all(
        not isinstance(value, str) or not Path(value).is_absolute()
        for value in saved_state.values()
    )

    cached = shot_index.build_shot_index(
        str(video), config.composer_storage_root() / "assets"
    )
    assert cached.cache_hit is True
    assert cached.cache_key == state["cache_key"]


def test_build_manifest_keeps_project_video_when_local_index_is_missing(media_files, monkeypatch):
    video, _image = media_files

    def fail_index(*_args, **_kwargs):
        raise shot_index.ShotIndexError("FFMPEG_UNAVAILABLE", "test unavailable")

    monkeypatch.setattr(shot_index, "build_shot_index", fail_index)
    manifest, order = assets.build_manifest([str(video)], [])

    assert order == ["project-upload"]
    assert manifest["project-upload"].file == str(video)
    assert manifest["project-upload"].shot_index["status"] == "MISSING"
    assert manifest["project-upload"].shot_index["error_code"] == "FFMPEG_UNAVAILABLE"


def test_build_manifest_does_not_index_project_images(media_files, monkeypatch):
    _video, image = media_files

    def fail_index(*_args, **_kwargs):
        raise AssertionError("image must not enter the video shot index")

    monkeypatch.setattr(shot_index, "build_shot_index", fail_index)
    manifest, order = assets.build_manifest([], [str(image)])

    assert order == ["project-still"]
    assert manifest["project-still"].type == "image"
    assert manifest["project-still"].shot_index is None

def test_build_manifest_keeps_project_video_when_cache_root_is_rejected(media_files, monkeypatch):
    video, _image = media_files
    from video_director import asset_catalog

    def reject_root():
        raise asset_catalog.AssetLibraryError(
            "ASSET_PATH_INVALID", "test cache root rejected"
        )

    monkeypatch.setattr(asset_catalog, "library_root", reject_root)
    manifest, order = assets.build_manifest([str(video)], [])

    assert order == ["project-upload"]
    assert manifest["project-upload"].shot_index["status"] == "MISSING"
    assert manifest["project-upload"].shot_index["error_code"] == "ASSET_PATH_INVALID"
