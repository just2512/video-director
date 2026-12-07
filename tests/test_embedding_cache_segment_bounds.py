"""Segment-boundary invalidation tests for embedding cache identity."""
import pytest

from video_director.embedding_cache import cache_key
from video_director.segment_embedding import EmbeddingMeta


def _meta():
    return EmbeddingMeta(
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


def _key(start_ms=1000, end_ms=3000):
    return cache_key(
        asset_sha256="c" * 64,
        segment_start_ms=start_ms,
        segment_end_ms=end_ms,
        kind="frame_aggregate",
        meta=_meta(),
    )


@pytest.mark.parametrize(
    ("start_ms", "end_ms"),
    [
        (1001, 3000),
        (1000, 3001),
    ],
)
def test_cache_key_changes_when_either_segment_boundary_changes(start_ms, end_ms):
    assert _key(start_ms, end_ms) != _key()


@pytest.mark.parametrize(
    ("start_ms", "end_ms"),
    [
        (-1, 3000),
        (1000, 1000),
        (2000, 1000),
    ],
)
def test_cache_key_rejects_invalid_segment_bounds(start_ms, end_ms):
    with pytest.raises(ValueError, match="segment bounds"):
        _key(start_ms, end_ms)
