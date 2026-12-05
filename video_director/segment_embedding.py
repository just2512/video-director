# -*- coding: utf-8 -*-
"""Model-agnostic segment-embedding data model (T2).

``frame_aggregate`` means per-keyframe image embeddings from a single encoder
pair are aggregated afterwards (e.g. mean-pooled). It is NOT native video
temporal understanding. ``native_video`` is reserved for encoders that consume
video timing directly. The two kinds must never share a cache namespace.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence, Tuple

VALID_KINDS = ("frame_aggregate", "native_video")


@dataclass(frozen=True)
class FrameEmbedding:
    """A single keyframe embedding together with its source timestamp."""

    timestamp_ms: int
    vector: Tuple[float, ...]


@dataclass(frozen=True)
class EmbeddingMeta:
    """Fingerprint naming the model pair, preprocessing and sampling policy."""

    provider: str
    model_id: str
    model_version: str
    weights_sha256: str
    dimension: int
    normalized: bool
    dtype: str
    preprocess_version: str
    sampling_policy: str
    shot_split_version: str

    def fingerprint(self) -> dict:
        return {
            "provider": self.provider,
            "model_id": self.model_id,
            "model_version": self.model_version,
            "weights_sha256": self.weights_sha256,
            "dimension": self.dimension,
            "normalized": self.normalized,
            "dtype": self.dtype,
            "preprocess_version": self.preprocess_version,
            "sampling_policy": self.sampling_policy,
            "shot_split_version": self.shot_split_version,
        }


def model_pair_compatible(text_meta: EmbeddingMeta, image_meta: EmbeddingMeta) -> bool:
    """Text and image encoders must come from the same model pair and shared space.

    Different model ids, weights, dimensions, dtypes or normalisation flags mean
    the vectors cannot be compared by cosine similarity. Returns False when the
    pair is inconsistent instead of silently producing a meaningless score.
    """
    for key in (
        "provider",
        "model_id",
        "model_version",
        "weights_sha256",
        "dimension",
        "dtype",
        "normalized",
    ):
        if getattr(text_meta, key) != getattr(image_meta, key):
            return False
    return True


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right):
        raise ValueError("embedding dimensions do not match")
    if not left or not right:
        raise ValueError("embedding must be non-empty")
    denom_left = math.sqrt(sum(value * value for value in left))
    denom_right = math.sqrt(sum(value * value for value in right))
    if denom_left <= 1e-12 or denom_right <= 1e-12:
        raise ValueError("embedding norm is zero")
    return sum(a * b for a, b in zip(left, right)) / (denom_left * denom_right)


def text_segment_similarity(
    text_vector: Sequence[float],
    text_meta: EmbeddingMeta,
    segment: "SegmentEmbedding",
) -> float:
    """Cosine between text and (mean-pooled) segment, gated on model-pair match."""
    if not model_pair_compatible(text_meta, segment.meta):
        raise ValueError(
            "refusing to score text and segment embeddings from different model pairs"
        )
    if len(text_vector) != segment.meta.dimension:
        raise ValueError("text vector dimension does not match segment meta")
    return cosine_similarity(text_vector, segment.mean_pool())


@dataclass(frozen=True)
class SegmentEmbedding:
    """Per-frame vector record for one shot segment; never collapsed to a mean."""

    asset_id: str
    segment_start_ms: int
    segment_end_ms: int
    kind: str
    frames: Tuple[FrameEmbedding, ...]
    meta: EmbeddingMeta

    def __post_init__(self) -> None:
        if self.kind not in VALID_KINDS:
            raise ValueError(f"kind must be one of {VALID_KINDS}, got {self.kind!r}")
        if self.segment_end_ms <= self.segment_start_ms:
            raise ValueError("segment_end_ms must be greater than segment_start_ms")
        if not self.frames:
            raise ValueError("a segment must contain at least one frame embedding")
        seen: set = set()
        for frame in self.frames:
            if frame.timestamp_ms < 0:
                raise ValueError("frame timestamp_ms must be non-negative")
            if frame.timestamp_ms in seen:
                raise ValueError("frame timestamp_ms must be unique within a segment")
            seen.add(frame.timestamp_ms)
            if len(frame.vector) != self.meta.dimension:
                raise ValueError(
                    f"frame vector dimension {len(frame.vector)} != meta dimension {self.meta.dimension}"
                )
            if not all(math.isfinite(value) for value in frame.vector):
                raise ValueError("frame vector must contain finite values")

    def frame_timestamps_ms(self) -> Tuple[int, ...]:
        return tuple(frame.timestamp_ms for frame in self.frames)

    def mean_pool(self) -> Tuple[float, ...]:
        """Mean-pool the frame vectors then L2-normalize (frame_aggregate policy).

        The per-frame vectors remain stored on the segment; this only produces
        the aggregated comparison vector on demand.
        """
        dim = self.meta.dimension
        mean = [
            sum(frame.vector[i] for frame in self.frames) / len(self.frames)
            for i in range(dim)
        ]
        norm = math.sqrt(sum(value * value for value in mean))
        if norm <= 1e-12:
            raise ValueError("mean-pooled embedding norm is zero")
        return tuple(value / norm for value in mean)