# -*- coding: utf-8 -*-
"""Fake-embedder tests for the T2 model-agnostic provider + cache (no real model)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from video_director.embedding_cache import EmbeddingCache, cache_key
from video_director.embedding_provider import (
    LOCAL_EMBEDDER_READY,
    LOCAL_EMBEDDER_UNCONFIGURED,
    encode_frame_aggregate,
    encode_native_video,
    get_provider,
    local_embedder_state,
    register_provider,
)
from video_director.segment_embedding import (
    EmbeddingMeta,
    FrameEmbedding,
    SegmentEmbedding,
    model_pair_compatible,
    text_segment_similarity,
)


def _meta(dimension: int = 2, **overrides) -> EmbeddingMeta:
    base = dict(
        provider="fake",
        model_id="fake/embedder",
        model_version="v1",
        weights_sha256="a" * 64,
        dimension=dimension,
        normalized=True,
        dtype="float32",
        preprocess_version="pre1",
        sampling_policy="midpoint",
        shot_split_version="shot1",
    )
    base.update(overrides)
    return EmbeddingMeta(**base)


class FakeEmbedder:
    """Deterministic provider that maps text/frames to axis unit vectors."""

    def __init__(self, meta: EmbeddingMeta):
        self._meta = meta

    def fingerprint(self) -> EmbeddingMeta:
        return self._meta

    def encode_text(self, text: str) -> tuple[float, ...]:
        dim = self._meta.dimension
        index = (sum(ord(ch) for ch in text) + 1) % dim
        vector = [0.0] * dim
        vector[index] = 1.0
        return tuple(vector)

    def encode_frames(
        self,
        image_paths,
        timestamps_ms,
        *,
        asset_id,
        segment_start_ms,
        segment_end_ms,
    ) -> SegmentEmbedding:
        dim = self._meta.dimension
        frames = tuple(
            FrameEmbedding(
                timestamp_ms=int(ts),
                vector=tuple(1.0 if i == (pos + 1) % dim else 0.0 for i in range(dim)),
            )
            for pos, ts in enumerate(timestamps_ms)
        )
        return SegmentEmbedding(
            asset_id=asset_id,
            segment_start_ms=segment_start_ms,
            segment_end_ms=segment_end_ms,
            kind="frame_aggregate",
            frames=frames,
            meta=self._meta,
        )


def _segment(meta: EmbeddingMeta) -> SegmentEmbedding:
    dim = meta.dimension
    return SegmentEmbedding(
        asset_id="asset_1",
        segment_start_ms=1000,
        segment_end_ms=3000,
        kind="frame_aggregate",
        frames=(
            FrameEmbedding(1000, tuple(1.0 if i == 0 else 0.0 for i in range(dim))),
            FrameEmbedding(2000, tuple(1.0 if i == 1 else 0.0 for i in range(dim))),
        ),
        meta=meta,
    )


# --- model-pair consistency ---


def test_model_pair_mismatch_returns_false():
    assert model_pair_compatible(_meta(), _meta()) is True
    assert model_pair_compatible(_meta(), _meta(model_id="other/model")) is False
    assert model_pair_compatible(_meta(), _meta(dimension=3)) is False


def test_text_segment_similarity_rejects_mismatched_pair():
    segment = _segment(_meta(model_id="a"))
    text_meta = _meta(model_id="b")
    with pytest.raises(ValueError):
        text_segment_similarity([1.0, 0.0], text_meta, segment)


# --- per-frame preservation ---


def test_segment_preserves_per_frame_vectors(tmp_path):
    meta = _meta(dimension=2)
    provider = FakeEmbedder(meta)
    segment = encode_frame_aggregate(
        provider,
        [tmp_path / "f0.jpg", tmp_path / "f1.jpg"],
        [1000, 2500],
        asset_id="a",
        segment_start_ms=0,
        segment_end_ms=5000,
    )
    assert segment.frame_timestamps_ms() == (1000, 2500)
    assert len(segment.frames) == 2
    assert segment.frames[0].vector != segment.frames[1].vector


def test_frame_encoder_cannot_label_image_aggregation_as_native_video(tmp_path):
    class MislabelledFrameEmbedder(FakeEmbedder):
        def encode_frames(
            self,
            image_paths,
            timestamps_ms,
            *,
            asset_id,
            segment_start_ms,
            segment_end_ms,
        ):
            segment = super().encode_frames(
                image_paths,
                timestamps_ms,
                asset_id=asset_id,
                segment_start_ms=segment_start_ms,
                segment_end_ms=segment_end_ms,
            )
            return SegmentEmbedding(
                asset_id=segment.asset_id,
                segment_start_ms=segment.segment_start_ms,
                segment_end_ms=segment.segment_end_ms,
                kind="native_video",
                frames=segment.frames,
                meta=segment.meta,
            )

    with pytest.raises(ValueError, match="frame_aggregate"):
        encode_frame_aggregate(
            MislabelledFrameEmbedder(_meta()),
            [tmp_path / "f0.jpg"],
            [1500],
            asset_id="asset_1",
            segment_start_ms=1000,
            segment_end_ms=3000,
        )


def test_native_video_requires_a_direct_video_encoder(tmp_path):
    with pytest.raises(TypeError, match="direct native-video"):
        encode_native_video(
            FakeEmbedder(_meta()),
            tmp_path / "source.mp4",
            asset_id="asset_1",
            segment_start_ms=1000,
            segment_end_ms=3000,
        )


def test_native_video_uses_direct_video_encoder_without_frame_fallback(tmp_path):
    class FakeNativeVideoEmbedder(FakeEmbedder):
        def __init__(self, meta):
            super().__init__(meta)
            self.video_calls = 0

        def encode_video(
            self,
            video_path,
            *,
            asset_id,
            segment_start_ms,
            segment_end_ms,
        ):
            self.video_calls += 1
            midpoint = (segment_start_ms + segment_end_ms) // 2
            return SegmentEmbedding(
                asset_id=asset_id,
                segment_start_ms=segment_start_ms,
                segment_end_ms=segment_end_ms,
                kind="native_video",
                frames=(FrameEmbedding(midpoint, (1.0, 0.0)),),
                meta=self._meta,
            )

    provider = FakeNativeVideoEmbedder(_meta())
    result = encode_native_video(
        provider,
        tmp_path / "source.mp4",
        asset_id="asset_1",
        segment_start_ms=1000,
        segment_end_ms=3000,
    )

    assert provider.video_calls == 1
    assert result.kind == "native_video"
    assert result.frame_timestamps_ms() == (2000,)


def test_native_video_encoder_cannot_return_frame_aggregate(tmp_path):
    class MislabelledNativeVideoEmbedder(FakeEmbedder):
        def encode_video(
            self,
            video_path,
            *,
            asset_id,
            segment_start_ms,
            segment_end_ms,
        ):
            return SegmentEmbedding(
                asset_id=asset_id,
                segment_start_ms=segment_start_ms,
                segment_end_ms=segment_end_ms,
                kind="frame_aggregate",
                frames=(FrameEmbedding(segment_start_ms, (1.0, 0.0)),),
                meta=self._meta,
            )

    with pytest.raises(ValueError, match="kind='native_video'"):
        encode_native_video(
            MislabelledNativeVideoEmbedder(_meta()),
            tmp_path / "source.mp4",
            asset_id="asset_1",
            segment_start_ms=1000,
            segment_end_ms=3000,
        )


# --- cache roundtrip + fingerprinting ---


def test_cache_roundtrip_json_keeps_vectors(tmp_path):
    meta = _meta(dimension=2)
    cache = EmbeddingCache(tmp_path)
    segment = _segment(meta)
    key = cache_key(
        asset_sha256="b" * 64,
        segment_start_ms=segment.segment_start_ms,
        segment_end_ms=segment.segment_end_ms,
        kind=segment.kind,
        meta=meta,
    )
    cache.write(asset_sha256="b" * 64, key=key, segment=segment)

    path = tmp_path / "embedding_cache" / f"{key}.json"
    assert path.is_file()
    # separate namespace: never the legacy Marengo semantic_cache.json
    assert not (tmp_path / "assets" / "semantic_cache.json").exists()

    restored = cache.read(key)
    assert restored is not None
    assert restored.frames == segment.frames
    assert restored.meta == meta


def test_cache_read_can_bind_content_addressed_entry_to_asset_identity(tmp_path):
    meta = _meta(dimension=2)
    cache = EmbeddingCache(tmp_path)
    segment = _segment(meta)
    key = cache_key(
        asset_sha256="b" * 64,
        segment_start_ms=segment.segment_start_ms,
        segment_end_ms=segment.segment_end_ms,
        kind=segment.kind,
        meta=meta,
    )
    cache.write(asset_sha256="b" * 64, key=key, segment=segment)

    assert cache.read(key, expected_asset_id="asset_1") == segment
    # A second library asset can have identical bytes and therefore the same
    # content-addressed key; never attribute the first asset's record to it.
    assert cache.read(key, expected_asset_id="asset_2") is None


@pytest.mark.parametrize("invalid_asset_id", ["", "   ", 1])
def test_cache_read_rejects_invalid_expected_asset_identity(tmp_path, invalid_asset_id):
    cache, key, _ = _write_cache_entry(tmp_path)

    with pytest.raises(ValueError, match="expected_asset_id"):
        cache.read(key, expected_asset_id=invalid_asset_id)


def test_cache_key_changes_with_fingerprint_field():
    meta = _meta()
    args = dict(
        asset_sha256="c" * 64, segment_start_ms=0, segment_end_ms=5000,
        kind="frame_aggregate", meta=meta,
    )
    base = cache_key(**args)
    assert cache_key(**{**args, "asset_sha256": "d" * 64}) != base
    assert cache_key(**{**args, "meta": _meta(model_id="other")}) != base
    assert cache_key(**{**args, "meta": _meta(sampling_policy="even")}) != base
    assert cache_key(**{**args, "kind": "native_video"}) != base


def test_cache_rejects_corrupt_and_mismatched(tmp_path):
    meta = _meta(dimension=2)
    cache = EmbeddingCache(tmp_path)
    segment = _segment(meta)
    key = cache_key(
        asset_sha256="e" * 64,
        segment_start_ms=segment.segment_start_ms,
        segment_end_ms=segment.segment_end_ms,
        kind=segment.kind,
        meta=meta,
    )
    cache.write(asset_sha256="e" * 64, key=key, segment=segment)
    path = tmp_path / "embedding_cache" / f"{key}.json"

    # corrupt JSON
    path.write_text("{not-json", encoding="utf-8")
    assert cache.read(key) is None

    # valid JSON but tampered model fingerprint (asset_sha256 is part of the
    # key; recompute must reject when the stored record no longer matches)
    payload = json.loads('{"schema_version": 2}')
    payload["asset_sha256"] = "f" * 64
    payload.update(
        {
            "cache_key": key,
            "asset_id": "asset_1",
            "segment": {"start_ms": 1000, "end_ms": 3000},
            "kind": "frame_aggregate",
            "frames": [
                {"timestamp_ms": 1000, "vector": [1.0, 0.0]},
            ],
            "embedding_meta": meta.fingerprint(),
        }
    )
    path.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    assert cache.read(key) is None


def test_cache_write_rejects_wrong_key(tmp_path):
    cache = EmbeddingCache(tmp_path)
    segment = _segment(_meta(dimension=2))
    with pytest.raises(ValueError):
        cache.write(asset_sha256="ab" * 32, key="wrong-key", segment=segment)


def _write_cache_entry(tmp_path):
    meta = _meta(dimension=2)
    cache = EmbeddingCache(tmp_path)
    segment = _segment(meta)
    asset_sha256 = "b" * 64
    key = cache_key(
        asset_sha256=asset_sha256,
        segment_start_ms=segment.segment_start_ms,
        segment_end_ms=segment.segment_end_ms,
        kind=segment.kind,
        meta=meta,
    )
    cache.write(asset_sha256=asset_sha256, key=key, segment=segment)
    path = tmp_path / "embedding_cache" / f"{key}.json"
    return cache, key, path


def test_cache_read_rejects_embedded_key_mismatch(tmp_path):
    cache, key, path = _write_cache_entry(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["cache_key"] = "0" * 64
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert cache.read(key) is None


@pytest.mark.parametrize(
    ("field_path", "value"),
    [
        (("frames", 0, "timestamp_ms"), 1000.5),
        (("frames", 0, "timestamp_ms"), "1000"),
        (("frames", 0, "timestamp_ms"), True),
        (("frames", 0, "vector", 0), True),
        (("embedding_meta", "dimension"), "2"),
        (("embedding_meta", "normalized"), "false"),
    ],
)
def test_cache_read_rejects_coercible_non_schema_values(tmp_path, field_path, value):
    cache, key, path = _write_cache_entry(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    target = payload
    for component in field_path[:-1]:
        target = target[component]
    target[field_path[-1]] = value
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert cache.read(key) is None


def test_cache_read_rejects_non_digest_key_without_path_access(tmp_path):
    cache = EmbeddingCache(tmp_path)

    assert cache.exists("../outside-cache") is False
    assert cache.read("../outside-cache") is None


def test_segment_rejects_out_of_order_frame_timestamps():
    meta = _meta(dimension=2)
    with pytest.raises(ValueError):
        SegmentEmbedding(
            asset_id="asset_1",
            segment_start_ms=1000,
            segment_end_ms=3000,
            kind="frame_aggregate",
            frames=(
                FrameEmbedding(2000, (1.0, 0.0)),
                FrameEmbedding(1500, (0.0, 1.0)),
            ),
            meta=meta,
        )


def test_segment_rejects_frame_timestamp_outside_segment():
    meta = _meta(dimension=2)
    with pytest.raises(ValueError):
        SegmentEmbedding(
            asset_id="asset_1",
            segment_start_ms=1000,
            segment_end_ms=3000,
            kind="frame_aggregate",
            frames=(FrameEmbedding(3500, (1.0, 0.0)),),
            meta=meta,
        )


# --- provider registry + state ---


def test_local_embedder_state():
    assert local_embedder_state(None) == LOCAL_EMBEDDER_UNCONFIGURED
    assert local_embedder_state("") == LOCAL_EMBEDDER_UNCONFIGURED
    assert local_embedder_state("unregistered-model") == LOCAL_EMBEDDER_UNCONFIGURED
    register_provider("fake-model", FakeEmbedder(_meta(dimension=2)))
    assert local_embedder_state("fake-model") == LOCAL_EMBEDDER_READY
    assert get_provider("fake-model") is not None
    assert get_provider("missing") is None

def test_frame_encoder_result_must_match_active_provider_fingerprint(tmp_path):
    class StaleFingerprintEmbedder(FakeEmbedder):
        def encode_frames(self, image_paths, timestamps_ms, **kwargs):
            result = super().encode_frames(image_paths, timestamps_ms, **kwargs)
            stale_meta = _meta(model_id="different/model")
            return SegmentEmbedding(
                asset_id=result.asset_id,
                segment_start_ms=result.segment_start_ms,
                segment_end_ms=result.segment_end_ms,
                kind=result.kind,
                frames=result.frames,
                meta=stale_meta,
            )

    with pytest.raises(ValueError, match="fingerprint"):
        encode_frame_aggregate(
            StaleFingerprintEmbedder(_meta()),
            [tmp_path / "frame.jpg"],
            [1500],
            asset_id="asset_1",
            segment_start_ms=1000,
            segment_end_ms=3000,
        )


def test_native_video_result_must_match_requested_asset_and_bounds(tmp_path):
    class MisroutedNativeVideoEmbedder(FakeEmbedder):
        def encode_video(self, video_path, **kwargs):
            return SegmentEmbedding(
                asset_id="wrong-asset",
                segment_start_ms=kwargs["segment_start_ms"],
                segment_end_ms=kwargs["segment_end_ms"],
                kind="native_video",
                frames=(FrameEmbedding(2000, (1.0, 0.0)),),
                meta=self._meta,
            )

    with pytest.raises(ValueError, match="asset or segment bounds"):
        encode_native_video(
            MisroutedNativeVideoEmbedder(_meta()),
            tmp_path / "source.mp4",
            asset_id="asset_1",
            segment_start_ms=1000,
            segment_end_ms=3000,
        )


# --- complete fingerprint contract (asset intelligence plan §3.3) ---


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("provider", "other-provider"),
        ("model_id", "other/model"),
        ("model_version", "v2"),
        ("weights_sha256", "b" * 64),
        ("dimension", 3),
        ("normalized", False),
        ("dtype", "float16"),
        ("preprocess_version", "pre2"),
        ("sampling_policy", "even-v2"),
        ("shot_split_version", "shot2"),
    ],
)
def test_cache_key_changes_with_every_embedding_fingerprint_field(field, value):
    overrides = {"dimension": 2}
    overrides[field] = value
    changed_meta = _meta(**overrides)
    args = dict(
        asset_sha256="c" * 64,
        segment_start_ms=0,
        segment_end_ms=5000,
        kind="frame_aggregate",
        meta=_meta(dimension=2),
    )

    assert cache_key(**{**args, "meta": changed_meta}) != cache_key(**args)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("provider", "other-provider"),
        ("model_id", "other/model"),
        ("model_version", "v2"),
        ("weights_sha256", "b" * 64),
        ("dimension", 3),
        ("normalized", False),
        ("dtype", "float16"),
        ("preprocess_version", "pre2"),
        ("sampling_policy", "even-v2"),
        ("shot_split_version", "shot2"),
    ],
)
def test_model_pair_compatibility_checks_every_fingerprint_field(field, value):
    overrides = {"dimension": 2}
    overrides[field] = value

    assert model_pair_compatible(_meta(dimension=2), _meta(**overrides)) is False


def test_cache_key_changes_with_each_segment_boundary():
    args = dict(
        asset_sha256="c" * 64,
        segment_start_ms=1000,
        segment_end_ms=5000,
        kind="frame_aggregate",
        meta=_meta(dimension=2),
    )
    baseline = cache_key(**args)

    assert cache_key(**{**args, "segment_start_ms": 1500}) != baseline
    assert cache_key(**{**args, "segment_end_ms": 5500}) != baseline
