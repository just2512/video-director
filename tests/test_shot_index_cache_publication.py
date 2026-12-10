"""Atomic publication failure contracts for the local shot-index cache."""
from pathlib import Path

import pytest

from video_director import shot_index


@pytest.mark.parametrize("existing_cache", [False, True])
def test_cache_publish_failure_preserves_previous_entry_and_cleans_temp(
    monkeypatch, tmp_path, existing_cache,
):
    index_path = tmp_path / "shot-index" / "index.json"
    index_path.parent.mkdir(parents=True)
    previous_bytes = b'{"previous": true}\n'
    if existing_cache:
        index_path.write_bytes(previous_bytes)

    observed = {}

    def fail_replace(source, destination):
        source_path = Path(source)
        destination_path = Path(destination)
        observed["source"] = source_path
        observed["destination"] = destination_path
        assert source_path.parent == destination_path.parent
        assert source_path.is_file()
        assert source_path.read_text(encoding="utf-8")
        raise PermissionError("simulated atomic publish failure")

    monkeypatch.setattr(shot_index.os, "replace", fail_replace)

    with pytest.raises(PermissionError, match="simulated atomic publish failure"):
        shot_index._write_cache(index_path, {"schema_version": 2, "value": "new"})

    assert observed["destination"] == index_path
    assert observed["source"].parent == index_path.parent
    assert not observed["source"].exists()
    assert list(index_path.parent.glob(f".{index_path.stem}-*.tmp")) == []
    if existing_cache:
        assert index_path.read_bytes() == previous_bytes
    else:
        assert not index_path.exists()


def test_cache_publisher_rejects_redirected_parent_before_writing(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    redirected = tmp_path / "cache"
    try:
        redirected.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"directory symlink creation is unavailable: {exc}")

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index._write_cache(
            redirected / "index.json", {"schema_version": 2, "value": "new"}
        )

    assert exc.value.code == "CACHE_PATH_UNSAFE"
    assert list(outside.iterdir()) == []


def test_cache_publisher_rechecks_leaf_before_atomic_replace(monkeypatch, tmp_path):
    index_path = tmp_path / "shot-index" / "index.json"
    index_path.parent.mkdir(parents=True)
    external = tmp_path / "external.json"
    external.write_bytes(b'{"external": true}\\n')
    original = external.read_bytes()
    real_fsync = shot_index.os.fsync

    def redirect_leaf_during_temp_write(fd):
        index_path.symlink_to(external)
        return real_fsync(fd)

    monkeypatch.setattr(shot_index.os, "fsync", redirect_leaf_during_temp_write)

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index._write_cache(
            index_path, {"schema_version": 2, "value": "new"}
        )

    assert exc.value.code == "CACHE_PATH_UNSAFE"
    assert external.read_bytes() == original
    assert index_path.is_symlink()
    assert list(index_path.parent.glob(f".{index_path.stem}-*.tmp")) == []
