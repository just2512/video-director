"""Filesystem-boundary tests for the model-agnostic embedding cache."""

import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Lock

import pytest

from video_director.embedding_cache import EmbeddingCache, cache_key
from video_director.segment_embedding import (
    EmbeddingMeta,
    FrameEmbedding,
    SegmentEmbedding,
)


def _meta():
    return EmbeddingMeta(
        provider="fake",
        model_id="fake/embedder",
        model_version="v1",
        weights_sha256="a" * 64,
        dimension=2,
        normalized=True,
        dtype="float32",
        preprocess_version="pre1",
        sampling_policy="midpoint",
        shot_split_version="shot1",
    )


def _segment():
    return SegmentEmbedding(
        asset_id="asset-1",
        segment_start_ms=0,
        segment_end_ms=2000,
        kind="frame_aggregate",
        frames=(FrameEmbedding(1000, (1.0, 0.0)),),
        meta=_meta(),
    )


def _key():
    return cache_key(
        asset_sha256="b" * 64,
        segment_start_ms=0,
        segment_end_ms=2000,
        kind="frame_aggregate",
        meta=_meta(),
    )


def _create_directory_redirect(link: Path, target: Path):
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            pytest.skip(f"Windows junction creation is unavailable: {result.stderr}")
        return
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"directory symlink creation is unavailable: {exc}")


def test_cache_rejects_redirected_root_for_read_exists_and_write(tmp_path):
    real_root = tmp_path / "real-cache"
    original_cache = EmbeddingCache(real_root)
    key = _key()
    original_cache.write(asset_sha256="b" * 64, key=key, segment=_segment())

    cache_file = real_root / "embedding_cache" / f"{key}.json"
    original_bytes = cache_file.read_bytes()
    redirected_root = tmp_path / "redirected-cache"
    _create_directory_redirect(redirected_root, real_root)

    redirected_cache = EmbeddingCache(redirected_root)

    assert redirected_cache.exists(key) is False
    assert redirected_cache.read(key) is None
    with pytest.raises(ValueError, match="redirect|reparse"):
        redirected_cache.write(asset_sha256="b" * 64, key=key, segment=_segment())
    assert cache_file.read_bytes() == original_bytes


def test_cache_rejects_symlinked_entry_without_reading_or_overwriting_target(tmp_path):
    cache = EmbeddingCache(tmp_path / "cache")
    key = _key()
    cache.write(asset_sha256="b" * 64, key=key, segment=_segment())

    cache_file = tmp_path / "cache" / "embedding_cache" / f"{key}.json"
    external_file = tmp_path / "external-cache-entry.json"
    external_file.write_bytes(cache_file.read_bytes())
    original_bytes = external_file.read_bytes()
    cache_file.unlink()
    try:
        cache_file.symlink_to(external_file)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"file symlink creation is unavailable: {exc}")

    assert cache.exists(key) is False
    assert cache.read(key) is None
    with pytest.raises(ValueError, match="redirect|reparse"):
        cache.write(asset_sha256="b" * 64, key=key, segment=_segment())
    assert external_file.read_bytes() == original_bytes



def test_cache_write_preserves_previous_entry_when_atomic_replace_fails(monkeypatch, tmp_path):
    cache = EmbeddingCache(tmp_path / "cache")
    key = _key()
    cache.write(asset_sha256="b" * 64, key=key, segment=_segment())

    cache_file = tmp_path / "cache" / "embedding_cache" / f"{key}.json"
    original_bytes = cache_file.read_bytes()

    def fail_replace(_source, _destination):
        raise OSError("simulated atomic replace failure")

    monkeypatch.setattr("video_director.embedding_cache.os.replace", fail_replace)
    with pytest.raises(OSError, match="simulated atomic replace failure"):
        cache.write(asset_sha256="b" * 64, key=key, segment=_segment())

    assert cache_file.read_bytes() == original_bytes
    assert list(cache_file.parent.glob(f".{key}.*.tmp")) == []


def test_cache_concurrent_writers_publish_only_complete_entries(monkeypatch, tmp_path):
    """Concurrent writers must prepare separate files before atomic publication."""
    cache = EmbeddingCache(tmp_path / "cache")
    key = _key()
    workers = 4
    ready_to_publish = Barrier(workers)
    real_replace = os.replace
    seen_sources = set()
    replace_calls = []
    call_lock = Lock()

    def synchronized_replace(source, destination):
        source_path = Path(source)
        with call_lock:
            first_attempt = source_path not in seen_sources
            seen_sources.add(source_path)
            replace_calls.append((source_path, Path(destination)))
        # Force every writer to finish serialization before any first publish.
        if first_attempt:
            ready_to_publish.wait(timeout=10)
        return real_replace(source, destination)

    monkeypatch.setattr("video_director.embedding_cache.os.replace", synchronized_replace)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(
                cache.write,
                asset_sha256="b" * 64,
                key=key,
                segment=_segment(),
            )
            for _ in range(workers)
        ]
        for future in futures:
            future.result(timeout=15)

    cache_file = tmp_path / "cache" / "embedding_cache" / f"{key}.json"
    assert len(seen_sources) == workers
    assert all(destination == cache_file for _source, destination in replace_calls)
    assert cache.read(key) == _segment()
    assert list(cache_file.parent.glob(f".{key}.*.tmp")) == []
