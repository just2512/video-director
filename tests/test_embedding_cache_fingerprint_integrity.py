"""Integrity regression for embedding-cache fingerprint fields and kind."""
import json

import pytest

from video_director.embedding_cache import EmbeddingCache, cache_key
from video_director.segment_embedding import EmbeddingMeta, FrameEmbedding, SegmentEmbedding


def _fixture(tmp_path):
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


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("model_id", "example/other-encoder"),
        ("model_version", "revision-2"),
        ("preprocess_version", "image-preprocess-v2"),
        ("sampling_policy", "uniform-8"),
    ],
)
def test_read_rejects_fingerprint_field_mutation_without_new_digest(
    tmp_path, field, value
):
    cache, key, path = _fixture(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["embedding_meta"][field] = value
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    assert cache.read(key) is None


def test_read_rejects_embedding_kind_mutation_without_new_digest(tmp_path):
    cache, key, path = _fixture(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["kind"] = "native_video"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    assert cache.read(key) is None
