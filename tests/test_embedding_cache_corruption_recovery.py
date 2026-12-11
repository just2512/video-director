"""Corrupted embedding cache entries must be rejected and recomputed."""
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
    "corruption",
    ["malformed_json", "wrong_stored_key", "out_of_segment_timestamp", "wrong_vector_dimension"],
)
def test_read_rejects_corrupted_cache_entry_without_raising(tmp_path, corruption):
    cache, key, path = _fixture(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))

    if corruption == "malformed_json":
        path.write_text('{"schema_version":', encoding="utf-8")
    else:
        if corruption == "wrong_stored_key":
            payload["cache_key"] = "d" * 64
        elif corruption == "out_of_segment_timestamp":
            payload["frames"][0]["timestamp_ms"] = 900
        elif corruption == "wrong_vector_dimension":
            payload["frames"][0]["vector"] = [1.0]
        path.write_text(json.dumps(payload), encoding="utf-8")

    assert cache.read(key) is None

def test_read_rejects_finite_vector_mutation_without_updated_integrity_digest(tmp_path):
    cache, key, path = _fixture(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))

    # Keep the vector finite, correctly shaped, and inside the same cache key's
    # asset/model metadata. Only the per-record integrity digest can detect it.
    payload["frames"][0]["vector"] = [0.5, 0.5]
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    assert cache.read(key) is None


def test_write_records_schema_v3_payload_integrity_digest(tmp_path):
    cache, key, path = _fixture(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))

    assert payload["schema_version"] == 3
    assert len(payload["payload_sha256"]) == 64
    assert cache.read(key) is not None



@pytest.mark.parametrize("field", ["asset_id", "frame_timestamp"])
def test_read_rejects_finite_cache_record_identity_mutation(tmp_path, field):
    cache, key, path = _fixture(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))

    # Both mutations remain structurally valid and do not change the content
    # address or model fingerprint. The record digest must protect them.
    if field == "asset_id":
        payload["asset_id"] = "asset-2"
    else:
        payload["frames"][0]["timestamp_ms"] = 1600

    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    assert cache.read(key) is None
