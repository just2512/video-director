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
import os
import re
import stat
import tempfile
import time
from pathlib import Path
from typing import Optional

from .segment_embedding import (
    EmbeddingMeta,
    FrameEmbedding,
    SegmentEmbedding,
    VALID_KINDS,
)

SCHEMA_VERSION = 3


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


def _payload_integrity_sha256(payload: dict) -> str:
    """Hash the canonical cache record, excluding its own integrity field."""
    unsigned = {
        key: value for key, value in payload.items()
        if key != "payload_sha256"
    }
    canonical = json.dumps(
        unsigned,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()



def _to_dict(segment: SegmentEmbedding, *, asset_sha256: str, key: str) -> dict:
    payload = {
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
    payload["payload_sha256"] = _payload_integrity_sha256(payload)
    return payload


def _from_dict(payload: dict) -> tuple[SegmentEmbedding, str]:
    """Parse the schema without coercing malformed JSON values into valid data."""
    if not isinstance(payload, dict):
        raise ValueError("cache payload must be an object")
    if (
        type(payload.get("schema_version")) is not int
        or payload["schema_version"] != SCHEMA_VERSION
    ):
        raise ValueError(f"unsupported schema_version: {payload.get('schema_version')!r}")

    stored_payload_sha256 = payload.get("payload_sha256")
    if (
        not isinstance(stored_payload_sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", stored_payload_sha256) is None
        or _payload_integrity_sha256(payload) != stored_payload_sha256
    ):
        raise ValueError("embedding cache payload integrity check failed")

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



def _is_cache_redirect(path: Path) -> bool:
    """Detect symlinks and Windows reparse points without following them."""
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ValueError(f"cannot safely inspect embedding cache path {path}: {exc}") from exc
    if stat.S_ISLNK(metadata.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if getattr(metadata, "st_file_attributes", 0) & reparse_flag:
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def _ensure_cache_path_has_no_redirects(path: Path) -> None:
    """Reject redirected ancestors before creating, reading, or replacing entries."""
    absolute = Path(os.path.abspath(os.fspath(path)))
    if not absolute.anchor:
        raise ValueError(f"embedding cache path is not absolute: {path}")
    current = Path(absolute.anchor)
    for component in absolute.parts[1:]:
        current = current / component
        if _is_cache_redirect(current):
            raise ValueError(
                f"embedding cache path cannot traverse a symlink or reparse point: {current}"
            )


def _ensure_cache_directory(path: Path) -> None:
    _ensure_cache_path_has_no_redirects(path)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ValueError(f"cannot safely create embedding cache directory {path}: {exc}") from exc
    _ensure_cache_path_has_no_redirects(path)
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise ValueError(f"cannot safely inspect embedding cache directory {path}: {exc}") from exc
    if not stat.S_ISDIR(metadata.st_mode):
        raise ValueError(f"embedding cache namespace is not a regular directory: {path}")


def _ensure_cache_file(path: Path) -> bool:
    """Return whether a regular cache file exists; reject all redirections."""
    _ensure_cache_path_has_no_redirects(path)
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ValueError(f"cannot safely inspect embedding cache file {path}: {exc}") from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"embedding cache entry is not a regular file: {path}")
    return True


def _cache_file_version(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        metadata.st_dev, metadata.st_ino, metadata.st_size,
        metadata.st_mtime_ns, metadata.st_ctime_ns,
    )


def _verify_temp_file_descriptor(path: Path, descriptor: int) -> tuple[int, int, int, int, int]:
    """Require the temp path to resolve to the same regular file as its open fd."""
    _ensure_cache_path_has_no_redirects(path.parent)
    try:
        opened = os.fstat(descriptor)
        current = path.lstat()
    except OSError as exc:
        raise ValueError(f"cannot verify temporary embedding cache file {path}: {exc}") from exc
    opened_version = _cache_file_version(opened)
    current_version = _cache_file_version(current)
    if (
        not stat.S_ISREG(opened.st_mode)
        or not stat.S_ISREG(current.st_mode)
        or opened.st_ino == 0
        or opened_version != current_version
    ):
        raise ValueError(
            "temporary embedding cache path no longer matches its open file descriptor"
        )
    return opened_version


def _verify_cache_file_version(path: Path, expected_version: tuple[int, int, int, int, int]) -> None:
    """Reject a temp path changed after its descriptor was closed and before replace."""
    _ensure_cache_path_has_no_redirects(path.parent)
    try:
        current = path.lstat()
    except OSError as exc:
        raise ValueError(f"cannot verify temporary embedding cache file {path}: {exc}") from exc
    if (
        not stat.S_ISREG(current.st_mode)
        or _cache_file_version(current) != expected_version
    ):
        raise ValueError("temporary embedding cache file changed before publication")


def _atomic_replace_cache_entry(
    source: Path,
    destination: Path,
    *,
    expected_source_version: Optional[tuple[int, int, int, int, int]] = None,
) -> None:
    """Atomically publish a cache entry, retrying transient Windows replace contention."""
    max_attempts = 8 if os.name == "nt" else 1
    for attempt in range(max_attempts):
        if expected_source_version is not None:
            # Recheck on every retry: a transient Windows sharing violation must
            # not turn a replacement temp file into the next published entry.
            _verify_cache_file_version(source, expected_source_version)
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            # Concurrent writers can briefly contend while replacing the same
            # existing file on Windows. Retry only while the destination remains
            # a verified regular file; never retry through a redirected path.
            if os.name != "nt" or attempt + 1 >= max_attempts:
                raise
            _ensure_cache_path_has_no_redirects(destination.parent)
            if not _ensure_cache_file(destination):
                raise
            time.sleep(min(0.005 * (2 ** attempt), 0.08))





def _read_cache_text_verified(path: Path) -> str:
    """Read only the same regular file version validated before and after I/O."""
    _ensure_cache_path_has_no_redirects(path)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("embedding cache entry is not a regular file")
    before_version = (
        before.st_dev, before.st_ino, before.st_size,
        before.st_mtime_ns, before.st_ctime_ns,
    )
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(os.fspath(path), flags)
    try:
        opened = os.fstat(descriptor)
        opened_version = (
            opened.st_dev, opened.st_ino, opened.st_size,
            opened.st_mtime_ns, opened.st_ctime_ns,
        )
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_ino == 0
            or opened_version != before_version
        ):
            raise ValueError("embedding cache path changed while opening")
        _ensure_cache_path_has_no_redirects(path)
        current = path.lstat()
        current_version = (
            current.st_dev, current.st_ino, current.st_size,
            current.st_mtime_ns, current.st_ctime_ns,
        )
        if not stat.S_ISREG(current.st_mode) or current_version != opened_version:
            raise ValueError("embedding cache path changed while reading")
        with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
            descriptor = -1
            content = handle.read()
            after = os.fstat(handle.fileno())
        _ensure_cache_path_has_no_redirects(path)
        current = path.lstat()
        after_version = (
            after.st_dev, after.st_ino, after.st_size,
            after.st_mtime_ns, after.st_ctime_ns,
        )
        current_version = (
            current.st_dev, current.st_ino, current.st_size,
            current.st_mtime_ns, current.st_ctime_ns,
        )
        if (
            not stat.S_ISREG(after.st_mode)
            or not stat.S_ISREG(current.st_mode)
            or after_version != opened_version
            or current_version != opened_version
        ):
            raise ValueError("embedding cache entry changed while reading")
        return content
    finally:
        if descriptor >= 0:
            os.close(descriptor)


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
            return _ensure_cache_file(self._path(key))
        except (OSError, ValueError):
            return False

    def read(
        self, key: str, *, expected_asset_id: Optional[str] = None
    ) -> Optional[SegmentEmbedding]:
        """Read an entry, optionally binding it to the requesting asset identity.

        Content-addressed keys can legitimately collide when two library assets
        contain identical bytes. Callers that resolve a cache entry for a
        specific asset must pass its ID so metadata from the first writer is
        never attributed to the second asset.
        """
        if expected_asset_id is not None and (
            not isinstance(expected_asset_id, str) or not expected_asset_id.strip()
        ):
            raise ValueError("expected_asset_id must be a non-empty string when provided")
        try:
            path = self._path(key)
            if not _ensure_cache_file(path):
                return None
            payload = json.loads(_read_cache_text_verified(path))
            segment, asset_sha256 = _from_dict(payload)
            if expected_asset_id is not None and segment.asset_id != expected_asset_id:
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
        except (
            OSError, UnicodeError, ValueError, KeyError, TypeError,
            json.JSONDecodeError,
        ):
            return None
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

        namespace = self._namespace_dir()
        _ensure_cache_directory(namespace)
        path = self._path(key)
        _ensure_cache_file(path)

        payload = _to_dict(segment, asset_sha256=asset_sha256, key=key)
        serialized = (
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            + chr(10)
        )
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{key}.", suffix=".tmp", dir=namespace
        )
        temporary_path = Path(temporary_name)
        descriptor_open = True
        temporary_file_version: Optional[tuple[int, int, int, int, int]] = None
        try:
            # Validate both identity and file version before writing. A regular
            # replacement is not a reparse point, but it is not the mkstemp file.
            _ensure_cache_path_has_no_redirects(namespace)
            temporary_file_version = _verify_temp_file_descriptor(
                temporary_path, descriptor
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                descriptor_open = False
                stream.write(serialized)
                stream.flush()
                os.fsync(stream.fileno())
                after_version = _verify_temp_file_descriptor(
                    temporary_path, stream.fileno()
                )
                if after_version[:2] != temporary_file_version[:2]:
                    raise ValueError(
                        "temporary embedding cache file identity changed while writing"
                    )
                temporary_file_version = after_version

            # Revalidate the exact file version immediately before publication.
            _ensure_cache_path_has_no_redirects(namespace)
            _ensure_cache_file(path)
            _verify_cache_file_version(temporary_path, temporary_file_version)
            _atomic_replace_cache_entry(
                temporary_path,
                path,
                expected_source_version=temporary_file_version,
            )
        finally:
            if descriptor_open:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass
