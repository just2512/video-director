"""Direct FrameVision entry must reject missing configuration before media I/O."""

import urllib.request

import pytest

from video_director import model_config, vision
from video_director.models import AssetRef


def test_direct_frame_vision_entry_rejects_missing_config_before_probe_or_network(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(tmp_path / "isolated-storage"))
    for name in (
        "COMPOSER_VISION_API_KEY",
        "COMPOSER_VISION_BASE_URL",
        "COMPOSER_VISION_MODEL",
        "VD_VISION_API_KEY",
        "VD_VISION_BASE_URL",
        "VD_VISION_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(model_config, "_cache", None)

    media_io_attempts = []

    def reject_media_or_network(*args, **kwargs):
        media_io_attempts.append((args, kwargs))
        raise AssertionError("unconfigured FrameVision must not probe media or access network")

    monkeypatch.setattr(vision, "extract_frames", reject_media_or_network)
    monkeypatch.setattr(urllib.request, "urlopen", reject_media_or_network)

    provider = vision.FrameVisionProvider()
    assert provider.available() is False

    asset = AssetRef(
        id="offline-framevision",
        type="video",
        file=str(tmp_path / "missing-source.mp4"),
        duration=8.0,
        keywords=["咖啡特写"],
    )

    with pytest.raises(vision.VisionError, match=r"\[PROVIDER_MISSING\]"):
        provider.analyze(asset, tmp_path / "frames")

    assert media_io_attempts == []
    assert not (tmp_path / "frames").exists()
