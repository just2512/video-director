# -*- coding: utf-8 -*-
"""Model-agnostic embedding provider interface and registry (T2).

A provider is a single model pair that encodes text and images (or video) into
one shared semantic space. No model id, dimension, token limit or performance
figure is hardcoded here — those belong to the configured provider's own
fingerprint, which must be recorded with every embedding.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional, Protocol, Sequence

from .segment_embedding import EmbeddingMeta, SegmentEmbedding

LOCAL_EMBEDDER_UNCONFIGURED = "LOCAL_EMBEDDER_UNCONFIGURED"
LOCAL_EMBEDDER_READY = "LOCAL_EMBEDDER_READY"


class EmbeddingProvider(Protocol):
    """Encodes text and still frames into one shared semantic vector space.

    `encode_frames` is exclusively a frame_aggregate operation. It must never
    label image-frame aggregation as native_video.
    """

    def fingerprint(self) -> EmbeddingMeta:
        """Return the model-pair fingerprint used for every produced embedding."""
        ...

    def encode_text(self, text: str) -> tuple[float, ...]:
        """Encode one text query into the shared space."""
        ...

    def encode_frames(
        self,
        image_paths: Sequence[Path],
        timestamps_ms: Sequence[int],
        *,
        asset_id: str,
        segment_start_ms: int,
        segment_end_ms: int,
    ) -> SegmentEmbedding:
        """Encode still frames and return a frame_aggregate segment."""
        ...


class NativeVideoEmbeddingProvider(EmbeddingProvider, Protocol):
    """Optional provider capability that consumes the source video directly."""

    def encode_video(
        self,
        video_path: Path,
        *,
        asset_id: str,
        segment_start_ms: int,
        segment_end_ms: int,
    ) -> SegmentEmbedding:
        """Encode a source video segment without routing through still frames."""
        ...


def encode_frame_aggregate(
    provider: EmbeddingProvider,
    image_paths: Sequence[Path],
    timestamps_ms: Sequence[int],
    *,
    asset_id: str,
    segment_start_ms: int,
    segment_end_ms: int,
) -> SegmentEmbedding:
    """Run the still-frame path and preserve the requested frame timestamps."""
    try:
        requested_paths = tuple(image_paths)
        requested_timestamps = tuple(timestamps_ms)
    except TypeError as exc:
        raise ValueError("image paths and timestamps must be finite sequences") from exc

    if not requested_paths or len(requested_paths) != len(requested_timestamps):
        raise ValueError(
            "image paths and timestamps must have the same non-empty length"
        )
    if (
        type(segment_start_ms) is not int
        or type(segment_end_ms) is not int
        or segment_start_ms < 0
        or segment_end_ms <= segment_start_ms
    ):
        raise ValueError(
            "segment bounds must be non-negative integer milliseconds with end > start"
        )

    previous_timestamp = segment_start_ms - 1
    for timestamp_ms in requested_timestamps:
        if (
            type(timestamp_ms) is not int
            or timestamp_ms < segment_start_ms
            or timestamp_ms > segment_end_ms
        ):
            raise ValueError(
                "requested frame timestamps must fall within the segment bounds"
            )
        if timestamp_ms <= previous_timestamp:
            raise ValueError("requested frame timestamps must be strictly increasing")
        previous_timestamp = timestamp_ms

    segment = provider.encode_frames(
        requested_paths,
        requested_timestamps,
        asset_id=asset_id,
        segment_start_ms=segment_start_ms,
        segment_end_ms=segment_end_ms,
    )
    if not isinstance(segment, SegmentEmbedding) or segment.kind != "frame_aggregate":
        raise ValueError(
            "encode_frames must return kind='frame_aggregate'; native_video "
            "requires a direct encode_video capability"
        )
    _validate_provider_result(
        provider,
        segment,
        asset_id=asset_id,
        segment_start_ms=segment_start_ms,
        segment_end_ms=segment_end_ms,
    )
    if segment.frame_timestamps_ms() != requested_timestamps:
        raise ValueError(
            "embedding result frame timestamps do not match the requested "
            "frame timestamps"
        )
    return segment


def encode_native_video(
    provider: EmbeddingProvider,
    video_path: Path,
    *,
    asset_id: str,
    segment_start_ms: int,
    segment_end_ms: int,
) -> SegmentEmbedding:
    """Run only a provider's direct-video capability; never fall back to frames."""
    encoder = getattr(provider, "encode_video", None)
    if not callable(encoder):
        raise TypeError("provider does not implement direct native-video encoding")
    segment = encoder(
        video_path,
        asset_id=asset_id,
        segment_start_ms=segment_start_ms,
        segment_end_ms=segment_end_ms,
    )
    if not isinstance(segment, SegmentEmbedding) or segment.kind != "native_video":
        raise ValueError(
            "encode_video must return kind='native_video' from direct video input"
        )
    _validate_provider_result(
        provider,
        segment,
        asset_id=asset_id,
        segment_start_ms=segment_start_ms,
        segment_end_ms=segment_end_ms,
    )
    return segment


def _validate_provider_result(
    provider: EmbeddingProvider,
    segment: SegmentEmbedding,
    *,
    asset_id: str,
    segment_start_ms: int,
    segment_end_ms: int,
) -> None:
    """Reject stale or misrouted provider output before it enters the cache."""
    expected_meta = provider.fingerprint()
    if not isinstance(expected_meta, EmbeddingMeta) or segment.meta != expected_meta:
        raise ValueError("embedding result fingerprint does not match the active provider")
    if (
        segment.asset_id != asset_id
        or segment.segment_start_ms != segment_start_ms
        or segment.segment_end_ms != segment_end_ms
    ):
        raise ValueError("embedding result asset or segment bounds do not match the request")


_REGISTRY: dict[str, EmbeddingProvider] = {}


def register_provider(name: str, provider: EmbeddingProvider) -> None:
    if not name or not isinstance(name, str):
        raise ValueError("provider name must be a non-empty string")
    _REGISTRY[name] = provider


def get_provider(name: str) -> Optional[EmbeddingProvider]:
    return _REGISTRY.get(name)


def local_embedder_state(configured_name: Optional[str]) -> str:
    """Map a configured local model name to a concrete capability state.

    ``LOCAL_EMBEDDER_READY`` requires both a configured name and a registered
    provider; anything short of that is ``LOCAL_EMBEDDER_UNCONFIGURED`` so callers
    never fall through to a paid cloud provider silently.
    """
    if not configured_name:
        return LOCAL_EMBEDDER_UNCONFIGURED
    if configured_name not in _REGISTRY:
        return LOCAL_EMBEDDER_UNCONFIGURED
    return LOCAL_EMBEDDER_READY