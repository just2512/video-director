"""Numeric-boundary tests for model-agnostic embedding similarity."""
import math
from dataclasses import replace

import pytest

from video_director.segment_embedding import (
    EmbeddingMeta,
    FrameEmbedding,
    SegmentEmbedding,
    cosine_similarity,
    text_segment_similarity,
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
        asset_id="asset_1",
        segment_start_ms=1000,
        segment_end_ms=3000,
        kind="frame_aggregate",
        frames=(FrameEmbedding(2000, (1.0, 0.0)),),
        meta=_meta(),
    )


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, True, "1"])
def test_cosine_similarity_rejects_non_finite_or_non_numeric_values(bad_value):
    with pytest.raises(ValueError, match="finite numeric"):
        cosine_similarity((bad_value, 0.0), (1.0, 0.0))


def test_cosine_similarity_rejects_non_sequence_inputs():
    with pytest.raises(ValueError, match="numeric sequences"):
        cosine_similarity(None, (1.0, 0.0))


def test_cosine_similarity_is_stable_for_large_finite_vectors():
    assert cosine_similarity((1e308, 1e308), (1e308, 1e308)) == pytest.approx(1.0)
    assert cosine_similarity((1e308, 0.0), (0.0, 1e308)) == pytest.approx(0.0)


def test_text_segment_similarity_rejects_non_finite_query_vector():
    with pytest.raises(ValueError, match="finite numeric"):
        text_segment_similarity((math.nan, 0.0), _meta(), _segment())


@pytest.mark.parametrize("vector", [(), (0.0, 0.0), (1e-13, 0.0)])
def test_cosine_similarity_rejects_empty_or_near_zero_vectors(vector):
    with pytest.raises(ValueError):
        cosine_similarity(vector, (1.0, 0.0))


def test_mean_pool_is_stable_for_large_finite_frame_vectors():
    meta = _meta()
    segment = SegmentEmbedding(
        asset_id="asset_1",
        segment_start_ms=0,
        segment_end_ms=2000,
        kind="frame_aggregate",
        frames=(
            FrameEmbedding(500, (1e308, 0.0)),
            FrameEmbedding(1500, (1e308, 0.0)),
        ),
        meta=meta,
    )

    assert segment.mean_pool() == pytest.approx((1.0, 0.0))


def test_mean_pool_rejects_exact_cancellation():
    meta = _meta()
    segment = SegmentEmbedding(
        asset_id="asset_1",
        segment_start_ms=0,
        segment_end_ms=2000,
        kind="frame_aggregate",
        frames=(
            FrameEmbedding(500, (1.0, 0.0)),
            FrameEmbedding(1500, (-1.0, 0.0)),
        ),
        meta=meta,
    )

    with pytest.raises(ValueError, match="norm is zero"):
        segment.mean_pool()


@pytest.mark.parametrize(
    "field",
    ["preprocess_version", "sampling_policy", "shot_split_version"],
)
def test_text_segment_similarity_rejects_incompatible_pipeline_fingerprint(field):
    text_meta = _meta()
    image_meta = replace(text_meta, **{field: "different-" + field})
    segment = SegmentEmbedding(
        asset_id="asset_1",
        segment_start_ms=1000,
        segment_end_ms=3000,
        kind="frame_aggregate",
        frames=(FrameEmbedding(2000, (1.0, 0.0)),),
        meta=image_meta,
    )

    with pytest.raises(ValueError, match="different model pairs"):
        text_segment_similarity((1.0, 0.0), text_meta, segment)


def test_mean_pool_preserves_small_residual_under_large_cancellation():
    meta = _meta()
    segment = SegmentEmbedding(
        asset_id="asset_1",
        segment_start_ms=0,
        segment_end_ms=2000,
        kind="frame_aggregate",
        frames=(
            FrameEmbedding(500, (1e16, 0.0)),
            FrameEmbedding(1000, (1.0, 0.0)),
            FrameEmbedding(1500, (-1e16, 0.0)),
        ),
        meta=meta,
    )

    # Ordinary left-to-right sum loses the residual 1.0; fsum preserves it.
    assert segment.mean_pool() == pytest.approx((1.0, 0.0))
