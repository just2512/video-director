"""Regression coverage for the complete text/image model-pair fingerprint gate."""
from dataclasses import replace

import pytest

from video_director.segment_embedding import (
    EmbeddingMeta,
    FrameEmbedding,
    SegmentEmbedding,
    text_segment_similarity,
)


def _meta(**overrides):
    values = {
        "provider": "local",
        "model_id": "example/paired-encoder",
        "model_version": "revision-1",
        "weights_sha256": "a" * 64,
        "dimension": 2,
        "normalized": True,
        "dtype": "float32",
        "preprocess_version": "image-preprocess-v1",
        "sampling_policy": "uniform-4",
        "shot_split_version": "shot-index-v1",
    }
    values.update(overrides)
    return EmbeddingMeta(**values)


def _segment(meta):
    vector = tuple(1.0 if index == 0 else 0.0 for index in range(meta.dimension))
    return SegmentEmbedding(
        asset_id="asset-1",
        segment_start_ms=0,
        segment_end_ms=2000,
        kind="frame_aggregate",
        frames=(FrameEmbedding(1000, vector),),
        meta=meta,
    )


@pytest.mark.parametrize(
    ("field", "different_value"),
    [
        ("provider", "another-provider"),
        ("model_id", "example/other-paired-encoder"),
        ("model_version", "revision-2"),
        ("weights_sha256", "b" * 64),
        ("dimension", 3),
        ("dtype", "float16"),
        ("normalized", False),
        ("preprocess_version", "image-preprocess-v2"),
        ("sampling_policy", "uniform-8"),
        ("shot_split_version", "shot-index-v2"),
    ],
)
def test_text_similarity_rejects_each_model_pair_identity_mismatch(
    field, different_value
):
    text_meta = _meta()
    image_meta = replace(text_meta, **{field: different_value})

    with pytest.raises(ValueError, match="different model pairs"):
        text_segment_similarity((1.0, 0.0), text_meta, _segment(image_meta))


def test_text_similarity_accepts_matching_model_pair_fingerprint():
    meta = _meta()

    score = text_segment_similarity((2.0, 0.0), meta, _segment(meta))

    assert score == pytest.approx(1.0)
