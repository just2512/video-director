"""Path-safety regressions for Asset Library thumbnail publication."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from video_director import asset_catalog

def _symlink_or_skip(link: Path, target: Path, **kwargs) -> None:
    """Create a test symlink or skip when the Windows account lacks privilege."""
    try:
        link.symlink_to(target, **kwargs)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")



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


def _result(returncode=0, stderr=b"", stdout=b""):
    return SimpleNamespace(returncode=returncode, stderr=stderr, stdout=stdout)


def test_make_thumbnail_publishes_pipe_output_atomically(
    monkeypatch, isolated_library
):
    destination, source = isolated_library
    calls = []

    def fake_run(command, **_kwargs):
        calls.append(command)
        return _result(stdout=b"complete-thumbnail")

    monkeypatch.setattr(asset_catalog.subprocess, "run", fake_run)

    result = asset_catalog.make_thumbnail(
        "asset-1", src_file=str(source), media_type="image"
    )

    assert result == str(destination)
    assert destination.read_bytes() == b"complete-thumbnail"
    assert len(calls) == 1
    assert calls[0][-1] == "pipe:1"
    assert "-f" in calls[0] and calls[0][calls[0].index("-f") + 1] == "image2pipe"
    assert all(str(destination) not in str(arg) for arg in calls[0])
    assert list(destination.parent.glob(".asset-1.*.tmp.jpg")) == []


def test_make_thumbnail_rejects_destination_redirected_during_ffmpeg(
    monkeypatch, isolated_library, tmp_path
):
    destination, source = isolated_library
    external = tmp_path / "external.jpg"
    external.write_bytes(b"external-original")
    original = external.read_bytes()

    def redirect_destination(_command, **_kwargs):
        _symlink_or_skip(destination, external)
        return _result(stdout=b"generated-thumbnail")

    monkeypatch.setattr(asset_catalog.subprocess, "run", redirect_destination)

    result = asset_catalog.make_thumbnail(
        "asset-1", src_file=str(source), media_type="image"
    )

    assert result is None
    assert destination.is_symlink()
    assert external.read_bytes() == original
    assert list(destination.parent.glob(".asset-1.*.tmp.jpg")) == []


def test_make_thumbnail_short_video_fallback_uses_pipe_and_publishes(
    monkeypatch, isolated_library
):
    destination, source = isolated_library
    calls = []

    def first_frame_attempt(command, **_kwargs):
        calls.append(command)
        if "-ss" in command:
            return _result(returncode=1, stderr=b"no frame at one second")
        return _result(stdout=b"first-frame-thumbnail")

    monkeypatch.setattr(asset_catalog.subprocess, "run", first_frame_attempt)

    result = asset_catalog.make_thumbnail(
        "asset-1", src_file=str(source), media_type="video"
    )

    assert result == str(destination)
    assert destination.read_bytes() == b"first-frame-thumbnail"
    assert len(calls) == 2
    assert "-ss" in calls[0]
    assert "-ss" not in calls[1]
    assert all(command[-1] == "pipe:1" for command in calls)
    assert list(destination.parent.glob(".asset-1.*.tmp.jpg")) == []


def test_make_thumbnail_rejects_existing_destination_symlink(
    monkeypatch, isolated_library, tmp_path
):
    destination, source = isolated_library
    destination.parent.mkdir(parents=True)
    external = tmp_path / "external.jpg"
    external.write_bytes(b"external-original")
    _symlink_or_skip(destination, external)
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


def test_make_thumbnail_does_not_write_when_parent_redirects_during_ffmpeg(
    monkeypatch, isolated_library, tmp_path
):
    destination, source = isolated_library
    thumbnail_dir = destination.parent
    moved_dir = tmp_path / "moved-thumbnails"
    external_dir = tmp_path / "external-thumbnails"
    external_dir.mkdir()

    def redirect_parent_during_ffmpeg(_command, **_kwargs):
        thumbnail_dir.rename(moved_dir)
        _symlink_or_skip(
            thumbnail_dir, external_dir, target_is_directory=True
        )
        return _result(stdout=b"generated-thumbnail")

    monkeypatch.setattr(
        asset_catalog.subprocess, "run", redirect_parent_during_ffmpeg
    )

    result = asset_catalog.make_thumbnail(
        "asset-1", src_file=str(source), media_type="image"
    )

    assert result is None
    assert list(external_dir.iterdir()) == []
    assert list(moved_dir.iterdir()) == []
