"""Path-safety regressions for Asset Library thumbnail publication."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from video_director import asset_catalog


@pytest.fixture
def isolated_library(monkeypatch, tmp_path):
    storage = tmp_path / "composer"
    monkeypatch.setattr(
        asset_catalog.config, "composer_storage_root", lambda: storage
    )
    source = tmp_path / "source.png"
    source.write_bytes(b"source-image")
    monkeypatch.setattr(asset_catalog, "get_asset", lambda _asset_id: None)
    monkeypatch.setattr(
        "video_director.prober._resolve_ffmpeg", lambda: "fake-ffmpeg"
    )
    return storage / "assets" / "thumbnails" / "asset-1.jpg", source


def _result(returncode=0, stderr="", stdout=""):
    return SimpleNamespace(returncode=returncode, stderr=stderr, stdout=stdout)


def test_make_thumbnail_publishes_complete_temp_file_atomically(
    monkeypatch, isolated_library
):
    destination, source = isolated_library
    calls = []

    def fake_run(command, **_kwargs):
        calls.append(command)
        Path(command[-1]).write_bytes(b"complete-thumbnail")
        return _result()

    monkeypatch.setattr(asset_catalog.subprocess, "run", fake_run)

    result = asset_catalog.make_thumbnail(
        "asset-1", src_file=str(source), media_type="image"
    )

    assert result == str(destination)
    assert destination.read_bytes() == b"complete-thumbnail"
    assert len(calls) == 1
    assert Path(calls[0][-1]) != destination
    assert calls[0][-1].endswith(".tmp.jpg")
    assert list(destination.parent.glob(".asset-1.*.tmp.jpg")) == []


def test_make_thumbnail_rejects_destination_redirected_during_ffmpeg(
    monkeypatch, isolated_library, tmp_path
):
    destination, source = isolated_library
    external = tmp_path / "external.jpg"
    external.write_bytes(b"external-original")
    original = external.read_bytes()

    def redirect_destination(command, **_kwargs):
        Path(command[-1]).write_bytes(b"generated-thumbnail")
        destination.symlink_to(external)
        return _result()

    monkeypatch.setattr(asset_catalog.subprocess, "run", redirect_destination)

    result = asset_catalog.make_thumbnail(
        "asset-1", src_file=str(source), media_type="image"
    )

    assert result is None
    assert destination.is_symlink()
    assert external.read_bytes() == original
    assert list(destination.parent.glob(".asset-1.*.tmp.jpg")) == []


def test_make_thumbnail_short_video_fallback_uses_temp_and_publishes(
    monkeypatch, isolated_library
):
    destination, source = isolated_library
    calls = []

    def first_frame_attempt(command, **_kwargs):
        calls.append(command)
        if "-ss" in command:
            return _result(returncode=1, stderr="no frame at one second")
        Path(command[-1]).write_bytes(b"first-frame-thumbnail")
        return _result()

    monkeypatch.setattr(asset_catalog.subprocess, "run", first_frame_attempt)

    result = asset_catalog.make_thumbnail(
        "asset-1", src_file=str(source), media_type="video"
    )

    assert result == str(destination)
    assert destination.read_bytes() == b"first-frame-thumbnail"
    assert len(calls) == 2
    assert "-ss" in calls[0]
    assert "-ss" not in calls[1]
    assert all(Path(call[-1]) != destination for call in calls)
    assert list(destination.parent.glob(".asset-1.*.tmp.jpg")) == []


def test_make_thumbnail_rejects_existing_destination_symlink(
    monkeypatch, isolated_library, tmp_path
):
    destination, source = isolated_library
    destination.parent.mkdir(parents=True)
    external = tmp_path / "external.jpg"
    external.write_bytes(b"external-original")
    destination.symlink_to(external)
    invoked = []

    monkeypatch.setattr(
        asset_catalog.subprocess,
        "run",
        lambda *_args, **_kwargs: invoked.append(True),
    )

    result = asset_catalog.make_thumbnail(
        "asset-1", src_file=str(source), media_type="image"
    )

    assert result is None
    assert invoked == []
    assert external.read_bytes() == b"external-original"
