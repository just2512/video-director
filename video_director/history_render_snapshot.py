"""Strictly read-only render-dependency snapshot of one saved History version.

A saved Project History version already records content-addressed bytes for the
complete local dependency closure of ``film.html``.  This module materializes
that closure -- seeded from caller-supplied clip sources -- into an isolated
temporary directory and exposes the tiny interface the Renderer already uses
(``path_for``/``validate_sources``/``report``), so a future historical capture
adapter can render version A without reading the current workspace.

Every byte comes from :func:`history_read_service.read_version_file` for the
requested version.  There is no live-project fallback, no ``media_path_for_src``
call, no download and no write to the project or to History: the only writes
are the snapshot files under a fresh unique directory inside ``temp_root``.
Dependency discovery reuses the runtime URL resolver and the existing HTML/CSS
regular expressions, so it cannot drift from ``SceneResourceSnapshot``.

Fail-closed cases raise :class:`HistoryRenderSnapshotError` with a stable
``code``: an unsafe reference, an unrecorded reference, a missing/corrupt CAS
object, a link/reparse point, invalid UTF-8 HTML/CSS or a dependency cycle.
External URLs are never downloaded; they are reported as external.
"""
from __future__ import annotations

import hashlib
import html
import logging
import os
import posixpath
import re
import shutil
import stat
import tempfile
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Self
from urllib.parse import parse_qs, unquote, urlsplit

from video_director import film_document as fd
from video_director import history_read_service as read_service
from video_director import project_history as history_store
from video_director.film_resource_snapshot import ResourceSnapshotError, _source_key
from video_director.film_scene_runtime import (
    _CSS_IMPORT_RE,
    _CSS_URL_RE,
    _asset_url,
)

_VERSION_ID = re.compile(r"[0-9a-f]{40}")
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_SAFE_SUFFIX = re.compile(r"\.[a-z0-9]{1,12}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_TEXT_SUFFIXES = frozenset({".html", ".htm", ".css"})
_TEMP_PREFIX = "history-render-snapshot-"
_ROUTE = "/history-render-snapshot"
_ASSET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,127}$")
_ASSET_REF_PREFIX = "asset-id/"
_POINTER_KINDS = frozenset({"object", "media"})
_IMAGE_SET_RE = re.compile(r"(?:-webkit-)?image-set\(\s*([^)]*)\)", re.IGNORECASE | re.DOTALL)
_QUOTED_RE = re.compile(r"(['\"])(.*?)\1", re.DOTALL)
# Only real resource-bearing tags/attributes: navigation (a/area/form) and
# script/string contents are deliberately excluded.
_TAG_RESOURCE_ATTRS: dict[str, tuple[str, ...]] = {
    "audio": ("src",),
    "embed": ("src",),
    "iframe": ("src",),
    "image": ("href", "xlink:href"),
    "img": ("src", "data-src"),
    "input": ("src",),
    "link": ("href",),
    "object": ("data",),
    "script": ("src",),
    "source": ("src",),
    "track": ("src",),
    "use": ("href", "xlink:href"),
    "video": ("src", "poster"),
}
_SRCSET_TAGS = frozenset({"img", "source"})
_REPO_ROOT = Path(__file__).resolve().parent.parent
_REPARSE_POINT_ATTRIBUTE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

logger = logging.getLogger(__name__)


class HistoryRenderSnapshotError(ResourceSnapshotError):
    """A historical render snapshot could not be built or trusted.

    Subclasses :class:`film_resource_snapshot.ResourceSnapshotError` on purpose:
    ``film_render`` catches exactly that class around ``validate_sources`` and
    maps it to a 409 RESOURCE_REVISION_CONFLICT, so an unrelated exception here
    would surface as a 500.

    ``code`` is a stable machine-readable reason; ``ref`` is the offending
    project-relative reference (or version id) and ``discovered_from`` is the
    page that referenced it, when known.  No absolute user project path is
    included in the message.
    """

    def __init__(self, code: str, message: str, *, ref: str | None = None,
                 discovered_from: str | None = None):
        super().__init__(message)
        self.code = code
        self.ref = ref
        self.discovered_from = discovered_from


def _is_linked(metadata: os.stat_result) -> bool:
    if stat.S_ISLNK(metadata.st_mode):
        return True
    return bool(int(getattr(metadata, "st_file_attributes", 0) or 0)
                & _REPARSE_POINT_ATTRIBUTE)


def _within(path: Path, root: Path) -> bool:
    """True when ``path`` is ``root`` or below it (Windows case-insensitive)."""
    try:
        path.relative_to(root)
        return True
    except ValueError:
        pass
    if os.name == "nt":
        path_text = str(path).casefold()
        root_text = str(root).casefold()
        return path_text == root_text or path_text.startswith(root_text + os.sep)
    return False


def _materialized_name(ref: str) -> str:
    """Deterministic, collision-free file name; never derived from a path."""
    suffix = Path(ref).suffix.lower()
    if not _SAFE_SUFFIX.fullmatch(suffix):
        suffix = ""
    return hashlib.sha256(ref.encode("utf-8")).hexdigest() + suffix


def _unsafe_ref(page_src: str, reason: str) -> HistoryRenderSnapshotError:
    """Typed failure that never echoes the offending reference.

    The caller-supplied value may be an absolute, UNC, drive or file/URI form
    -- including a percent-encoded one that only becomes a drive path after
    unquoting -- so it is deliberately dropped from ``ref`` and the message.
    """
    return HistoryRenderSnapshotError(
        "UNSAFE_REFERENCE",
        f"unsafe render dependency ({reason}) in {page_src}",
        ref=None, discovered_from=page_src,
    )


def _safe_local_key(key: str, page_src: str) -> str:
    """Reject a resolved key that is still an absolute/UNC/URI reference.

    ``_asset_url``/``_source_key`` unquote percent-encoded input, so a form
    like ``C%3A/Users/...`` is only visibly a drive path after resolution.
    """
    if "\\" in key:
        raise _unsafe_ref(page_src, "backslash")
    if key.startswith("//"):
        raise _unsafe_ref(page_src, "UNC")
    if _DRIVE_PREFIX.match(key):
        raise _unsafe_ref(page_src, "drive")
    if key.startswith("/"):
        raise _unsafe_ref(page_src, "absolute path")
    if _SCHEME.match(key):
        raise _unsafe_ref(page_src, "URI")
    return key


def _classify_reference(value: str, page_src: str, project_id: str):
    """Classify one HTML/CSS reference.

    Returns ``("local", key)``, ``("external", raw)`` or ``None`` for a
    non-resource fragment.  Everything the canonical resolver cannot turn into
    a safe project-relative local key (traversal, drive, UNC, backslash, a
    malformed URI) fails closed instead of being silently dropped or treated
    as external.
    """
    raw = html.unescape(str(value or "")).strip()
    if not raw or raw.startswith("#"):
        return None
    # Check the unquoted form too: ``C%3A/...`` and ``%2F%2Fserver`` are
    # absolute/UNC only after percent-decoding, and the raw form must never be
    # echoed in an error.
    unquoted = unquote(raw)
    if "\\" in unquoted:
        raise _unsafe_ref(page_src, "backslash")
    if unquoted.startswith("//"):
        raise _unsafe_ref(page_src, "UNC")
    if _DRIVE_PREFIX.match(unquoted):
        raise _unsafe_ref(page_src, "drive")
    unquoted_scheme = _SCHEME.match(unquoted)
    if unquoted_scheme and unquoted_scheme.group(0).lower() == "file:":
        raise _unsafe_ref(page_src, "file URI")
    rewritten = _asset_url(raw, project_id, page_src, _ROUTE)
    if rewritten:
        sources = parse_qs(urlsplit(rewritten).query).get("src") or []
        if sources:
            key = _source_key(sources[0])
            if key:
                return ("local", _safe_local_key(key, page_src))
    scheme = _SCHEME.match(raw)
    if scheme:
        if raw.split(":", 1)[0].lower() == "file":
            raise _unsafe_ref(page_src, "file URI")
        return ("external", raw)
    raise _unsafe_ref(page_src, "unresolved local path")


def _srcset_urls(value: str) -> list[str]:
    """Extract candidate URLs from ``srcset`` without guessing at data URLs."""
    text = str(value or "").strip()
    if not text:
        return []
    if "data:" in text.lower():
        # A data URL may contain commas; keep only the data payload(s) so a
        # comma split cannot fabricate a local reference.
        return re.findall(r"data:[^\s]+", text)
    urls: list[str] = []
    for candidate in text.split(","):
        candidate = candidate.strip()
        if candidate:
            urls.append(candidate.split()[0])
    return urls


class _HtmlResourceParser(HTMLParser):
    """Collect only real resource references; never navigation or script text."""

    def __init__(self, page_src: str):
        super().__init__(convert_charrefs=False)
        self.page_src = page_src
        self.values: list[str] = []
        self._style_chunks: list[str] | None = None

    def _add_tag(self, tag: str, attrs) -> None:
        attributes = {name.lower(): value for name, value in attrs
                      if value is not None}
        if tag == "base":
            if attributes.get("href") is not None:
                raise HistoryRenderSnapshotError(
                    "UNSUPPORTED_BASE",
                    f"<base href> changes scene resolution: {self.page_src}",
                    ref="<base>", discovered_from=self.page_src)
            return
        for name in _TAG_RESOURCE_ATTRS.get(tag, ()):
            value = attributes.get(name)
            if value is not None:
                self.values.append(value)
        if tag in _SRCSET_TAGS:
            srcset = attributes.get("srcset")
            if srcset is not None:
                self.values.extend(_srcset_urls(srcset))
        style = attributes.get("style")
        if style is not None:
            self.values.extend(_discover_css(style))

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "style":
            self._style_chunks = []
            return
        self._add_tag(tag, attrs)

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        if tag == "style":
            self._style_chunks = None
            return
        self._add_tag(tag, attrs)

    def handle_endtag(self, tag):
        if tag.lower() != "style" or self._style_chunks is None:
            return
        chunks, self._style_chunks = self._style_chunks, None
        if chunks:
            self.values.extend(_discover_css("".join(chunks)))

    def handle_data(self, data):
        if self._style_chunks is not None:
            self._style_chunks.append(data)

    def handle_entityref(self, name):
        if self._style_chunks is not None:
            self._style_chunks.append(f"&{name};")

    def handle_charref(self, name):
        if self._style_chunks is not None:
            self._style_chunks.append(f"&#{name};")


def _discover_html(source_text: str, page_src: str) -> list[str]:
    parser = _HtmlResourceParser(page_src)
    parser.feed(source_text)
    parser.close()
    return parser.values


def _discover_css(source_text: str) -> list[str]:
    values = [match.group(2) for match in _CSS_URL_RE.finditer(source_text)]
    values.extend(match.group(3) for match in _CSS_IMPORT_RE.finditer(source_text))
    for match in _IMAGE_SET_RE.finditer(source_text):
        values.extend(quoted.group(2)
                      for quoted in _QUOTED_RE.finditer(match.group(1)))
    return values


def _discover(ref: str, text: str) -> list[str]:
    suffix = Path(ref).suffix.lower()
    if suffix in {".html", ".htm"}:
        return _discover_html(text, ref)
    if suffix == ".css":
        return _discover_css(text)
    return []


def _assert_acyclic(edges: dict[str, set[str]]) -> None:
    """Fail closed when the local dependency graph contains a cycle."""
    state: dict[str, int] = {}
    for start in sorted(edges):
        if state.get(start):
            continue
        state[start] = 1
        stack: list[tuple[str, object]] = [
            (start, iter(sorted(edges.get(start, ()))))]
        path = [start]
        while stack:
            node, children = stack[-1]
            descended = False
            for child in children:  # type: ignore[union-attr]
                child_state = state.get(child, 0)
                if child_state == 0:
                    state[child] = 1
                    stack.append((child, iter(sorted(edges.get(child, ())))))
                    path.append(child)
                    descended = True
                    break
                if child_state == 1:
                    cycle = path[path.index(child):] + [child]
                    raise HistoryRenderSnapshotError(
                        "DEPENDENCY_CYCLE",
                        "render dependency cycle: " + " -> ".join(cycle),
                        ref=child,
                    )
            if not descended:
                state[node] = 2
                stack.pop()
                path.pop()


def _write_exclusive(destination: Path, data: bytes) -> None:
    """Write a fresh file only: never overwrite, flush and fsync the bytes."""
    with destination.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _validate_temp_root(temp_root: object, project_root: Path) -> Path:
    try:
        candidate = Path(temp_root)
    except TypeError:
        raise HistoryRenderSnapshotError(
            "UNSAFE_TEMP_ROOT", "temp_root must be a filesystem path") from None
    try:
        if not candidate.is_absolute():
            candidate = candidate.resolve()
        metadata = candidate.lstat()
    except OSError as exc:
        raise HistoryRenderSnapshotError(
            "UNSAFE_TEMP_ROOT", "temp_root is missing or unreadable") from exc
    if _is_linked(metadata) or not stat.S_ISDIR(metadata.st_mode):
        raise HistoryRenderSnapshotError(
            "UNSAFE_TEMP_ROOT", "temp_root is a link, reparse point or not a directory")
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise HistoryRenderSnapshotError(
            "UNSAFE_TEMP_ROOT", "cannot resolve temp_root") from exc
    if _within(resolved, _REPO_ROOT):
        raise HistoryRenderSnapshotError(
            "UNSAFE_TEMP_ROOT", "temp_root must not be inside the repository")
    if _within(resolved, project_root):
        raise HistoryRenderSnapshotError(
            "UNSAFE_TEMP_ROOT",
            "temp_root must not be inside the project or its History store")
    run_temp = os.environ.get("VIDEO_DIRECTOR_RUN_TEMP")
    if run_temp:
        try:
            run_root = Path(run_temp).resolve()
        except OSError as exc:
            raise HistoryRenderSnapshotError(
                "UNSAFE_TEMP_ROOT",
                "cannot resolve VIDEO_DIRECTOR_RUN_TEMP") from exc
        if not _within(resolved, run_root):
            raise HistoryRenderSnapshotError(
                "UNSAFE_TEMP_ROOT",
                "temp_root must stay inside VIDEO_DIRECTOR_RUN_TEMP")
    return resolved


class HistoryRenderSnapshot:
    """Materialized, immutable render dependencies of one saved version."""

    def __init__(self, project_id: str, version_id: str, temp_root: object):
        try:
            self.project_id = fd.validate_project_id(project_id)
        except (TypeError, ValueError, fd.FilmError) as exc:
            raise HistoryRenderSnapshotError(
                "INVALID_PROJECT", f"invalid project id: {exc}") from None
        if not isinstance(version_id, str) or not _VERSION_ID.fullmatch(version_id):
            raise HistoryRenderSnapshotError(
                "INVALID_VERSION", f"invalid version id: {version_id!r}")
        self.version_id = version_id
        try:
            # Read-only resolution: never create the storage root or project
            # directory while constructing a snapshot.  The History helper
            # verifies the existing project directory without following links.
            project_root = history_store._project_root(
                self.project_id, create=False)
        except (history_store.HistoryError, OSError):
            # The cause may embed the absolute storage path; keep the typed
            # message project-relative and path-free.
            raise HistoryRenderSnapshotError(
                "VERSION_UNREADABLE",
                "cannot resolve the project root for this project") from None
        self.temp_root = _validate_temp_root(temp_root, project_root)
        self._root: Path | None = None
        self._files: dict[str, Path] = {}
        self._records: dict[str, dict] = {}
        self._external: set[tuple[str, str]] = set()
        self._bytes = 0
        self._elapsed_ms = 0.0
        self._cleaned = False
        self._manifest: dict | None = None

    # ------------------------------------------------------------- public API

    @property
    def root(self) -> Path | None:
        return self._root

    def _lookup_key(self, raw_path: str) -> str | None:
        """Normalize a renderer ref to a materialized key, or None.

        The renderer's ``_source_key`` (unquote + strip ``#fragment``) is the
        base contract.  A cache-busting query, ``./`` and internal ``..``
        spellings are additionally folded to the canonical project-relative
        key produced during discovery; an unknown form is never resolved
        against the live workspace.
        """
        key = _source_key(raw_path)
        if key in self._files:
            return key
        without_query = key.split("?", 1)[0]
        if without_query in self._files:
            return without_query
        candidate = posixpath.normpath(without_query)
        if candidate in self._files:
            return candidate
        if without_query.startswith("/"):
            root_relative = posixpath.normpath(without_query.lstrip("/"))
            if root_relative in self._files:
                return root_relative
        return None

    def path_for(self, raw_path: str) -> Path | None:
        """Renderer-compatible lookup; ``#t=...`` is ignored like the renderer."""
        key = self._lookup_key(raw_path)
        return self._files[key] if key is not None else None

    def validate_sources(self) -> None:
        """Re-hash the materialized bytes; the snapshot must stay immutable."""
        if self._cleaned or self._root is None:
            raise HistoryRenderSnapshotError(
                "SNAPSHOT_CLEANED", "snapshot has already been cleaned up")
        self._assert_root_owned()
        for ref, record in sorted(self._records.items()):
            path = self._files[ref]
            try:
                metadata = path.lstat()
            except OSError as exc:
                raise HistoryRenderSnapshotError(
                    "SNAPSHOT_CORRUPT", f"snapshot object is missing: {ref}",
                    ref=ref) from exc
            if _is_linked(metadata) or not stat.S_ISREG(metadata.st_mode):
                raise HistoryRenderSnapshotError(
                    "SNAPSHOT_CORRUPT",
                    f"snapshot object is a link or not a regular file: {ref}",
                    ref=ref)
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise HistoryRenderSnapshotError(
                    "SNAPSHOT_CORRUPT", f"snapshot object is unreadable: {ref}",
                    ref=ref) from exc
            if (len(data) != record["size_bytes"]
                    or hashlib.sha256(data).hexdigest() != record["sha256"]):
                raise HistoryRenderSnapshotError(
                    "SNAPSHOT_CORRUPT",
                    f"snapshot object changed after materialization: {ref}",
                    ref=ref)

    def report(self) -> dict:
        """Deterministic metadata; never contains an absolute project path.

        The ``bytes_copied``/``copy_elapsed_ms``/``snapshot_elapsed_ms`` and
        ``resources`` fields mirror ``SceneResourceSnapshot.report()`` so the
        existing render/QC report consumer can read this snapshot unchanged.
        """
        return {
            "project_id": self.project_id,
            "version_id": self.version_id,
            "resource_count": len(self._records),
            "bytes": self._bytes,
            "bytes_copied": self._bytes,
            "copy_elapsed_ms": round(self._elapsed_ms, 3),
            "snapshot_elapsed_ms": round(self._elapsed_ms, 3),
            "resources": [
                {
                    "src": ref,
                    "size_bytes": record["size_bytes"],
                    "sha256": record["sha256"],
                }
                for ref, record in sorted(self._records.items())
            ],
            "external": [
                {"ref": ref, "discovered_from": page}
                for ref, page in sorted(self._external)
            ],
        }

    def cleanup(self) -> None:
        """Remove only this snapshot's own temp directory; idempotent."""
        if self._cleaned:
            return
        root = self._root
        if root is None:
            self._cleaned = True
            return
        try:
            if not os.path.lexists(root):
                self._cleaned = True
                return
            metadata = root.lstat()
            if root.parent.resolve() != self.temp_root \
                    or not root.name.startswith(_TEMP_PREFIX):
                raise HistoryRenderSnapshotError(
                    "CLEANUP_UNSAFE",
                    "refusing to remove a directory that is not this snapshot")
            if _is_linked(metadata):
                # A swapped link is removed as a link, never followed.
                try:
                    os.unlink(root)
                except OSError:
                    os.rmdir(root)
            elif stat.S_ISDIR(metadata.st_mode):
                shutil.rmtree(root)
            else:
                raise HistoryRenderSnapshotError(
                    "CLEANUP_UNSAFE", "snapshot root is not a directory")
        except HistoryRenderSnapshotError:
            raise
        except OSError as exc:
            raise HistoryRenderSnapshotError(
                "CLEANUP_FAILED", "snapshot cleanup failed") from exc
        self._cleaned = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        try:
            self.cleanup()
        except HistoryRenderSnapshotError as cleanup_error:
            if exc_type is None:
                raise
            logger.warning(
                "historical render snapshot cleanup failed "
                f"(code={cleanup_error.code}); preserving the original exception")
        return False

    # -------------------------------------------------------------- internals

    def _assert_root_owned(self) -> None:
        root = self._root
        if root is None:
            raise HistoryRenderSnapshotError(
                "SNAPSHOT_CLEANED", "snapshot has no temp directory")
        try:
            metadata = root.lstat()
        except OSError as exc:
            raise HistoryRenderSnapshotError(
                "SNAPSHOT_CORRUPT", "snapshot directory is missing") from exc
        if (_is_linked(metadata) or not stat.S_ISDIR(metadata.st_mode)
                or root.parent.resolve() != self.temp_root):
            raise HistoryRenderSnapshotError(
                "SNAPSHOT_CORRUPT", "snapshot directory is not the owned temp directory")

    def _create_root(self) -> Path:
        try:
            root = Path(tempfile.mkdtemp(prefix=_TEMP_PREFIX, dir=str(self.temp_root)))
        except OSError as exc:
            raise HistoryRenderSnapshotError(
                "TEMP_CREATE_FAILED", "cannot create snapshot directory") from exc
        # Record ownership before verifying: if verification fails, the build
        # failure handler's cleanup() must still be able to remove this
        # just-created directory.
        self._root = root
        try:
            metadata = root.lstat()
        except OSError as exc:
            raise HistoryRenderSnapshotError(
                "UNSAFE_TEMP_ROOT", "cannot verify snapshot directory") from exc
        if _is_linked(metadata) or not stat.S_ISDIR(metadata.st_mode):
            raise HistoryRenderSnapshotError(
                "UNSAFE_TEMP_ROOT", "snapshot directory is a link or not a directory")
        return root

    def _read(self, ref: str) -> dict:
        manifest = self._manifest
        if not isinstance(manifest, dict):
            raise HistoryRenderSnapshotError(
                "VERSION_UNREADABLE", "version manifest was not loaded", ref=ref)
        try:
            # One validated manifest per build; this private call performs the
            # same path/CAS/link/size/SHA checks without reloading the version.
            return read_service._read_version_file(
                self.project_id, manifest, ref)
        except read_service.HistoryReadError as exc:
            message = str(exc)
            if "not recorded in this version" in message:
                code = "UNRECORDED_REFERENCE"
            elif "not a safe project-relative path" in message:
                code = "UNSAFE_REFERENCE"
            elif "aliases its CAS digest" in message or "mismatch" in message:
                code = "CORRUPT_OBJECT"
            elif "is a link" in message:
                code = "UNSAFE_LINK"
            elif "missing" in message:
                code = "MISSING_OBJECT"
            elif "invalid version" in message or "not pinned" in message \
                    or "format" in message or "initialize" in message:
                code = "VERSION_UNREADABLE"
            else:
                code = "READ_FAILED"
            # The underlying OSError text can embed the absolute CAS path.
            # Classify it, but do not echo it into the surfaced message.
            raise HistoryRenderSnapshotError(
                code, f"cannot read historical render dependency: {ref}",
                ref=ref) from exc

    def _read_asset(self, ref: str, entry: dict) -> dict:
        """Read one B2 asset_id entry's historical bytes via the formal CAS API.

        The bytes are always version-pinned CAS content from
        ``ProjectVersionStore.read_asset_bytes(version_id, asset_id)``; this
        path never consults the live Asset Catalog or Library files.  The
        manifest metadata is re-validated against the returned bytes by
        ``_validate_entry``.
        """
        asset_id = entry.get("asset_id")
        if not isinstance(asset_id, str) or not _ASSET_ID_RE.fullmatch(asset_id):
            raise HistoryRenderSnapshotError(
                "CORRUPT_MANIFEST",
                "asset manifest entry has an invalid asset_id",
                ref=self.version_id)
        if ref != f"{_ASSET_REF_PREFIX}{asset_id}":
            raise HistoryRenderSnapshotError(
                "CORRUPT_MANIFEST",
                "asset manifest entry ref does not match its asset_id",
                ref=ref)
        kind = entry.get("kind")
        if kind not in _POINTER_KINDS:
            raise HistoryRenderSnapshotError(
                "CORRUPT_MANIFEST",
                "asset manifest entry has an invalid kind",
                ref=ref)
        try:
            from video_director.project_version_store import ProjectVersionStore
            reader = getattr(ProjectVersionStore(self.project_id),
                             "read_asset_bytes", None)
            if not callable(reader):
                raise TypeError("read_asset_bytes is not available")
            data = reader(self.version_id, asset_id)
        except Exception as exc:
            text = str(exc).lower()
            code = (
                "MISSING_OBJECT"
                if "missing" in text or "缺失" in text or "not found" in text
                else "CORRUPT_OBJECT"
            )
            raise HistoryRenderSnapshotError(
                code, f"cannot read historical asset: {asset_id}",
                ref=ref) from exc
        if not isinstance(data, bytes):
            raise HistoryRenderSnapshotError(
                "CORRUPT_OBJECT", "historical asset bytes are invalid",
                ref=ref)
        return {
            "ref": ref,
            "kind": kind,
            "sha256": entry.get("sha256"),
            "size_bytes": entry.get("size_bytes"),
            "data": data,
        }

    def _validate_entry(self, ref: str, entry: dict, file_record: dict) -> bytes:
        if not isinstance(entry, dict) or entry.get("ref") != ref:
            raise HistoryRenderSnapshotError(
                "CORRUPT_MANIFEST", "manifest entry does not match its reference",
                ref=ref)
        expected_sha = entry.get("sha256")
        expected_size = entry.get("size_bytes")
        if not isinstance(expected_sha, str) or not _HEX64.fullmatch(expected_sha) \
                or not isinstance(expected_size, int) or expected_size < 0:
            raise HistoryRenderSnapshotError(
                "CORRUPT_MANIFEST", "manifest entry has an invalid digest or size",
                ref=ref)
        data = file_record.get("data")
        if (file_record.get("ref") != ref
                or file_record.get("kind") != entry.get("kind")
                or file_record.get("sha256") != expected_sha
                or file_record.get("size_bytes") != expected_size
                or not isinstance(data, bytes)
                or len(data) != expected_size
                or hashlib.sha256(data).hexdigest() != expected_sha):
            raise HistoryRenderSnapshotError(
                "CORRUPT_OBJECT", "historical bytes do not match the manifest entry",
                ref=ref)
        return data

    def _materialize(self, ref: str, data: bytes, sha256: str, root: Path) -> Path:
        destination = root / _materialized_name(ref)
        if os.path.lexists(destination):
            raise HistoryRenderSnapshotError(
                "TEMP_TARGET_EXISTS",
                "refusing to overwrite an existing snapshot object", ref=ref)
        try:
            _write_exclusive(destination, data)
        except OSError as exc:
            raise HistoryRenderSnapshotError(
                "WRITE_FAILED", f"cannot write snapshot object: {ref}",
                ref=ref) from exc
        try:
            metadata = destination.lstat()
            written = destination.read_bytes()
        except OSError as exc:
            raise HistoryRenderSnapshotError(
                "WRITE_FAILED", f"cannot verify snapshot object: {ref}",
                ref=ref) from exc
        if (_is_linked(metadata) or not stat.S_ISREG(metadata.st_mode)
                or len(written) != len(data)
                or hashlib.sha256(written).hexdigest() != sha256):
            raise HistoryRenderSnapshotError(
                "WRITE_FAILED", f"snapshot object failed re-verification: {ref}",
                ref=ref)
        return destination

    def _verify_film_provenance(self, text: str, entry: dict) -> None:
        """The historical film.html must be the one the manifest describes."""
        manifest = self._manifest or {}
        expected_revision = manifest.get("film_revision")
        if (not isinstance(expected_revision, str)
                or fd.revision_of(text) != expected_revision):
            raise HistoryRenderSnapshotError(
                "FILM_PROVENANCE",
                "historical film.html revision does not match the version manifest",
                ref=fd.FILM_NAME)
        expected_sha = manifest.get("film_sha256")
        if expected_sha is not None and expected_sha != entry.get("sha256"):
            raise HistoryRenderSnapshotError(
                "FILM_PROVENANCE",
                "historical film.html digest does not match the version manifest",
                ref=fd.FILM_NAME)

    def _build(self, initial_sources) -> HistoryRenderSnapshot:
        started = time.perf_counter()
        if initial_sources is None or isinstance(initial_sources, (str, bytes)):
            raise HistoryRenderSnapshotError(
                "INVALID_INPUT", "initial_sources must be a list of source paths")
        try:
            manifest = read_service.read_manifest(self.project_id, self.version_id)
        except read_service.HistoryReadError as exc:
            # The cause can carry an absolute History/CAS path; only the version
            # id (a plain digest) is safe to surface.
            raise HistoryRenderSnapshotError(
                "VERSION_UNREADABLE",
                "cannot read the requested History version",
                ref=self.version_id) from exc
        entries = manifest.get("entries") if isinstance(manifest, dict) else None
        if not isinstance(entries, list):
            raise HistoryRenderSnapshotError(
                "CORRUPT_MANIFEST", "version manifest has no entry list",
                ref=self.version_id)
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("ref"), str):
                raise HistoryRenderSnapshotError(
                    "CORRUPT_MANIFEST", "version manifest has an invalid entry",
                    ref=self.version_id)
            entry_type = entry.get("entry_type", "project_file")
            if entry_type not in {"project_file", "asset_id"}:
                raise HistoryRenderSnapshotError(
                    "CORRUPT_MANIFEST", "version manifest has an invalid entry type",
                    ref=self.version_id)
        entries_by_ref = {entry["ref"]: entry for entry in entries}
        if fd.FILM_NAME not in entries_by_ref:
            # read_manifest validates tree/manifest agreement but does not
            # require the render root; a version without it cannot be rendered
            # or provenance-checked, so fail closed here.
            raise HistoryRenderSnapshotError(
                "CORRUPT_MANIFEST",
                "version manifest does not record the render root film.html",
                ref=fd.FILM_NAME)
        self._manifest = manifest

        for item in initial_sources:
            reference = _classify_reference(item, fd.FILM_NAME, self.project_id)
            if reference is None:
                continue
            relation, target = reference
            if relation == "external":
                self._external.add((target, fd.FILM_NAME))
                continue
            if target not in entries_by_ref:
                raise HistoryRenderSnapshotError(
                    "UNRECORDED_REFERENCE",
                    f"initial source is not recorded in this History version: {target}",
                    ref=target)
        # film.html is the render root: the full-manifest pass below always
        # materializes and provenance-checks it, even when no caller asks.

        root = self._create_root()
        texts: dict[str, str] = {}
        # A saved version's manifest already records the complete render
        # dependency closure. Materialize every entry -- not just the subset
        # HTML/CSS discovery can see -- so JS modules, srcset/image-set targets
        # and any other saved renderer dependency are served from this snapshot.
        for ref in sorted(entries_by_ref):
            entry = entries_by_ref[ref]
            if entry.get("entry_type") == "asset_id":
                file_record = self._read_asset(ref, entry)
            else:
                file_record = self._read(ref)
            data = self._validate_entry(ref, entry, file_record)
            suffix = Path(ref).suffix.lower()
            text: str | None = None
            if suffix in _TEXT_SUFFIXES:
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise HistoryRenderSnapshotError(
                        "INVALID_UTF8",
                        f"scene resource must be UTF-8: {ref}",
                        ref=ref) from exc
                texts[ref] = text
            if ref == fd.FILM_NAME:
                if text is None:
                    raise HistoryRenderSnapshotError(
                        "FILM_PROVENANCE",
                        "historical film.html is not UTF-8 text",
                        ref=fd.FILM_NAME)
                self._verify_film_provenance(text, entry)
            destination = self._materialize(ref, data, entry["sha256"], root)
            self._files[ref] = destination
            self._records[ref] = {
                "size_bytes": entry["size_bytes"],
                "sha256": entry["sha256"],
            }
            self._bytes += entry["size_bytes"]

        # Discovery validates the local graph (and reports external refs); it
        # never seeds materialization. Navigation and script text are excluded
        # by the tag-aware parser, so they cannot fail a valid render.
        edges: dict[str, set[str]] = {}
        for ref in sorted(texts):
            children = edges.setdefault(ref, set())
            for value in _discover(ref, texts[ref]):
                reference = _classify_reference(value, ref, self.project_id)
                if reference is None:
                    continue
                relation, target = reference
                if relation == "external":
                    self._external.add((target, ref))
                    continue
                if target not in entries_by_ref:
                    raise HistoryRenderSnapshotError(
                        "UNRECORDED_REFERENCE",
                        "discovered reference is not recorded in this History "
                        f"version: {target}",
                        ref=target, discovered_from=ref)
                children.add(target)
        _assert_acyclic(edges)
        self._elapsed_ms = (time.perf_counter() - started) * 1000.0
        return self


def build_history_render_snapshot(
    project_id: str,
    version_id: str,
    initial_sources,
    temp_root: object,
) -> HistoryRenderSnapshot:
    """Materialize one saved version's render closure under ``temp_root``.

    On any failure the partially written temp directory is removed before the
    typed :class:`HistoryRenderSnapshotError` is re-raised.
    """
    snapshot = HistoryRenderSnapshot(project_id, version_id, temp_root)
    try:
        return snapshot._build(initial_sources)
    except BaseException:
        try:
            snapshot.cleanup()
        except HistoryRenderSnapshotError as cleanup_error:
            logger.warning(
                "historical render snapshot cleanup after build failure failed "
                f"(code={cleanup_error.code})")
        raise
