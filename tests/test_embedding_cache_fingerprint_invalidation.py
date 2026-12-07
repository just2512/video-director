"""Cache-key invalidation coverage for every embedding model fingerprint field."""
from dataclasses import replace

import pytest

from video_director.embedding_cache import cache_key
from video_director.segment_embedding import EmbeddingMeta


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


def _key(meta):
    return cache_key(
        asset_sha256="c" * 64,
        segment_start_ms=1000,
        segment_end_ms=3000,
        kind="frame_aggregate",
        meta=meta,
    )


@pytest.mark.parametrize(
    ("field", "changed_value"),
    [
        ("provider", "another-provider"),
        ("model_id", "example/other-paired-encoder"),
        ("model_version", "revision-2"),
        ("weights_sha256", "b" * 64),
        ("dimension", 3),
        ("normalized", False),
        ("dtype", "float16"),
        ("preprocess_version", "image-preprocess-v2"),
        ("sampling_policy", "uniform-8"),
        ("shot_split_version", "shot-index-v2"),
    ],
)
def test_cache_key_changes_when_any_remaining_model_fingerprint_field_changes(
    field, changed_value
):
    baseline = _meta()
    changed = replace(baseline, **{field: changed_value})

    assert _key(changed) != _key(baseline)
