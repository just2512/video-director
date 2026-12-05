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
import math
import re
from pathlib import Path
from typing import Optional

from .segment_embedding import (
    EmbeddingMeta,
    FrameEmbedding,
    SegmentEmbedding,
    VALID_KINDS,
)

SCHEMA_VERSION = 2


def _is_finite_json_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, ValueError):
        return False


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
    if (
        not isinstance(asset_sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", asset_sha256) is None
    ):
        raise ValueError("asset_sha256 must be a lowercase SHA-256 hex digest")
    if (
        type(segment_start_ms) is not int
        or type(segment_end_ms) is not int
        or segment_start_ms < 0
        or segment_end_ms <= segment_start_ms
    ):
        raise ValueError(
            "segment bounds must be non-negative integer milliseconds with end > start"
        )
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
    """Parse the schema without coercing malformed JSON values into valid data."""
    if not isinstance(payload, dict):
        raise ValueError("cache payload must be an object")
    if (
        type(payload.get("schema_version")) is not int
        or payload["schema_version"] != SCHEMA_VERSION
    ):
        raise ValueError(f"unsupported schema_version: {payload.get('schema_version')!r}")

    stored_key = payload.get("cache_key")
    if (
        not isinstance(stored_key, str)
        or re.fullmatch(r"[0-9a-f]{64}", stored_key) is None
    ):
        raise ValueError("cache_key must be a lowercase SHA-256 hex digest")
    asset_sha256 = payload.get("asset_sha256")
    if (
        not isinstance(asset_sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", asset_sha256) is None
    ):
        raise ValueError("asset_sha256 must be a lowercase SHA-256 hex digest")

    segment_data = payload.get("segment")
    if not isinstance(segment_data, dict):
        raise ValueError("segment must be an object")
    start_ms = segment_data.get("start_ms")
    end_ms = segment_data.get("end_ms")
    if type(start_ms) is not int or type(end_ms) is not int:
        raise ValueError("segment bounds must be integer milliseconds")

    raw_frames = payload.get("frames")
    if not isinstance(raw_frames, list) or not raw_frames:
        raise ValueError("frames must be a non-empty array")
    frames = []
    for raw_frame in raw_frames:
        if not isinstance(raw_frame, dict):
            raise ValueError("each frame must be an object")
        timestamp_ms = raw_frame.get("timestamp_ms")
        raw_vector = raw_frame.get("vector")
        if type(timestamp_ms) is not int:
            raise ValueError("frame timestamp_ms must be an integer")
        if not isinstance(raw_vector, list) or not raw_vector:
            raise ValueError("frame vector must be a non-empty array")
        vector = []
        for value in raw_vector:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("frame vector values must be JSON numbers")
            if not _is_finite_json_number(value):
                raise ValueError("frame vector values must be finite")
            vector.append(float(value))
        frames.append(FrameEmbedding(timestamp_ms=timestamp_ms, vector=tuple(vector)))

    meta = payload.get("embedding_meta")
    if not isinstance(meta, dict):
        raise ValueError("embedding_meta must be an object")
    string_fields = (
        "provider", "model_id", "model_version", "weights_sha256", "dtype",
        "preprocess_version", "sampling_policy", "shot_split_version",
    )
    for field in string_fields:
        if not isinstance(meta.get(field), str):
            raise ValueError(f"embedding_meta.{field} must be a string")
    dimension = meta.get("dimension")
    normalized = meta.get("normalized")
    if type(dimension) is not int:
        raise ValueError("embedding_meta.dimension must be an integer")
    if type(normalized) is not bool:
        raise ValueError("embedding_meta.normalized must be a boolean")

    embedding_meta = EmbeddingMeta(
        provider=meta["provider"],
        model_id=meta["model_id"],
        model_version=meta["model_version"],
        weights_sha256=meta["weights_sha256"],
        dimension=dimension,
        normalized=normalized,
        dtype=meta["dtype"],
        preprocess_version=meta["preprocess_version"],
        sampling_policy=meta["sampling_policy"],
        shot_split_version=meta["shot_split_version"],
    )
    asset_id = payload.get("asset_id")
    if not isinstance(asset_id, str) or not asset_id.strip():
        raise ValueError("asset_id must be a non-empty string")
    segment = SegmentEmbedding(
        asset_id=asset_id,
        segment_start_ms=start_ms,
        segment_end_ms=end_ms,
        kind=payload.get("kind"),
        frames=tuple(frames),
        meta=embedding_meta,
    )
    return segment, asset_sha256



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
        if not isinstance(key, str) or re.fullmatch(r"[0-9a-f]{64}", key) is None:
            raise ValueError("cache key must be a lowercase SHA-256 hex digest")
        return self._namespace_dir() / f"{key}.json"

    def exists(self, key: str) -> bool:
        try:
            return self._path(key).is_file()
        except ValueError:
            return False

    def read(self, key: str) -> Optional[SegmentEmbedding]:
        try:
            path = self._path(key)
        except ValueError:
            return None
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            segment, asset_sha256 = _from_dict(payload)
        except (
            OSError, UnicodeError, ValueError, KeyError, TypeError,
            json.JSONDecodeError,
        ):
            return None
        if payload["cache_key"] != key:
            return None
        recomputed = cache_key(
            asset_sha256=asset_sha256,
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