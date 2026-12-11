# -*- coding: utf-8 -*-
"""Local RN50 frame-aggregate retrieval over the existing FFmpeg shot index."""
from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Mapping, Optional

from .embedding_cache import EmbeddingCache, cache_key
from .embedding_provider import encode_frame_aggregate
from .segment_embedding import text_segment_similarity

_provider_lock = threading.RLock()
_provider_instance = None
_provider_identity = None


def get_configured_provider():
    """Load the selected local model once; absent weights keep the old path intact."""
    global _provider_instance, _provider_identity
    from .chinese_clip_rn50_provider import (
        ChineseClipRN50Provider,
        configured_checkpoint_path,
    )
    from .embedding_provider import get_provider, register_provider

    checkpoint = configured_checkpoint_path()
    try:
        stat = checkpoint.stat()
    except OSError:
        return None
    identity = (str(checkpoint.resolve()), stat.st_size, stat.st_mtime_ns)
    with _provider_lock:
        registered = get_provider("chinese-clip-rn50")
        if registered is not None and _provider_identity == identity:
            return registered
        threads = int(os.environ.get("VIDEO_DIRECTOR_EMBEDDING_THREADS", "8"))
        provider = ChineseClipRN50Provider(checkpoint, threads=threads)
        register_provider("chinese-clip-rn50", provider)
        _provider_instance = provider
        _provider_identity = identity
        return provider


def rank_assets_by_embedding(
    scene_text: str,
    assets: Mapping[str, object],
    *,
    provider=None,
    cache_root: Optional[Path] = None,
) -> list[dict]:
    """Return each asset's best matching indexed shot; never applies a reject threshold."""
    active = provider if provider is not None else get_configured_provider()
    if active is None:
        return []
    from . import asset_catalog, shot_index

    root = Path(cache_root) if cache_root is not None else asset_catalog.library_root()
    cache = EmbeddingCache(root)
    query_vector = active.encode_text(scene_text)
    query_meta = active.fingerprint()
    ranked = []

    for asset_id, asset in assets.items():
        if getattr(asset, "type", "") != "video":
            continue
        source_path = Path(str(getattr(asset, "file", "")))
        if not source_path.is_file():
            continue
        try:
            # Imported Library assets already have a verified, persisted shot-index
            # identity. Reuse it without re-hashing the source for every scene.
            try:
                index = asset_catalog.load_asset_shot_index(str(asset_id))
            except Exception:
                index = None
            if index is None:
                index = shot_index.build_shot_index(source_path, root)
        except (OSError, shot_index.ShotIndexError, asset_catalog.AssetLibraryError):
            continue
        best = None
        for shot in index.shots:
            start_ms = round(shot.start * 1000)
            end_ms = round(shot.end * 1000)
            timestamp_ms = round(shot.keyframe_timestamp * 1000)
            key = cache_key(
                asset_sha256=index.asset_sha256,
                segment_start_ms=start_ms,
                segment_end_ms=end_ms,
                kind="frame_aggregate",
                meta=active.fingerprint(),
            )
            segment = cache.read(key, expected_asset_id=str(asset_id))
            if segment is None:
                segment = encode_frame_aggregate(
                    active,
                    [Path(shot.keyframe_path)],
                    [timestamp_ms],
                    asset_id=str(asset_id),
                    segment_start_ms=start_ms,
                    segment_end_ms=end_ms,
                )
                cache.write(asset_sha256=index.asset_sha256, key=key, segment=segment)
            score = text_segment_similarity(query_vector, query_meta, segment)
            if best is None or score > best["score"]:
                best = {
                    "asset_id": str(asset_id),
                    "score": float(score),
                    "start": float(shot.start),
                    "end": float(shot.end),
                    "segment_index": int(shot.index),
                }
        if best is not None:
            best["provenance"] = {
                "source": "local_embedding",
                "provider": query_meta.provider,
                "model_id": query_meta.model_id,
                "model_version": query_meta.model_version,
                "input_mode": "frame_aggregate",
                "retrieval": "max_similarity_over_cached_shot_midpoints",
                "segment_index": best["segment_index"],
                "segment_start": best["start"],
                "segment_end": best["end"],
            }
            ranked.append(best)
    ranked.sort(key=lambda row: (-row["score"], row["asset_id"]))
    return ranked
