"""Embedding cache reads must reject files mutated or replaced during I/O."""

import os
from pathlib import Path

import pytest

from video_director import embedding_cache
from video_director.embedding_cache import EmbeddingCache, cache_key
from video_director.segment_embedding import EmbeddingMeta, FrameEmbedding, SegmentEmbedding


def _write_cache(tmp_path):
    meta = EmbeddingMeta(
        provider="local",
        model_id="example/paired-encoder",
        model_version="revision-1",
        weights_sha256="a" * 64,
        dimension=2,
        normalized=True,
        dtype="float32",
        preprocess_version="image-preprocess-v1",
        sampling_policy="uniform-4",
        shot_split_version="shot-index-v1",
    )
    segment = SegmentEmbedding(
        asset_id="asset-1",
        segment_start_ms=1000,
        segment_end_ms=3000,
        kind="frame_aggregate",
        frames=(FrameEmbedding(1500, (1.0, 0.0)),),
        meta=meta,
    )
    asset_sha = "c" * 64
    key = cache_key(
        asset_sha256=asset_sha,
        segment_start_ms=segment.segment_start_ms,
        segment_end_ms=segment.segment_end_ms,
        kind=segment.kind,
        meta=meta,
    )
    cache = EmbeddingCache(tmp_path)
    cache.write(asset_sha256=asset_sha, key=key, segment=segment)
    path = tmp_path / "embedding_cache" / f"{key}.json"
    return cache, key, path


def test_read_rejects_in_place_mutation_after_payload_read(tmp_path, monkeypatch):
    cache, key, path = _write_cache(tmp_path)
    real_fstat = embedding_cache.os.fstat
    fstat_calls = 0

    def mutate_after_read(descriptor):
        nonlocal fstat_calls
        fstat_calls += 1
        if fstat_calls == 2:
            # Mutate the same inode after the descriptor payload has been read.
            with path.open("ab") as stream:
                stream.write(b" ")
        return real_fstat(descriptor)

    monkeypatch.setattr(embedding_cache.os, "fstat", mutate_after_read)

    assert cache.read(key) is None
    assert fstat_calls == 2


def test_read_rejects_path_replacement_after_payload_read(tmp_path, monkeypatch):
    cache, key, path = _write_cache(tmp_path)
    real_fstat = embedding_cache.os.fstat
    fstat_calls = 0

    def replace_after_read(descriptor):
        nonlocal fstat_calls
        fstat_calls += 1
        if fstat_calls == 2:
            replacement = path.with_suffix(".replacement")
            replacement.write_text('{"replacement": true}', encoding="utf-8")
            try:
                replacement.replace(path)
            except PermissionError:
                if os.name == "nt":
                    pytest.skip(
                        "Windows denies replacing a cache file while its read descriptor is open"
                    )
                raise
        return real_fstat(descriptor)

    monkeypatch.setattr(embedding_cache.os, "fstat", replace_after_read)

    assert cache.read(key) is None
    assert fstat_calls == 2
    assert path.read_text(encoding="utf-8") == '{"replacement": true}'
