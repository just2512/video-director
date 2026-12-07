# -*- coding: utf-8 -*-
"""Model-agnostic segment-embedding data model (T2).

``frame_aggregate`` means per-keyframe image embeddings from a single encoder
pair are aggregated afterwards (e.g. mean-pooled). It is NOT native video
temporal understanding. ``native_video`` is reserved for encoders that consume
video timing directly. The two kinds must never share a cache namespace.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Sequence, Tuple

VALID_KINDS = ("frame_aggregate", "native_video")


def _is_finite_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, ValueError):
        return False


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

    def __post_init__(self) -> None:
        for name in (
            "provider", "model_id", "model_version", "dtype",
            "preprocess_version", "sampling_policy", "shot_split_version",
        ):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if not isinstance(self.weights_sha256, str) or re.fullmatch(
            r"[0-9a-f]{64}", self.weights_sha256
        ) is None:
            raise ValueError("weights_sha256 must be a lowercase SHA-256 hex digest")
        if type(self.dimension) is not int or self.dimension <= 0:
            raise ValueError("dimension must be a positive integer")
        if type(self.normalized) is not bool:
            raise ValueError("normalized must be a boolean")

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
        "preprocess_version",
        "sampling_policy",
        "shot_split_version",
    ):
        if getattr(text_meta, key) != getattr(image_meta, key):
            return False
    return True


def _unit_normalize(vector: Sequence[float]) -> Tuple[float, ...]:
    """Validate and normalize without squaring unscaled large float values."""
    try:
        values = tuple(vector)
    except TypeError as exc:
        raise ValueError("embedding must be a numeric sequence") from exc
    if not values:
        raise ValueError("embedding must be non-empty")
    if any(not _is_finite_number(value) for value in values):
        raise ValueError("embedding vector must contain finite numeric values")

    numeric = tuple(float(value) for value in values)
    scale = max(abs(value) for value in numeric)
    if scale == 0.0:
        raise ValueError("embedding norm is zero")
    scaled = tuple(value / scale for value in numeric)
    scaled_norm = math.sqrt(sum(value * value for value in scaled))
    # Compare the true norm to the legacy near-zero threshold without forming
    # scale * scaled_norm, which itself could overflow for large finite vectors.
    if scale <= 1e-12 / scaled_norm:
        raise ValueError("embedding norm is zero")
    return tuple(value / scaled_norm for value in scaled)


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    """Return cosine similarity for finite numeric vectors without overflow."""
    try:
        left_values = tuple(left)
        right_values = tuple(right)
    except TypeError as exc:
        raise ValueError("embedding vectors must be numeric sequences") from exc
    if len(left_values) != len(right_values):
        raise ValueError("embedding dimensions do not match")
    normalized_left = _unit_normalize(left_values)
    normalized_right = _unit_normalize(right_values)
    score = sum(a * b for a, b in zip(normalized_left, normalized_right))
    # Floating-point roundoff can place a mathematically bounded cosine a few
    # ulps outside its valid range.
    return max(-1.0, min(1.0, score))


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
        if not isinstance(self.asset_id, str) or not self.asset_id.strip():
            raise ValueError("asset_id must be a non-empty string")
        if self.kind not in VALID_KINDS:
            raise ValueError(f"kind must be one of {VALID_KINDS}, got {self.kind!r}")
        if (
            type(self.segment_start_ms) is not int
            or type(self.segment_end_ms) is not int
            or self.segment_start_ms < 0
            or self.segment_end_ms <= self.segment_start_ms
        ):
            raise ValueError(
                "segment bounds must be non-negative integer milliseconds with end > start"
            )
        if not isinstance(self.meta, EmbeddingMeta):
            raise ValueError("meta must be an EmbeddingMeta")
        if not isinstance(self.frames, tuple) or not self.frames:
            raise ValueError("frames must be a non-empty tuple of FrameEmbedding values")
        previous_timestamp = -1
        for frame in self.frames:
            if not isinstance(frame, FrameEmbedding):
                raise ValueError("frames must contain only FrameEmbedding values")
            if type(frame.timestamp_ms) is not int or frame.timestamp_ms < 0:
                raise ValueError("frame timestamp_ms must be a non-negative integer")
            if not self.segment_start_ms <= frame.timestamp_ms <= self.segment_end_ms:
                raise ValueError("frame timestamp_ms must fall within the segment bounds")
            if frame.timestamp_ms <= previous_timestamp:
                raise ValueError("frame timestamps must be strictly increasing")
            previous_timestamp = frame.timestamp_ms
            if not isinstance(frame.vector, tuple) or len(frame.vector) != self.meta.dimension:
                raise ValueError(
                    f"frame vector dimension must equal meta dimension {self.meta.dimension}"
                )
            if any(not _is_finite_number(value) for value in frame.vector):
                raise ValueError("frame vector must contain finite numeric values")

    def frame_timestamps_ms(self) -> Tuple[int, ...]:
        return tuple(frame.timestamp_ms for frame in self.frames)

    def mean_pool(self) -> Tuple[float, ...]:
        """Mean-pool the frame vectors then L2-normalize (frame_aggregate policy).

        The per-frame vectors remain stored on the segment; this only produces
        the aggregated comparison vector on demand.
        """
        dim = self.meta.dimension
        # Scale every frame by one shared maximum before summing. Finite input
        # values can still overflow during a direct sum (e.g. 1e308 + 1e308).
        scale = max(abs(value) for frame in self.frames for value in frame.vector)
        if scale == 0.0:
            raise ValueError("mean-pooled embedding norm is zero")
        mean = [
            math.fsum(frame.vector[i] / scale for frame in self.frames) / len(self.frames)
            for i in range(dim)
        ]
        norm = math.sqrt(sum(value * value for value in mean))
        if norm == 0.0 or scale <= 1e-12 / norm:
            raise ValueError("mean-pooled embedding norm is zero")
        return tuple(value / norm for value in mean)