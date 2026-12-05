# -*- coding: utf-8 -*-
"""Model-agnostic embedding cache (T2).

Lives in its own ``embedding_cache/`` namespace — deliberately separate from
the legacy Marengo ``assets/semantic_cache.json`` so old entries are never read
and new entries never alias old key slots. Stores per-frame vectors together
with their timestamps; the cache key fingerprints asset content, shot split,
sampling, preprocessing and the model pair, so any change invalidates the entry.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Optional

from .segment_embedding import (
    EmbeddingMeta,
    FrameEmbedding,
    SegmentEmbedding,
    VALID_KINDS,
)

SCHEMA_VERSION = 2


def cache_key(
    *,
    asset_sha256: str,
    segment_start_ms: int,
    segment_end_ms: int,
    kind: str,
    meta: EmbeddingMeta,
) -> str:
    """Deterministic cache key over every fingerprint field from section 3.3."""
    if kind not in VALID_KINDS:
        raise ValueError(f"kind must be one of {VALID_KINDS}, got {kind!r}")
    if not asset_sha256:
        raise ValueError("asset_sha256 must be a non-empty string")
    if segment_end_ms <= segment_start_ms:
        raise ValueError("segment_end_ms must be greater than segment_start_ms")
    payload = {
        "schema_version": SCHEMA_VERSION,
        "asset_sha256": asset_sha256,
        "segment_start_ms": segment_start_ms,
        "segment_end_ms": segment_end_ms,
        "kind": kind,
        "embedding_meta": meta.fingerprint(),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _to_dict(segment: SegmentEmbedding, *, asset_sha256: str, key: str) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "cache_key": key,
        "asset_sha256": asset_sha256,
        "asset_id": segment.asset_id,
        "segment": {
            "start_ms": segment.segment_start_ms,
            "end_ms": segment.segment_end_ms,
        },
        "kind": segment.kind,
        "frames": [
            {"timestamp_ms": frame.timestamp_ms, "vector": list(frame.vector)}
            for frame in segment.frames
        ],
        "embedding_meta": segment.meta.fingerprint(),
    }


def _from_dict(payload: dict) -> tuple[SegmentEmbedding, str]:
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"unsupported schema_version: {payload.get('schema_version')!r}")
    meta = payload["embedding_meta"]
    frames = tuple(
        FrameEmbedding(
            timestamp_ms=int(frame["timestamp_ms"]),
            vector=tuple(float(value) for value in frame["vector"]),
        )
        for frame in payload["frames"]
    )
    embedding_meta = EmbeddingMeta(
        provider=str(meta["provider"]),
        model_id=str(meta["model_id"]),
        model_version=str(meta["model_version"]),
        weights_sha256=str(meta["weights_sha256"]),
        dimension=int(meta["dimension"]),
        normalized=bool(meta["normalized"]),
        dtype=str(meta["dtype"]),
        preprocess_version=str(meta["preprocess_version"]),
        sampling_policy=str(meta["sampling_policy"]),
        shot_split_version=str(meta["shot_split_version"]),
    )
    segment = SegmentEmbedding(
        asset_id=str(payload["asset_id"]),
        segment_start_ms=int(payload["segment"]["start_ms"]),
        segment_end_ms=int(payload["segment"]["end_ms"]),
        kind=str(payload["kind"]),
        frames=frames,
        meta=embedding_meta,
    )
    return segment, str(payload["asset_sha256"])


class EmbeddingCache:
    """File-backed cache keyed by the full fingerprint.

    A read re-validates the stored fingerprint against the requested key and
    returns ``None`` on any mismatch or corruption, forcing a recompute.
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _namespace_dir(self) -> Path:
        return self.root / "embedding_cache"

    def _path(self, key: str) -> Path:
        return self._namespace_dir() / f"{key}.json"

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def read(self, key: str) -> Optional[SegmentEmbedding]:
        path = self._path(key)
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            segment, _ = _from_dict(payload)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            return None
        recomputed = cache_key(
            asset_sha256=payload["asset_sha256"],
            segment_start_ms=segment.segment_start_ms,
            segment_end_ms=segment.segment_end_ms,
            kind=segment.kind,
            meta=segment.meta,
        )
        if recomputed != key:
            return None
        return segment

    def write(self, *, asset_sha256: str, key: str, segment: SegmentEmbedding) -> None:
        recomputed = cache_key(
            asset_sha256=asset_sha256,
            segment_start_ms=segment.segment_start_ms,
            segment_end_ms=segment.segment_end_ms,
            kind=segment.kind,
            meta=segment.meta,
        )
        if recomputed != key:
            raise ValueError("segment fingerprint does not match the provided cache key")
        self._namespace_dir().mkdir(parents=True, exist_ok=True)
        payload = _to_dict(segment, asset_sha256=asset_sha256, key=key)
        self._path(key).write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            + "\n",
            encoding="utf-8",
        )