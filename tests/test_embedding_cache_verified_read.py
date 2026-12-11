"""Regression tests for embedding-cache file mutation during reads."""
from pathlib import Path

from video_director import embedding_cache as cache_module
from video_director.embedding_cache import EmbeddingCache, cache_key
from video_director.segment_embedding import (
    EmbeddingMeta,
    FrameEmbedding,
    SegmentEmbedding,
)


def _write_cache_entry(root: Path):
    meta = EmbeddingMeta(
        provider="local",
        model_id="test/paired-encoder",
        model_version="revision-1",
        weights_sha256="a" * 64,
        dimension=2,
        normalized=True,
        dtype="float32",
        preprocess_version="image-v1",
        sampling_policy="midpoint-v1",
        shot_split_version="shot-v1",
    )
    segment = SegmentEmbedding(
        asset_id="asset-1",
        segment_start_ms=0,
        segment_end_ms=1000,
        kind="frame_aggregate",
        frames=(FrameEmbedding(500, (1.0, 0.0)),),
        meta=meta,
    )
    asset_sha256 = "b" * 64
    key = cache_key(
        asset_sha256=asset_sha256,
        segment_start_ms=segment.segment_start_ms,
        segment_end_ms=segment.segment_end_ms,
        kind=segment.kind,
        meta=meta,
    )
    cache = EmbeddingCache(root)
    cache.write(asset_sha256=asset_sha256, key=key, segment=segment)
    return cache, key, root / "embedding_cache" / f"{key}.json"


def test_read_rejects_entry_modified_in_place_after_payload_read(monkeypatch, tmp_path):
    cache, key, path = _write_cache_entry(tmp_path)
    real_fstat = cache_module.os.fstat
    fstat_calls = 0

    def append_after_read(descriptor):
        nonlocal fstat_calls
        fstat_calls += 1
        if fstat_calls == 2:
            # The payload is already read; mutate the same inode before validation.
            with path.open("ab") as stream:
                stream.write(b" ")
        return real_fstat(descriptor)

    monkeypatch.setattr(cache_module.os, "fstat", append_after_read)

    assert cache.read(key) is None
    assert fstat_calls == 2
