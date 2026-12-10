"""Cache deserialization must reject invalid per-frame numeric and temporal data."""
import json

import pytest

from video_director.embedding_cache import EmbeddingCache, cache_key
from video_director.segment_embedding import EmbeddingMeta, FrameEmbedding, SegmentEmbedding


def _write_valid_entry(tmp_path):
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
        frames=(
            FrameEmbedding(1500, (1.0, 0.0)),
            FrameEmbedding(2500, (0.0, 1.0)),
        ),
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
    [
        "nan_vector_value",
        "infinite_vector_value",
        "boolean_vector_value",
        "duplicate_frame_timestamp",
        "descending_frame_timestamp",
    ],
)
def test_read_rejects_non_finite_vectors_and_non_monotonic_frames(tmp_path, corruption):
    cache, key, path = _write_valid_entry(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))

    if corruption == "nan_vector_value":
        payload["frames"][0]["vector"][0] = float("nan")
    elif corruption == "infinite_vector_value":
        payload["frames"][0]["vector"][0] = float("inf")
    elif corruption == "boolean_vector_value":
        payload["frames"][0]["vector"][0] = True
    elif corruption == "duplicate_frame_timestamp":
        payload["frames"][1]["timestamp_ms"] = payload["frames"][0]["timestamp_ms"]
    elif corruption == "descending_frame_timestamp":
        payload["frames"][1]["timestamp_ms"] = payload["frames"][0]["timestamp_ms"] - 1

    # Python's JSON encoder emits NaN/Infinity tokens by default; the cache
    # reader must still reject them rather than accepting non-standard numbers.
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert cache.read(key) is None

def test_cache_read_rejects_finite_frame_vector_mutation(tmp_path):
    cache, key, path = _write_valid_entry(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["frames"][0]["vector"][0] = 0.75
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert cache.read(key) is None
