"""Immutable, project-scoped resource snapshots for deterministic Film Studio rendering."""
from __future__ import annotations

import hashlib
import os
import re
import time
from pathlib import Path
from urllib.parse import unquote

from video_director import film_document as fd
from video_director.film_resource_references import (
    classify_reference,
    discover_html,
    discover_references,
)
from video_director.film_resource_references import source_key as _source_key

# Text formats whose own references join the transitive closure.
_DISCOVER_SUFFIXES = {".html", ".htm", ".css", ".js", ".mjs", ".json"}
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def _safe_error_ref(ref: object) -> str:
    """Return a safe project-relative identifier or a fixed redacted marker."""
    key = _source_key(ref)
    if not key or "\\" in key or key.startswith("//") or _DRIVE_PREFIX.match(key):
        return "<redacted>"
    if _SCHEME.match(key):
        return "<redacted>"
    if any(part == ".." for part in key.replace("\\", "/").split("/")):
        return "<redacted>"
    return key


class ResourceSnapshotError(Exception):
    """A source dependency could not be pinned or changed after it was pinned."""


def _stable_identity(metadata: os.stat_result) -> tuple[int, int, int, int]:
    return (int(metadata.st_dev), int(metadata.st_ino), int(metadata.st_size), int(metadata.st_mtime_ns))


class SceneResourceSnapshot:
    """Copy the transitive local dependency closure and serve only those bytes."""

    def __init__(self, project_id: str, root: Path):
        self.project_id = fd.validate_project_id(project_id)
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=False)
        self.entries: dict[str, Path] = {}
        self.sources: dict[str, dict] = {}
        self.bytes_copied = 0
        self.read_elapsed_ms = 0.0
        self.copy_io_elapsed_ms = 0.0
        self.hash_elapsed_ms = 0.0
        self.started = time.perf_counter()
        self.elapsed_ms = 0.0
        # Project-scoped media roots are invariant for one snapshot lifecycle,
        # so their resolution is reused (see _allowed_media_roots).
        self._media_root_cache: tuple[Path, ...] | None = None
        self._media_root_project_id: str | None = None

    def path_for(self, src: str) -> Path | None:
        return self.entries.get(_source_key(src))

    def _allowed_media_roots(self) -> tuple[Path, ...]:
        """Resolve the allowed media roots once per snapshot/project.

        ``film_document.media_path_for_src`` re-resolves the composer storage
        root, the project root and the two shared libraries on every call.
        Those roots do not change while one snapshot is built, so they are
        resolved here once.  This caches only that root boundary; every
        concrete resource is still resolved and validated individually.
        """
        roots = self._media_root_cache
        if roots is None or self._media_root_project_id != self.project_id:
            roots = tuple(fd._allowed_media_roots(self.project_id))
            self._media_root_project_id = self.project_id
            self._media_root_cache = roots
        return roots

    def _resolve_media_source(self, src: str) -> Path:
        """Resolve one local resource key with ``media_path_for_src`` semantics.

        Mirrors ``film_document.media_path_for_src`` (same rejection rules,
        error codes and messages) but validates the candidate against the
        roots resolved once by ``_allowed_media_roots``.  No per-resource
        outcome is cached: each key is freshly resolved, boundary checked and
        checked for a regular file, so path escape, symlink/junction and
        replacement checks still run for every resource.
        """
        raw = unquote(str(src or "")).strip().split("#", 1)[0]
        if (not raw or raw.startswith(("/", "\\", "//")) or "\\" in raw
                or _SCHEME.match(raw)):
            raise fd.FilmError(
                "INVALID_MEDIA_PATH", "影片素材必须是存储范围内的相对文件路径", 403)
        roots = self._allowed_media_roots()
        resolved = (roots[0] / raw).resolve()
        for allowed in roots:
            try:
                resolved.relative_to(allowed)
                break
            except ValueError:
                continue
        else:
            raise fd.FilmError(
                "MEDIA_PATH_OUTSIDE_ALLOWED_ROOTS",
                "素材路径必须位于当前项目、共享素材库或音频库中，不能跨项目读取",
                403,
            )
        if not resolved.is_file():
            raise fd.FilmError("MEDIA_NOT_FOUND", f"影片素材文件不存在：{raw}", 404)
        return resolved

    def _discover(self, src: str, source_text: str) -> list[str]:
        """Return local child keys using the shared reference grammar.

        External/data references are ignored and never fetched; unsafe or
        unresolvable references fail closed instead of being silently dropped.
        """
        candidates: list[str] = []
        suffix = Path(src).suffix.lower()
        if suffix in {".html", ".htm"}:
            discovery = discover_html(source_text, src)
            if discovery.base_href is not None:
                # A base element changes resolution for every relative reference
                # on the page; the closure and history materializer fail closed,
                # so the live snapshot must use the same policy.
                raise ResourceSnapshotError(
                    f"UNSUPPORTED_BASE in {_safe_error_ref(src)}")
            references = list(discovery.references)
        else:
            references = discover_references(src, source_text)
        for reference in references:
            classified = classify_reference(
                reference.value, self.project_id, src, "/media")
            if classified is None:
                continue
            status, target = classified
            if status == "local":
                if target not in candidates:
                    candidates.append(target)
            elif status == "external":
                continue
            else:
                reason = (
                    "UNSAFE_REFERENCE" if status == "unsafe"
                    else "UNRESOLVABLE_REFERENCE")
                # Never echo raw unsafe targets (drive paths, UNC, file URIs,
                # encoded traversal); the page identifier is bounded/redacted.
                raise ResourceSnapshotError(
                    f"{reason} in {_safe_error_ref(src)}")
        return candidates

    def _copy_one(self, raw_src: str) -> list[str]:
        key = _source_key(raw_src)
        if not key or key in self.entries:
            return []
        try:
            source = self._resolve_media_source(key)
            if source.is_symlink() or not source.is_file():
                raise ResourceSnapshotError(
                    f"resource is not a regular file: {_safe_error_ref(key)}")
            before_path = source.stat()
            destination = self.root / (hashlib.sha256(key.encode("utf-8")).hexdigest() + source.suffix.lower())
            digest = hashlib.sha256()
            copied = 0
            with source.open("rb") as input_stream, destination.open("xb") as output_stream:
                before_fd = os.fstat(input_stream.fileno())
                while True:
                    started = time.perf_counter()
                    chunk = input_stream.read(1024 * 1024)
                    self.read_elapsed_ms += (time.perf_counter() - started) * 1000.0
                    if not chunk:
                        break
                    started = time.perf_counter()
                    output_stream.write(chunk)
                    self.copy_io_elapsed_ms += (time.perf_counter() - started) * 1000.0
                    started = time.perf_counter()
                    digest.update(chunk)
                    self.hash_elapsed_ms += (time.perf_counter() - started) * 1000.0
                    copied += len(chunk)
                started = time.perf_counter()
                output_stream.flush()
                os.fsync(output_stream.fileno())
                self.copy_io_elapsed_ms += (time.perf_counter() - started) * 1000.0
                after_fd = os.fstat(input_stream.fileno())
            after_path = source.stat()
            if (_stable_identity(before_fd) != _stable_identity(after_fd)
                    or _stable_identity(before_path) != _stable_identity(after_path)
                    or copied != int(after_fd.st_size)):
                destination.unlink(missing_ok=True)
                raise ResourceSnapshotError(
                    f"resource changed while snapshotting: {_safe_error_ref(key)}")
            # ``source`` is already the canonical path returned by the
            # resolution above; re-resolving it here only repeated a full
            # path resolution per resource without adding a check.
            source_id = str(source)
            self.entries[key] = destination
            self.sources[key] = {
                "path": source_id,
                "size_bytes": copied,
                "sha256": digest.hexdigest(),
                "identity": _stable_identity(after_fd),
            }
            self.bytes_copied += copied
            if source.suffix.lower() in _DISCOVER_SUFFIXES:
                try:
                    # Discover from the exact copied bytes, never from a later live read.
                    text = destination.read_text(encoding="utf-8")
                except UnicodeDecodeError as exc:
                    raise ResourceSnapshotError(
                        f"scene resource must be UTF-8: {_safe_error_ref(key)}") from exc
                return self._discover(key, text)
            return []
        except fd.FilmError as exc:
            raise ResourceSnapshotError(
                f"resource unavailable: {_safe_error_ref(key)}") from exc

    def build(self, initial_sources: list[str]) -> SceneResourceSnapshot:
        queue = [_source_key(item) for item in initial_sources if _source_key(item)]
        visited: set[str] = set()
        while queue:
            key = queue.pop(0)
            if key in visited:
                continue
            visited.add(key)
            queue.extend(self._copy_one(key))
        self.elapsed_ms = (time.perf_counter() - self.started) * 1000.0
        return self

    def validate_sources(self) -> None:
        """Re-hash original dependencies; stat-only checks are insufficient."""
        for raw_src, record in self.sources.items():
            source = Path(record["path"])
            try:
                digest = hashlib.sha256()
                with source.open("rb") as handle:
                    before = os.fstat(handle.fileno())
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
                    after = os.fstat(handle.fileno())
                current_path = source.stat()
            except OSError as exc:
                raise ResourceSnapshotError(
                    f"resource disappeared before publication: {_safe_error_ref(raw_src)}") from exc
            if (_stable_identity(before) != _stable_identity(after)
                    or _stable_identity(after) != _stable_identity(current_path)
                    or digest.hexdigest() != record["sha256"]):
                raise ResourceSnapshotError(
                    f"resource changed before publication: {_safe_error_ref(raw_src)}")

    def report(self) -> dict:
        return {
            "resource_count": len(self.sources),
            "bytes_copied": self.bytes_copied,
            "read_elapsed_ms": round(self.read_elapsed_ms, 3),
            # Preserve the legacy field's total-build semantics for existing callers.
            "copy_elapsed_ms": round(self.elapsed_ms, 3),
            "copy_io_elapsed_ms": round(self.copy_io_elapsed_ms, 3),
            "hash_elapsed_ms": round(self.hash_elapsed_ms, 3),
            "snapshot_elapsed_ms": round(self.elapsed_ms, 3),
            "resources": [
                {"src": key, "size_bytes": value["size_bytes"], "sha256": value["sha256"]}
                for key, value in sorted(self.sources.items())
            ],
        }
