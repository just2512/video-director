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
