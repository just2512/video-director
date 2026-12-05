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
    """Encodes text and frames/video into a single shared vector space."""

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
        kind: str,
    ) -> SegmentEmbedding:
        """Encode keyframes independently and return a per-frame segment record."""
        ...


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