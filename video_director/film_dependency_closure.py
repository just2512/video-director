"""Read-only dependency closure and asset graph for a FilmDocument project.

B1 of the capability-enhancement plan (§5.5).  ``SceneResourceSnapshot`` keeps
owning render-time immutable copies of the closure; this module only *reports*
which project-local files a film version depends on, with content identity,
missing-resource diagnostics and explicit external/unresolved classification.

Guarantees:
- No writes: every path is opened read-only; nothing is copied or created.
- The shared resource-reference grammar (``film_resource_references``) is the
  only HTML/CSS/JS/JSON reference parser; closure-specific policy is applied on
  top of its classification.
- Paths are restricted by ``film_document.media_path_for_src`` (project root,
  shared asset library, audio library).  Traversal and cross-project reads are
  rejected as ``UNRESOLVED``.
- A file that changes while being hashed is reported ``UNKNOWN`` instead of a
  fabricated stable digest.
- Asset Graph nodes separate business identity (``asset_id``), content
  identity (full SHA-256) and mutable location (project-relative key or catalog
  storage scope).  Absolute paths and media bytes are never emitted.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from video_director import asset_catalog, config
from video_director import film_document as fd
from video_director import film_resource_references as resource_references

_CLOSURE_ROUTE = "/closure"

# Reference kinds whose content can itself reference further local files.
_DISCOVER_SUFFIXES = {".html", ".htm", ".css", ".js", ".mjs", ".json"}

# Project-internal locations that are never valid film dependencies even when a
# page text happens to mention them.
_PROTECTED_PREFIXES = (
    ".git/",
    ".video-director/history/",
    "node_modules/",
    "__pycache__/",
)

# Rebuildable outputs: reported as EXCLUDED (auditable) instead of closure bytes.
_REBUILDABLE_PREFIXES = (
    "render/",
    "renders/",
    "cache/",
    ".film/cache/",
    "thumbnails/",
)

_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")

_STATUS_PRESENT = "PRESENT"
_STATUS_MISSING = "MISSING"
_STATUS_EXCLUDED = "EXCLUDED"
_STATUS_UNRESOLVED = "UNRESOLVED"
_STATUS_UNKNOWN = "UNKNOWN"
_STATUS_EXTERNAL = "EXTERNAL"
_STATUS_INVALID = "INVALID"

# Explicit Asset Graph statuses (kept distinct from legacy file node statuses).
_ASSET_CATALOG_MISSING = "CATALOG_ENTRY_MISSING"
_ASSET_MANIFEST_MISMATCH = "MANIFEST_CATALOG_MISMATCH"
_ASSET_MANIFEST_CONTENT_MISMATCH = "MANIFEST_CONTENT_MISMATCH"
_ASSET_UNSAFE_PATH = "UNSAFE_PATH"
_ASSET_CHANGED_DURING_READ = "CHANGED_DURING_READ"
_ASSET_UNREADABLE = "UNREADABLE"
_ASSET_CONTENT_MISMATCH = "CONTENT_MISMATCH"
_AUDIO_LIBRARY_ENTRY_MISSING = "AUDIO_LIBRARY_ENTRY_MISSING"
_AUDIO_LIBRARY_INVALID = "AUDIO_LIBRARY_INVALID"
_AUDIO_LIBRARY_DUPLICATE_ID = "AUDIO_LIBRARY_DUPLICATE_ID"
_AUDIO_LIBRARY_IDENTITY_MISMATCH = "AUDIO_LIBRARY_IDENTITY_MISMATCH"

_AUDIO_MANIFEST_NAME = "audio_manifest.json"

_ASSET_RELATIONS = frozenset({
    "contains", "references", "imports", "renders-with", "sidecar-of", "version-pins",
})

_VIDEO_SUFFIXES = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".svg"}
_AUDIO_SUFFIXES = {".mp3", ".wav", ".aac", ".m4a", ".flac", ".ogg"}
_FONT_SUFFIXES = {".woff", ".woff2", ".ttf", ".otf", ".eot"}
_LUT_SUFFIXES = {".cube", ".3dl", ".m3d", ".look"}
_SUBTITLE_SUFFIXES = {".vtt", ".srt", ".ass", ".ssa"}

# Historical FilmDocument migration wrote a synthetic ``data-asset-id="narration"``
# for project-generated narration (audio/narration.mp3 or .wav).  It was never
# a Catalog asset; compatibility is limited to that exact legacy clip shape.
_LEGACY_NARRATION_ASSET_ID = "narration"
_LEGACY_NARRATION_ROLE = "narration"
_LEGACY_NARRATION_SRCS = frozenset({"audio/narration.mp3", "audio/narration.wav"})
_LEGACY_NARRATION_FRAGMENT_RE = re.compile(
    r"t=-?\d+(?:\.\d+)?,-?\d+(?:\.\d+)?")

_MANIFEST_TYPE_RESOURCE = {
    "video": "media",
    "image": "image",
    "audio": "audio",
    "lut": "lut",
    "grade": "grade",
    "subtitle": "subtitle",
    "sidecar": "sidecar",
    "font": "font",
    "scene": "scene",
    "css": "css",
    "js": "js",
}

# The project's existing asset manifest is an explicit dependency root.  Only
# its documented ``file`` field is a resource reference; no other field is
# guessed and no project-wide directory scan is performed.
MANIFEST_REF = "assets/manifest.json"
REVIEW_STATE_REF = ".video-director/reviews/review-state.json"


def _is_reparse_point(info: os.stat_result) -> bool:
    mask = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(
        int(getattr(info, "st_file_attributes", 0) or 0) & mask
    )


_LEXICAL_ANCESTRY_SAFE = "SAFE"
_LEXICAL_ANCESTRY_UNSAFE = "UNSAFE"
_LEXICAL_ANCESTRY_UNKNOWN = "UNKNOWN"


def _lexical_ancestry_state(path: Path) -> str:
    """Inspect the original lexical path from its anchor without normalizing it.

    The raw component sequence is walked in order; ``..`` segments are only
    applied after every component before them has been inspected, so a redirect
    component followed by ``..`` (``junction/../storage``) is still detected.
    ``~`` is expanded and relative paths are anchored at the current directory
    without collapsing ``..``. Missing components cannot be redirects (the walk
    continues so a later ``..`` pop can re-enter an existing prefix); any
    inspection error or un-anchorable path yields ``UNKNOWN`` (fail closed).
    """
    try:
        raw = Path(os.fspath(path)).expanduser()
    except (OSError, RuntimeError, TypeError, ValueError):
        return _LEXICAL_ANCESTRY_UNKNOWN
    if raw.anchor:
        base = Path(raw.anchor)
        if not base.is_absolute():
            return _LEXICAL_ANCESTRY_UNKNOWN
        components = list(raw.parts[1:])
    else:
        try:
            cwd = Path(os.getcwd())
        except OSError:
            return _LEXICAL_ANCESTRY_UNKNOWN
        if not cwd.is_absolute():
            return _LEXICAL_ANCESTRY_UNKNOWN
        base = Path(cwd.anchor)
        components = list(cwd.parts[1:]) + list(raw.parts)
    prefix: list[str] = []
    for component in components:
        if component == "..":
            if prefix:
                prefix.pop()
            continue
        prefix.append(component)
        current = base.joinpath(*prefix)
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return _LEXICAL_ANCESTRY_UNKNOWN
        if _is_reparse_point(info):
            return _LEXICAL_ANCESTRY_UNSAFE
        is_junction = getattr(current, "is_junction", None)
        if callable(is_junction):
            try:
                if is_junction():
                    return _LEXICAL_ANCESTRY_UNSAFE
            except FileNotFoundError:
                continue
            except OSError:
                return _LEXICAL_ANCESTRY_UNKNOWN
    return _LEXICAL_ANCESTRY_SAFE


def _assert_lexical_ancestry_safe(path: Path, *, code: str, label: str) -> None:
    """Fail closed unless the lexical path and all its ancestors are redirect-free."""
    state = _lexical_ancestry_state(path)
    if state == _LEXICAL_ANCESTRY_SAFE:
        return
    if state == _LEXICAL_ANCESTRY_UNSAFE:
        raise fd.FilmError(
            code,
            f"{label}路径本身或其祖先包含符号链接 / Windows reparse point / junction，已拒绝读取",
            403,
        )
    raise fd.FilmError(
        code,
        f"{label}路径安全状态无法确认（祖先路径检查失败），已拒绝读取",
        403,
    )


REVIEWS_REL = ".video-director/reviews"
_REVIEW_STATE_NAME = "review-state.json"


_ORIGINAL_COMPOSER_STORAGE_ROOT = config.composer_storage_root


def _readonly_storage_root() -> Path:
    """Mirror ``config.composer_storage_root`` without creating directories."""
    if config.composer_storage_root is not _ORIGINAL_COMPOSER_STORAGE_ROOT:
        # Tests/audit bind an explicit, already-validated root and expect it
        # to be honored; the patch itself is the side-effect-free override.
        return Path(config.composer_storage_root())
    configured = os.environ.get("VIDEO_DIRECTOR_STORAGE_ROOT", "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(config.__file__).resolve().parent.parent / "storage" / "composer"


def _readonly_project_root(project_id: str, storage: Path) -> Path:
    """Project-scoped, traversal-checked root without implicit mkdir."""
    pid = fd.validate_project_id(project_id)
    composer_root = storage.resolve()
    root = (composer_root / pid).resolve()
    try:
        root.relative_to(composer_root)
    except ValueError:
        raise fd.FilmError(
            "PROJECT_PATH_OUTSIDE_STORAGE",
            "项目目录解析后超出 composer 存储根目录",
            403,
        ) from None
    return root


def _readonly_assert_media_path_allowed(
    project_id: str, media_path: Path, root: Path, storage: Path,
) -> Path:
    """Read-only equivalent of ``fd._assert_media_path_allowed``."""
    fd.validate_project_id(project_id)
    resolved = media_path.resolve()
    allowed = [
        root,
        (storage / "assets").resolve(),
        (storage / "audio_library").resolve(),
    ]
    for allowed_root in allowed:
        try:
            resolved.relative_to(allowed_root)
            return resolved
        except ValueError:
            continue
    raise fd.FilmError(
        "MEDIA_PATH_OUTSIDE_ALLOWED_ROOTS",
        "素材路径必须位于当前项目、共享素材库或音频库中，不能跨项目读取",
        403,
    )


def _readonly_media_path(project_id: str, src: str, root: Path, storage: Path) -> Path:
    """Read-only equivalent of ``fd.media_path_for_src`` (never mkdirs)."""
    raw = unquote(str(src or "")).strip().split("#", 1)[0]
    if (not raw or raw.startswith(("/", "\\")) or "\\" in raw
            or _SCHEME_RE.match(raw)):
        raise fd.FilmError("INVALID_MEDIA_PATH", "影片素材必须是存储范围内的相对文件路径", 403)
    candidate = _readonly_assert_media_path_allowed(
        project_id, root / raw, root, storage
    )
    if not candidate.is_file():
        raise fd.FilmError("MEDIA_NOT_FOUND", f"影片素材文件不存在：{raw}", 404)
    return candidate


def _review_state_readonly(
    pid: str, root: Path, *, data: bytes | None = None,
) -> tuple[bool, list[tuple[str, str]], list[str], list[tuple[str, str]], str | None]:
    """Read review state without locks or directory creation.

    Returns ``(exists, local_refs, externals, unresolved, error)``.  ``local_refs``
    holds ``(target, relation)`` pairs from screenshots and review-item
    ``resource_snapshot`` resources; orphaned/malformed records fail closed.
    When ``data`` is supplied it is the exact snapshot bytes already hashed by
    the caller; discovery then parses only those bytes so the recorded SHA-256
    and the discovered references always describe the same content version.
    """
    if not root.is_dir():
        return False, [], [], [], None
    current = root
    for part in (".video-director", "reviews"):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return False, [], [], [], None
        except OSError:
            return True, [], [], [], "REVIEW_PATH_UNSAFE"
        if _is_reparse_point(info) or not stat.S_ISDIR(info.st_mode):
            return True, [], [], [], "REVIEW_PATH_UNSAFE"
    state_path = current / _REVIEW_STATE_NAME
    try:
        info = state_path.lstat()
    except FileNotFoundError:
        if data is None:
            return False, [], [], [], None
    except OSError:
        return True, [], [], [], "REVIEW_STATE_UNSAFE"
    else:
        if _is_reparse_point(info) or not stat.S_ISREG(info.st_mode):
            return True, [], [], [], "REVIEW_STATE_UNSAFE"
    if data is None:
        try:
            payload = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return True, [], [], [], "INVALID_REVIEW_STATE"
    else:
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return True, [], [], [], "INVALID_REVIEW_STATE"
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return True, [], [], [], "INVALID_REVIEW_STATE"
    local: list[tuple[str, str]] = []
    externals: list[str] = []
    unresolved: list[tuple[str, str]] = []
    for item in payload["items"]:
        if not isinstance(item, dict):
            continue
        screenshot = item.get("screenshot")
        if isinstance(screenshot, dict):
            rel = screenshot.get("path")
            if isinstance(rel, str) and rel:
                local.append((f"{REVIEWS_REL}/{rel}", "review"))
        snapshot = item.get("resource_snapshot")
        if isinstance(snapshot, dict):
            resources = snapshot.get("resources")
            if isinstance(resources, list):
                for resource in resources:
                    if not isinstance(resource, dict):
                        continue
                    src = resource.get("src")
                    if not isinstance(src, str) or not src.strip():
                        continue
                    classification = resource_references.classify_reference(
                        src, pid, fd.FILM_NAME, _CLOSURE_ROUTE,
                        protocol_relative="external",
                    )
                    if classification is None:
                        continue
                    bucket, target = classification
                    if bucket == "local":
                        local.append((target, "review"))
                    elif bucket == "external":
                        externals.append(target)
                    elif bucket == "unsafe":
                        unresolved.append((target, "UNSAFE_REFERENCE"))
                    else:
                        unresolved.append((target, "UNRESOLVABLE_REFERENCE"))
    return True, local, externals, unresolved, None


def _manifest_state(root: Path) -> tuple[str, str | None]:
    """Return PRESENT, ABSENT or INVALID for the project asset manifest.

    A symlinked/reparse/non-regular manifest or assets directory is not a
    trustworthy reference record; it is reported INVALID instead of followed.
    """
    assets = root / "assets"
    try:
        assets_info = assets.lstat()
    except FileNotFoundError:
        return "ABSENT", None
    except OSError:
        return "INVALID", "MANIFEST_ASSETS_DIRECTORY_UNREADABLE"
    if _is_reparse_point(assets_info) or not stat.S_ISDIR(assets_info.st_mode):
        return "INVALID", "MANIFEST_ASSETS_DIRECTORY_UNSAFE"
    manifest = assets / "manifest.json"
    try:
        manifest_info = manifest.lstat()
    except FileNotFoundError:
        return "ABSENT", None
    except OSError:
        return "INVALID", "MANIFEST_NOT_READABLE"
    if _is_reparse_point(manifest_info) or not stat.S_ISREG(manifest_info.st_mode):
        return "INVALID", "MANIFEST_NOT_REGULAR"
    return "PRESENT", None


def _contained_relative(root: Path, path: Path) -> str | None:
    """Project-relative posix key, or None when the path escapes the project."""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        if os.name == "nt":
            root_text = str(root).casefold()
            path_text = str(path).casefold()
            if path_text == root_text:
                return ""
            prefix = root_text + os.sep
            if path_text.startswith(prefix):
                raw = str(path)[len(str(root)) + 1:]
                return raw.replace("\\", "/")
        return None


def _manifest_declared_references(
    root: Path, data: bytes
) -> tuple[
    list[str],
    list[dict[str, str]],
    list[dict[str, str]],
    str | None,
    list[dict[str, Any]],
]:
    """Read only the documented ``file`` field from the asset manifest.

    Project-local files become closure refs; absolute paths outside the
    project (for example the shared asset library) are EXTERNAL and are never
    copied into the project CAS.  Traversal or path-swap escapes are
    UNRESOLVED.  The manifest itself is hashed by the caller.

    ``records`` carries the per-entry identity metadata used by the Asset Graph
    (business ``id``, declared type, content hashes and path classification)
    without emitting any absolute path.
    """
    try:
        entries = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return [], [], [], "MANIFEST_JSON_INVALID", []
    if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
        return [], [], [], "MANIFEST_STRUCTURE_INVALID", []
    refs: list[str] = []
    externals: list[dict[str, str]] = []
    unresolved: list[dict[str, str]] = []
    records: list[dict[str, Any]] = []
    for entry in entries:
        entry_id = entry.get("id")
        asset_id = entry_id.strip() if isinstance(entry_id, str) else None
        entry_type = entry.get("type")
        type_value = entry_type.strip().lower() if isinstance(entry_type, str) else None
        entry_sha = entry.get("sha256")
        entry_content_hash = entry.get("content_hash")
        meta: dict[str, Any] = {
            "id": asset_id or None,
            "type": type_value,
            "sha256": entry_sha if isinstance(entry_sha, str) else None,
            "content_hash": (
                entry_content_hash if isinstance(entry_content_hash, str) else None
            ),
            # Preserve whether a hash was declared at all, including malformed
            # or non-string values, so local verification fails closed instead
            # of silently treating the record as hash-free.
            "hash_declared": bool(
                (isinstance(entry_sha, str) and entry_sha.strip())
                or (entry_sha is not None and not isinstance(entry_sha, str))
                or (isinstance(entry_content_hash, str) and entry_content_hash.strip())
                or (entry_content_hash is not None
                    and not isinstance(entry_content_hash, str))
            ),
        }
        value = entry.get("file")
        if not isinstance(value, str) or not value.strip():
            if asset_id:
                records.append({
                    **meta,
                    "bucket": "missing",
                    "ref": None,
                    "raw": None,
                    "reason": "MANIFEST_FILE_MISSING",
                })
            continue
        raw = value.strip()
        candidate = Path(raw)
        if not candidate.is_absolute() and (
                raw.startswith(("//", "data:", "blob:")) or _SCHEME_RE.match(raw)):
            externals.append({"ref": raw, "discovered_from": MANIFEST_REF})
            records.append({
                **meta,
                "bucket": "external",
                "ref": raw,
                "raw": raw,
                "reason": None,
            })
            continue
        if candidate.is_absolute():
            lexical = Path(os.path.abspath(raw))
            if _contained_relative(root, lexical) is None:
                # Absolute path outside this project: an external reference,
                # not bytes this history store may copy or restore.
                externals.append({"ref": raw, "discovered_from": MANIFEST_REF})
                records.append({
                    **meta,
                    "bucket": "external",
                    "ref": raw,
                    "raw": raw,
                    "reason": None,
                })
                continue
            try:
                resolved = candidate.resolve(strict=False)
            except OSError:
                unresolved.append({
                    "ref": raw,
                    "discovered_from": MANIFEST_REF,
                    "reason": "MANIFEST_PATH_UNRESOLVABLE",
                })
                records.append({
                    **meta,
                    "bucket": "unresolved",
                    "ref": raw,
                    "raw": raw,
                    "reason": "MANIFEST_PATH_UNRESOLVABLE",
                })
                continue
            key = _contained_relative(root, resolved)
            if not key:
                unresolved.append({
                    "ref": raw,
                    "discovered_from": MANIFEST_REF,
                    "reason": "MANIFEST_PATH_ESCAPES_PROJECT",
                })
                records.append({
                    **meta,
                    "bucket": "unresolved",
                    "ref": raw,
                    "raw": raw,
                    "reason": "MANIFEST_PATH_ESCAPES_PROJECT",
                })
                continue
        else:
            normalized = raw.replace("\\", "/")
            lexical = Path(os.path.normpath(str(root / normalized)))
            if _contained_relative(root, lexical) is None:
                unresolved.append({
                    "ref": raw,
                    "discovered_from": MANIFEST_REF,
                    "reason": "MANIFEST_PATH_ESCAPES_PROJECT",
                })
                records.append({
                    **meta,
                    "bucket": "unresolved",
                    "ref": raw,
                    "raw": raw,
                    "reason": "MANIFEST_PATH_ESCAPES_PROJECT",
                })
                continue
            try:
                resolved = lexical.resolve(strict=False)
            except OSError:
                unresolved.append({
                    "ref": raw,
                    "discovered_from": MANIFEST_REF,
                    "reason": "MANIFEST_PATH_UNRESOLVABLE",
                })
                records.append({
                    **meta,
                    "bucket": "unresolved",
                    "ref": raw,
                    "raw": raw,
                    "reason": "MANIFEST_PATH_UNRESOLVABLE",
                })
                continue
            key = _contained_relative(root, resolved)
            if not key:
                unresolved.append({
                    "ref": raw,
                    "discovered_from": MANIFEST_REF,
                    "reason": "MANIFEST_PATH_ESCAPES_PROJECT",
                })
                records.append({
                    **meta,
                    "bucket": "unresolved",
                    "ref": raw,
                    "raw": raw,
                    "reason": "MANIFEST_PATH_ESCAPES_PROJECT",
                })
                continue
        if key and key not in refs:
            refs.append(key)
        records.append({
            **meta,
            "bucket": "local",
            "ref": key,
            "raw": raw,
            "reason": None,
        })
    return refs, externals, unresolved, None, records


def _snapshot(path: Path) -> dict[str, Any]:
    """Read a file exactly once and hash that same byte stream.

    Returns digest, size and, for text files whose bytes are parsed for
    dependency discovery (``_DISCOVER_SUFFIXES``; includes ``film.html``,
    ``assets/manifest.json`` and ``review-state.json``), the exact source
    bytes of the *same* stream so a caller can never attribute the hash of one
    content version to references discovered in another.  Large binary/media
    payloads are only hashed and stability-checked, so no copy of their bytes
    is retained (``data`` is None).  ``stable`` is False when the path/
    descriptor identity or size changed inside the read window, or the
    trailing stat did not match.
    """
    retain_data = path.suffix.lower() in _DISCOVER_SUFFIXES
    digest = hashlib.sha256()
    buffer = bytearray() if retain_data else None
    size = 0
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
            if buffer is not None:
                buffer.extend(chunk)
            size += len(chunk)
        after = os.fstat(stream.fileno())
    current = path.stat()
    stable = (
        (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
        == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
        == (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)
        and size == int(after.st_size)
    )
    data = bytes(buffer) if buffer is not None else None
    return {"sha256": digest.hexdigest(), "size": size, "stable": stable, "data": data}


def _resolve_local(value: str, page_src: str, project_id: str) -> str | None:
    """Resolve a page reference to a normalized project-relative key."""
    return resource_references.resolve_local_reference(
        str(value or ""), project_id, page_src, _CLOSURE_ROUTE
    )


@dataclass(frozen=True)
class _DiscoveredReference:
    ref: str
    relation: str
    reason: str | None = None
    kind: str | None = None
    location: str | None = None
    specifier: str | None = None


@dataclass(frozen=True)
class _AudioLibraryEntry:
    asset_id: str
    asset_type: str | None
    file_rel: str | None
    lexical_path: Path | None
    path_key: str | None
    status: str | None
    reason: str | None


@dataclass(frozen=True)
class _AudioLibraryState:
    status: str
    reason: str | None
    entries: dict[str, _AudioLibraryEntry]
    by_path: dict[str, str]
    duplicate_ids: frozenset[str]


def _diagnostic_ref(kind: str) -> str:
    """Bounded synthetic marker for a diagnostic; never a project path/node."""
    if kind == "importmap":
        return "<importmap>"
    if kind == "js_computed_import":
        return "<computed-import>"
    if kind == "js_computed_url":
        return "<computed-url>"
    if kind == "js_bare_import":
        return "<bare-import>"
    return "<discovery-diagnostic>"


def _safe_specifier(value: str | None) -> str | None:
    """Bounded bare-specifier text safe to expose in a diagnostic entry."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 200:
        return None
    if "\\" in text or text.startswith(("/", "//")) or _SCHEME_RE.match(text):
        return None
    if any(part == ".." for part in text.split("/")):
        return None
    return text


def _discover(
    ref: str,
    suffix: str,
    text: str,
    project_id: str,
    root: Path,
    storage: Path,
    audio_library: _AudioLibraryState | None = None,
) -> list[_DiscoveredReference]:
    """Discover references with the shared grammar, then apply closure policy.

    Returns items whose ``relation`` is ``references``, ``imports``,
    ``external``, ``unresolved`` or ``unsafe``.  ``imports`` is used for CSS
    ``@import`` and JS/import-map module imports; every other local reference
    is ``references``.  Grammar diagnostics for computed JS forms and malformed
    import maps become explicit ``unresolved`` entries carrying source location
    information.  A page declaring ``<base href>`` changes resolution for
    every relative reference on that page, so the closure fails closed with
    ``UNSUPPORTED_BASE`` and follows no child from that page.
    """
    if suffix not in _DISCOVER_SUFFIXES:
        return []
    diagnostics: list = []
    if suffix in {".html", ".htm"}:
        discovery = resource_references.discover_html(text, ref)
        if discovery.base_href is not None:
            return [_DiscoveredReference(
                discovery.base_href, "unresolved", "UNSUPPORTED_BASE")]
        references: Iterable = discovery.references
        diagnostics = list(discovery.diagnostics)
    else:
        references, diagnostics = (
            resource_references.discover_references_with_diagnostics(ref, text))
    found: list[_DiscoveredReference] = []
    for reference in references:
        classification = resource_references.classify_reference(
            reference.value, project_id, reference.page_src, _CLOSURE_ROUTE,
            protocol_relative="external",
        )
        if classification is None:
            continue
        bucket, target = classification
        if bucket == "local":
            relation = (
                "imports"
                if reference.kind in {
                    "css_import", "js_import", "importmap_import", "importmap_scope"}
                else "references"
            )
            found.append(_DiscoveredReference(target, relation))
        elif bucket == "external":
            found.append(_DiscoveredReference(target, "external"))
        elif bucket == "unsafe":
            found.append(_DiscoveredReference(target, "unsafe"))
        elif (
            bucket == "unresolved"
            and ref == fd.FILM_NAME
            and reference.kind == "attribute"
            and reference.attribute in {"src", "poster"}
        ):
            # FilmDocument media paths have a deliberately wider allowlist than
            # generic HTML references: ../assets and ../audio_library may point
            # to the two configured shared libraries. The generic URL grammar
            # correctly refuses traversal above the project root, so let the
            # existing read-only Film media-path policy prove this narrow case.
            # Nested scene HTML, CSS/JS and arbitrary attributes never use this
            # fallback. Missing or out-of-root paths remain unresolved.
            audio_resolution = _audio_library_reference_resolution(
                reference.value, root, storage, audio_library)
            if audio_resolution is not None and audio_resolution[0] != "absent":
                resolution_kind, resolution_payload = audio_resolution
                if resolution_kind == "entry":
                    entry = resolution_payload
                    if (entry.path_key
                            and entry.status in (None, _STATUS_MISSING)):
                        found.append(_DiscoveredReference(
                            entry.path_key, "references"))
                    else:
                        found.append(_DiscoveredReference(
                            target, "unresolved",
                            reason=entry.reason or entry.status
                            or "AUDIO_LIBRARY_UNRESOLVED",
                        ))
                elif resolution_kind == "invalid":
                    found.append(_DiscoveredReference(
                        target, "unresolved", reason=str(resolution_payload)))
                else:
                    found.append(_DiscoveredReference(
                        target, "unresolved",
                        reason=str(resolution_payload or _AUDIO_LIBRARY_ENTRY_MISSING),
                    ))
                continue
            try:
                _readonly_media_path(project_id, reference.value, root, storage)
            except (fd.FilmError, OSError):
                found.append(_DiscoveredReference(target, "unresolved"))
            else:
                found.append(_DiscoveredReference(target, "external"))
        else:
            found.append(_DiscoveredReference(target, "unresolved"))
    for diagnostic in diagnostics:
        found.append(_DiscoveredReference(
            ref=_diagnostic_ref(diagnostic.kind),
            relation="unresolved",
            reason=diagnostic.reason,
            kind=diagnostic.kind,
            location=diagnostic.location or None,
            specifier=_safe_specifier(getattr(diagnostic, "specifier", "")),
        ))
    return found


def _is_protected(key: str) -> bool:
    normalized = key.replace("\\", "/").lstrip("/")
    return any(normalized.startswith(prefix) for prefix in _PROTECTED_PREFIXES)


def _is_rebuildable(key: str) -> bool:
    normalized = key.replace("\\", "/").lstrip("/")
    return any(normalized.startswith(prefix) for prefix in _REBUILDABLE_PREFIXES)


def _parse_film_document(film_text: str | None) -> dict[str, Any] | None:
    if film_text is None:
        return None
    try:
        return fd.parse_film(film_text)
    except (fd.FilmError, ValueError):
        return None


def _legacy_narration_clip_ref(clip: dict[str, Any]) -> str | None:
    """Return the exact local ref of a historical synthetic narration clip.

    Only the legacy migration form qualifies: an audio clip whose asset id and
    role are exactly ``narration`` and whose ``src`` is exactly one of the
    project-local narration files (optionally with a ``#t=in,out`` fragment).
    Any other spelling, basename, or unknown asset id returns ``None`` so the
    normal fail-closed Asset Graph identity checks still apply.
    """
    if not isinstance(clip, dict) or str(clip.get("tag") or "") != "audio":
        return None
    attrs = clip.get("attrs")
    if not isinstance(attrs, dict):
        return None
    if attrs.get("data-asset-id") != _LEGACY_NARRATION_ASSET_ID:
        return None
    if attrs.get("data-role") != _LEGACY_NARRATION_ROLE:
        return None
    src = attrs.get("src")
    if not isinstance(src, str):
        return None
    base, separator, fragment = src.strip().partition("#")
    if base not in _LEGACY_NARRATION_SRCS:
        return None
    if separator and not _LEGACY_NARRATION_FRAGMENT_RE.fullmatch(fragment):
        return None
    return base


def _legacy_narration_refs(doc: dict[str, Any] | None) -> set[str]:
    refs: set[str] = set()
    if not isinstance(doc, dict):
        return refs
    for track in doc.get("tracks", []) or []:
        for clip in track.get("clips", []) or []:
            ref = _legacy_narration_clip_ref(clip)
            if ref is not None:
                refs.add(ref)
    return refs


def _legacy_narration_file_state(root: Path, ref: str) -> tuple[str, str | None]:
    """Fail-closed state for an exact legacy narration project-local file."""
    if ref not in _LEGACY_NARRATION_SRCS:
        return _STATUS_INVALID, "UNSAFE_PATH_NOT_LEGACY_NARRATION"
    try:
        lexical = Path(os.path.abspath(os.path.normpath(str(root / ref))))
    except (OSError, ValueError):
        return _STATUS_INVALID, "UNSAFE_PATH_OR_REDIRECT"
    if _contained_relative(root, lexical) != ref:
        return _STATUS_INVALID, "UNSAFE_PATH_OUTSIDE_PROJECT"
    ancestry = _lexical_ancestry_state(lexical)
    if ancestry == _LEXICAL_ANCESTRY_UNSAFE:
        return _STATUS_INVALID, "UNSAFE_PATH_SYMLINK_OR_REPARSE"
    if ancestry != _LEXICAL_ANCESTRY_SAFE:
        return _STATUS_INVALID, "UNSAFE_PATH_UNKNOWN"
    try:
        info = lexical.lstat()
    except FileNotFoundError:
        return _STATUS_MISSING, "MEDIA_NOT_FOUND"
    except OSError:
        return _STATUS_INVALID, "UNSAFE_PATH_OR_REDIRECT"
    if _is_reparse_point(info) or not stat.S_ISREG(info.st_mode):
        return _STATUS_INVALID, "UNSAFE_PATH_NOT_REGULAR"
    try:
        resolved = lexical.resolve(strict=True)
    except FileNotFoundError:
        return _STATUS_MISSING, "MEDIA_NOT_FOUND"
    except (OSError, RuntimeError):
        return _STATUS_INVALID, "UNSAFE_PATH_OR_REDIRECT"
    if _normcase_abs(resolved) != _normcase_abs(lexical):
        return _STATUS_INVALID, "UNSAFE_PATH_SYMLINK_OR_REPARSE"
    if _contained_relative(root, resolved) is None:
        return _STATUS_INVALID, "UNSAFE_PATH_OUTSIDE_PROJECT"
    return _STATUS_PRESENT, None


def _film_seed_sources(project_id: str, root: Path, film_text: str | None = None) -> list[str]:
    """Clip ``src`` references recorded in the film document, when parseable.

    ``film_text`` must be the same snapshot bytes used for the film hash.
    """
    if film_text is None:
        film_path = root / fd.FILM_NAME
        if not film_path.is_file():
            return []
        try:
            film_text = film_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return []
    doc = _parse_film_document(film_text)
    if doc is None:
        return []
    seeds: list[str] = []
    for track in doc.get("tracks", []) or []:
        for clip in track.get("clips", []) or []:
            src = str((clip.get("attrs") or {}).get("src") or "").split("#", 1)[0].strip()
            if src and src not in seeds:
                seeds.append(src)
    return seeds


# ---------------------------------------------------------------------------
# Asset Graph: read-only Asset Catalog access and identity helpers
# ---------------------------------------------------------------------------

def _load_catalog_readonly(
    storage: Path,
) -> tuple[dict[str, dict[str, Any]], dict[str, str] | None, str]:
    """Read the existing Asset Catalog without creating or mutating anything.

    ``asset_catalog.list_assets()`` is deliberately NOT used: its call chain
    reaches ``library_root()``, which creates the storage root and ``assets/``.
    This reads ``assets/catalog.json`` with the same redirect/regular-file
    validation and no write side effects.
    """
    assets_dir = storage / "assets"
    catalog_path = assets_dir / "catalog.json"
    try:
        asset_catalog._ensure_library_path_has_no_redirects(storage)
        asset_catalog._ensure_library_path_has_no_redirects(assets_dir)
    except asset_catalog.AssetLibraryError:
        return {}, {"status": _ASSET_UNSAFE_PATH, "reason": "CATALOG_PATH_UNSAFE"}, "UNSAFE_PATH"
    except OSError:
        return {}, {"status": _ASSET_UNREADABLE, "reason": "CATALOG_UNREADABLE"}, "UNREADABLE"
    try:
        storage_info = storage.lstat()
    except FileNotFoundError:
        return {}, None, "ABSENT"
    except OSError:
        return {}, {"status": _ASSET_UNREADABLE, "reason": "CATALOG_UNREADABLE"}, "UNREADABLE"
    if _is_reparse_point(storage_info) or not stat.S_ISDIR(storage_info.st_mode):
        return {}, {"status": _ASSET_UNSAFE_PATH, "reason": "CATALOG_PATH_UNSAFE"}, "UNSAFE_PATH"
    try:
        assets_info = assets_dir.lstat()
    except FileNotFoundError:
        return {}, None, "ABSENT"
    except OSError:
        return {}, {"status": _ASSET_UNREADABLE, "reason": "CATALOG_UNREADABLE"}, "UNREADABLE"
    if _is_reparse_point(assets_info) or not stat.S_ISDIR(assets_info.st_mode):
        return {}, {"status": _ASSET_UNSAFE_PATH, "reason": "CATALOG_PATH_UNSAFE"}, "UNSAFE_PATH"
    try:
        info = catalog_path.lstat()
    except FileNotFoundError:
        return {}, None, "ABSENT"
    except OSError:
        return {}, {"status": _ASSET_UNREADABLE, "reason": "CATALOG_UNREADABLE"}, "UNREADABLE"
    if _is_reparse_point(info) or not stat.S_ISREG(info.st_mode):
        return {}, {"status": _ASSET_UNSAFE_PATH, "reason": "CATALOG_PATH_UNSAFE"}, "UNSAFE_PATH"
    try:
        asset_catalog._ensure_library_path_has_no_redirects(catalog_path)
        text = asset_catalog._read_catalog_text_verified(catalog_path)
        data = json.loads(text)
    except asset_catalog.AssetLibraryError as exc:
        code = getattr(exc, "code", "CATALOG_UNREADABLE") or "CATALOG_UNREADABLE"
        status = (
            _ASSET_UNSAFE_PATH
            if code in {"CATALOG_UNSAFE", "CATALOG_PATH_INVALID", "ASSET_PATH_INVALID"}
            else _ASSET_UNREADABLE
        )
        return {}, {"status": status, "reason": code}, status
    except (OSError, UnicodeDecodeError, ValueError):
        return {}, {"status": _ASSET_UNREADABLE, "reason": "CATALOG_CORRUPT"}, "UNREADABLE"
    if not isinstance(data, dict):
        return {}, {"status": _ASSET_UNREADABLE, "reason": "CATALOG_CORRUPT"}, "UNREADABLE"
    if any(not isinstance(item, dict) for item in data.values()):
        # Same contract as asset_catalog._load_catalog(): non-object rows make
        # the whole Catalog corrupt. Never return a partial Catalog as PRESENT.
        return {}, {"status": _ASSET_UNREADABLE, "reason": "CATALOG_CORRUPT"}, "UNREADABLE"
    assets: dict[str, dict[str, Any]] = {}
    for key, item in data.items():
        asset_id = item.get("asset_id") or key
        if isinstance(asset_id, str) and asset_id:
            assets[asset_id] = item
    return assets, None, "PRESENT"


# ---------------------------------------------------------------------------
# Read-only audio_library registry (audio_library/audio_manifest.json)
# ---------------------------------------------------------------------------

def _normcase_abs(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _lexical_path_under(base: Path, candidate: Path) -> bool:
    try:
        base_abs = Path(os.path.abspath(str(base)))
        candidate_abs = Path(os.path.abspath(str(candidate)))
        return _contained_relative(base_abs, candidate_abs) is not None
    except (OSError, ValueError):
        return False


def _audio_library_rel_key(root: Path, path: Path) -> str | None:
    try:
        rel = os.path.relpath(os.path.abspath(str(path)), os.path.abspath(str(root)))
    except ValueError:
        return None
    return Path(rel).as_posix()


def _audio_library_lexical_for_reference(value: str, root: Path) -> Path | None:
    raw = unquote(str(value or "")).strip().split("#", 1)[0]
    if (not raw or raw.startswith(("/", "\\")) or "\\" in raw
            or _SCHEME_RE.match(raw)):
        return None
    return Path(os.path.abspath(os.path.normpath(str(root / raw))))


def _audio_library_path_has_reparse(audio_root: Path, candidate: Path) -> bool:
    try:
        root_abs = Path(os.path.abspath(str(audio_root)))
        root_info = root_abs.lstat()
    except OSError:
        return False
    if _is_reparse_point(root_info):
        return True
    rel = _contained_relative(root_abs, Path(os.path.abspath(str(candidate))))
    if rel is None:
        return False
    current = root_abs
    for part in [part for part in rel.split("/") if part]:
        current = current / part
        try:
            info = current.lstat()
        except OSError:
            return False
        if _is_reparse_point(info):
            return True
    return False


def _check_audio_library_file_state(
    audio_root: Path, candidate: Path,
) -> tuple[str | None, str | None]:
    """Validate one already-lexically-contained audio_library file path.

    Returns ``(status, reason)`` where ``None`` means a safe regular file.
    Never follows symlinks/junctions and never returns an absolute path.
    """
    audio_abs = Path(os.path.abspath(str(audio_root)))
    candidate_abs = Path(os.path.abspath(str(candidate)))
    rel = _contained_relative(audio_abs, candidate_abs)
    if rel is None:
        return _ASSET_UNSAFE_PATH, "AUDIO_MANIFEST_PATH_TRAVERSAL"
    if not rel:
        return _ASSET_UNSAFE_PATH, "UNSAFE_PATH_NOT_REGULAR"
    parts = [part for part in rel.split("/") if part]
    current = audio_abs
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return _STATUS_MISSING, "AUDIO_LIBRARY_FILE_MISSING"
        except OSError:
            return _ASSET_UNREADABLE, "READ_FAILED"
        if _is_reparse_point(info):
            return _ASSET_UNSAFE_PATH, "UNSAFE_PATH_SYMLINK_OR_REPARSE"
        is_last = index == len(parts) - 1
        if is_last:
            if not stat.S_ISREG(info.st_mode):
                return _ASSET_UNSAFE_PATH, "UNSAFE_PATH_NOT_REGULAR"
        elif not stat.S_ISDIR(info.st_mode):
            return _STATUS_MISSING, "AUDIO_LIBRARY_FILE_MISSING"
    try:
        resolved = candidate_abs.resolve(strict=True)
    except FileNotFoundError:
        return _STATUS_MISSING, "AUDIO_LIBRARY_FILE_MISSING"
    except OSError:
        return _ASSET_UNREADABLE, "READ_FAILED"
    if _normcase_abs(resolved) != _normcase_abs(candidate_abs):
        return _ASSET_UNSAFE_PATH, "UNSAFE_PATH_SYMLINK_OR_REPARSE"
    if not _lexical_path_under(audio_root, resolved):
        return _ASSET_UNSAFE_PATH, "UNSAFE_PATH_OUTSIDE_AUDIO_LIBRARY"
    return None, None


def _load_audio_library_readonly(
    storage: Path, root: Path,
) -> _AudioLibraryState:
    """Load ``audio_library/**/audio_manifest.json`` without writes.

    The registry is a distinct shared-asset domain, not an ``assets/catalog``
    substitute. Malformed manifests or duplicate identities fail closed;
    individual unsafe/missing entries remain explicit per-ID errors.
    """
    audio_root = Path(os.path.abspath(str(storage / "audio_library")))
    try:
        root_info = audio_root.lstat()
    except FileNotFoundError:
        return _AudioLibraryState("ABSENT", None, {}, {}, frozenset())
    except OSError:
        return _AudioLibraryState(
            _STATUS_INVALID, "AUDIO_LIBRARY_PATH_UNSAFE", {}, {}, frozenset())
    if _is_reparse_point(root_info) or not stat.S_ISDIR(root_info.st_mode):
        return _AudioLibraryState(
            _STATUS_INVALID, "AUDIO_LIBRARY_PATH_UNSAFE", {}, {}, frozenset())

    manifest_paths: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(audio_root, followlinks=False):
        safe_dirs: list[str] = []
        for name in sorted(dirnames):
            child = Path(dirpath) / name
            if name == _AUDIO_MANIFEST_NAME:
                manifest_paths.append(child)
                continue
            try:
                info = child.lstat()
            except OSError:
                continue
            if _is_reparse_point(info) or not stat.S_ISDIR(info.st_mode):
                continue
            safe_dirs.append(name)
        dirnames[:] = safe_dirs
        if _AUDIO_MANIFEST_NAME in filenames:
            manifest_paths.append(Path(dirpath) / _AUDIO_MANIFEST_NAME)
    if not manifest_paths:
        return _AudioLibraryState("ABSENT", None, {}, {}, frozenset())

    records: list[dict[str, Any]] = []
    for manifest_path in sorted(manifest_paths, key=lambda p: str(p).casefold()):
        try:
            manifest_info = manifest_path.lstat()
        except OSError:
            return _AudioLibraryState(
                _STATUS_INVALID, "AUDIO_MANIFEST_UNREADABLE", {}, {}, frozenset())
        if _is_reparse_point(manifest_info) or not stat.S_ISREG(manifest_info.st_mode):
            return _AudioLibraryState(
                _STATUS_INVALID, "AUDIO_MANIFEST_PATH_UNSAFE", {}, {}, frozenset())
        try:
            manifest_snapshot = _snapshot(manifest_path)
        except OSError:
            return _AudioLibraryState(
                _STATUS_INVALID, "AUDIO_MANIFEST_UNREADABLE", {}, {}, frozenset())
        if not manifest_snapshot["stable"]:
            return _AudioLibraryState(
                _STATUS_INVALID, "AUDIO_MANIFEST_CHANGED_DURING_READ",
                {}, {}, frozenset())
        try:
            payload = json.loads(manifest_snapshot["data"].decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return _AudioLibraryState(
                _STATUS_INVALID, "AUDIO_MANIFEST_JSON_INVALID", {}, {}, frozenset())
        if not isinstance(payload, list) or any(
                not isinstance(row, dict) for row in payload):
            return _AudioLibraryState(
                _STATUS_INVALID, "AUDIO_MANIFEST_STRUCTURE_INVALID",
                {}, {}, frozenset())
        manifest_dir = manifest_path.parent
        for row in payload:
            raw_id = row.get("asset_id")
            raw_file = row.get("file")
            if (not isinstance(raw_id, str) or not raw_id.strip()
                    or not isinstance(raw_file, str) or not raw_file.strip()):
                return _AudioLibraryState(
                    _STATUS_INVALID, "AUDIO_MANIFEST_ENTRY_INVALID",
                    {}, {}, frozenset())
            asset_id = raw_id.strip()
            if asset_id != raw_id:
                return _AudioLibraryState(
                    _STATUS_INVALID, "AUDIO_MANIFEST_ENTRY_INVALID",
                    {}, {}, frozenset())
            file_rel = raw_file.strip()
            if file_rel != raw_file:
                return _AudioLibraryState(
                    _STATUS_INVALID, "AUDIO_MANIFEST_ENTRY_INVALID",
                    {}, {}, frozenset())
            records.append({
                "asset_id": asset_id,
                "file_rel": file_rel,
                "type": (
                    row.get("type").strip().lower()
                    if isinstance(row.get("type"), str) and row.get("type").strip()
                    else None
                ),
                "manifest_dir": manifest_dir,
            })

    id_counts: dict[str, int] = {}
    for record in records:
        aid = record["asset_id"]
        id_counts[aid] = id_counts.get(aid, 0) + 1
    duplicate_ids = frozenset(aid for aid, count in id_counts.items() if count > 1)

    entries: dict[str, _AudioLibraryEntry] = {}
    by_path: dict[str, str] = {}
    for record in records:
        aid = record["asset_id"]
        if aid in duplicate_ids:
            if aid not in entries:
                entries[aid] = _AudioLibraryEntry(
                    asset_id=aid,
                    asset_type=record["type"] or _infer_asset_type_from_ref(
                        record["file_rel"]),
                    file_rel=record["file_rel"],
                    lexical_path=None,
                    path_key=None,
                    status=_AUDIO_LIBRARY_DUPLICATE_ID,
                    reason="AUDIO_MANIFEST_DUPLICATE_ID",
                )
            continue
        file_rel = record["file_rel"]
        asset_type = record["type"] or _infer_asset_type_from_ref(file_rel) or "audio"
        parts = file_rel.split("/")
        if ("\\" in file_rel or file_rel.startswith(("/", "//"))
                or re.match(r"^[A-Za-z]:", file_rel)
                or _SCHEME_RE.match(file_rel)
                or any(part in ("", ".", "..") for part in parts)):
            entries[aid] = _AudioLibraryEntry(
                aid, asset_type, file_rel, None, None,
                _ASSET_UNSAFE_PATH, "AUDIO_MANIFEST_PATH_TRAVERSAL")
            continue
        manifest_dir = record["manifest_dir"]
        candidate = Path(os.path.abspath(
            os.path.normpath(str(manifest_dir / Path(*parts)))))
        if (not _lexical_path_under(manifest_dir, candidate)
                or not _lexical_path_under(audio_root, candidate)):
            entries[aid] = _AudioLibraryEntry(
                aid, asset_type, file_rel, None, None,
                _ASSET_UNSAFE_PATH, "AUDIO_MANIFEST_PATH_TRAVERSAL")
            continue
        path_key = _audio_library_rel_key(root, candidate)
        status, reason = _check_audio_library_file_state(audio_root, candidate)
        entries[aid] = _AudioLibraryEntry(
            aid, asset_type, file_rel, candidate, path_key, status, reason)
        if path_key:
            by_path[_normcase_abs(candidate)] = aid

    # One physical file cannot silently stand for two distinct business IDs.
    path_owners: dict[str, list[str]] = {}
    for aid, entry in entries.items():
        if entry.lexical_path is not None and aid not in duplicate_ids:
            path_owners.setdefault(_normcase_abs(entry.lexical_path), []).append(aid)
    for norm_path, owners in path_owners.items():
        if len(owners) > 1:
            for aid in owners:
                old = entries[aid]
                entries[aid] = _AudioLibraryEntry(
                    old.asset_id, old.asset_type, old.file_rel,
                    old.lexical_path, old.path_key,
                    _AUDIO_LIBRARY_IDENTITY_MISMATCH,
                    "AUDIO_LIBRARY_FILE_SHARED_BY_MULTIPLE_IDS",
                )
            by_path.pop(norm_path, None)
    return _AudioLibraryState(
        "PRESENT", None, entries, by_path, duplicate_ids)


def _audio_library_entry_for_lexical(
    audio_library: _AudioLibraryState | None, lexical: Path | None,
) -> _AudioLibraryEntry | None:
    if audio_library is None or lexical is None:
        return None
    aid = audio_library.by_path.get(_normcase_abs(lexical))
    if not aid:
        return None
    return audio_library.entries.get(aid)


def _audio_library_reference_resolution(
    value: str, root: Path, storage: Path,
    audio_library: _AudioLibraryState | None,
) -> tuple[str, Any] | None:
    if audio_library is None:
        return None
    lexical = _audio_library_lexical_for_reference(value, root)
    if lexical is None:
        return None
    audio_root = Path(os.path.abspath(str(storage / "audio_library")))
    if not _lexical_path_under(audio_root, lexical):
        return None
    if _audio_library_path_has_reparse(audio_root, lexical):
        return ("invalid", "UNSAFE_PATH_SYMLINK_OR_REPARSE")
    if audio_library.status == _STATUS_INVALID:
        return ("invalid", audio_library.reason or "AUDIO_LIBRARY_INVALID")
    if audio_library.status == "ABSENT":
        return ("absent", None)
    entry = _audio_library_entry_for_lexical(audio_library, lexical)
    if entry is not None:
        return ("entry", entry)
    return ("unregistered", _AUDIO_LIBRARY_ENTRY_MISSING)


def _audio_library_seed_key(
    value: str, root: Path, storage: Path,
    audio_library: _AudioLibraryState | None,
) -> str | None:
    resolution = _audio_library_reference_resolution(
        value, root, storage, audio_library)
    if resolution and resolution[0] == "entry":
        entry = resolution[1]
        if entry.path_key and entry.status in (None, _STATUS_MISSING):
            return entry.path_key
    return None


def _manifest_record_lexical_path(
    record: dict[str, Any] | None, root: Path,
) -> Path | None:
    if not record:
        return None
    if record.get("bucket") == "local":
        ref = record.get("ref")
        if isinstance(ref, str) and ref:
            return Path(os.path.abspath(os.path.normpath(str(root / ref))))
        return None
    if record.get("bucket") == "external":
        raw = record.get("raw") or record.get("ref")
        if isinstance(raw, str) and raw.strip():
            candidate = Path(raw.strip())
            if candidate.is_absolute():
                return Path(os.path.abspath(os.path.normpath(str(candidate))))
    return None


def _manifest_record_points_to_audio_library(
    record: dict[str, Any] | None, root: Path, storage: Path,
) -> bool:
    lexical = _manifest_record_lexical_path(record, root)
    return lexical is not None and _lexical_path_under(
        storage / "audio_library", lexical)


def _manifest_record_matches_audio_entry(
    record: dict[str, Any] | None, root: Path, entry: _AudioLibraryEntry,
) -> bool:
    if record is None:
        return True
    lexical = _manifest_record_lexical_path(record, root)
    if lexical is None or entry.lexical_path is None:
        return False
    return _normcase_abs(lexical) == _normcase_abs(entry.lexical_path)


def _manifest_record_is_audio_library_domain(
    record: dict[str, Any] | None, root: Path, storage: Path,
    audio_library: _AudioLibraryState,
) -> bool:
    if not record:
        return False
    asset_id = record.get("id")
    if isinstance(asset_id, str) and (
            asset_id in audio_library.entries
            or asset_id in audio_library.duplicate_ids):
        return True
    return _manifest_record_points_to_audio_library(record, root, storage)


def _manifest_integrity_evidence(
    record: dict[str, Any] | None, *,
    actual_sha: str | None,
    status: str,
    reason: str | None,
) -> tuple[str, str | None]:
    """Return explicit integrity evidence independent from file existence."""
    if record is None:
        return "UNKNOWN", "NO_HASH_DECLARED"
    constraints = _hash_constraints(record)
    if "hash_declared" in record:
        declared = bool(record.get("hash_declared"))
    else:
        declared = any(
            key in record and record.get(key) is not None and record.get(key) != ""
            for key in ("sha256", "content_hash")
        )
    if declared and not constraints:
        return "INVALID", "MANIFEST_HASH_INVALID"
    if not constraints:
        return "UNKNOWN", "NO_HASH_DECLARED"
    if not isinstance(actual_sha, str) or not actual_sha:
        return "UNKNOWN", reason or "UNVERIFIED"
    if _actual_hash_mismatch(constraints, actual_sha):
        return "MISMATCH", reason or "MANIFEST_CONTENT_MISMATCH"
    if status == _STATUS_PRESENT:
        return "VERIFIED", None
    if reason == "MANIFEST_CONTENT_MISMATCH":
        return "MISMATCH", reason
    return "UNVERIFIED", reason or status


def _hash_constraints(obj: Any) -> list[tuple[str, str]]:
    if not isinstance(obj, dict):
        return []
    constraints: list[tuple[str, str]] = []
    sha = obj.get("sha256")
    if isinstance(sha, str) and re.fullmatch(r"[0-9a-fA-F]{64}", sha.strip()):
        constraints.append(("full", sha.strip().lower()))
    content_hash = obj.get("content_hash")
    if isinstance(content_hash, str):
        value = content_hash.strip().lower()
        if re.fullmatch(r"[0-9a-f]{64}", value):
            constraints.append(("full", value))
        elif re.fullmatch(r"[0-9a-f]{24}", value):
            constraints.append(("prefix", value))
    return constraints


def _effective_hash(constraints: list[tuple[str, str]]) -> tuple[bool, str | None, str | None]:
    fulls = [value for kind, value in constraints if kind == "full"]
    prefixes = [value for kind, value in constraints if kind == "prefix"]
    if len(set(fulls)) > 1:
        return True, None, None
    full = fulls[0] if fulls else None
    prefix: str | None = None
    for value in prefixes:
        if full is not None and not full.startswith(value):
            return True, None, None
        if prefix is None:
            prefix = value
        else:
            common = min(len(prefix), len(value))
            if prefix[:common] != value[:common]:
                return True, None, None
            if len(value) > len(prefix):
                prefix = value
    return False, full, prefix


def _expected_hash_mismatch(left: list[tuple[str, str]], right: list[tuple[str, str]]) -> bool:
    left_conflict, left_full, left_prefix = _effective_hash(left)
    right_conflict, right_full, right_prefix = _effective_hash(right)
    if left_conflict or right_conflict:
        return True
    if left_full and right_full:
        return left_full != right_full
    if left_full and right_prefix:
        return not left_full.startswith(right_prefix)
    if right_full and left_prefix:
        return not right_full.startswith(left_prefix)
    if left_prefix and right_prefix:
        common = min(len(left_prefix), len(right_prefix))
        return left_prefix[:common] != right_prefix[:common]
    return False


def _actual_hash_mismatch(constraints: list[tuple[str, str]], actual: str) -> bool:
    conflict, full, prefix = _effective_hash(constraints)
    if conflict:
        return True
    if full is not None and actual != full:
        return True
    return bool(prefix is not None and not actual.startswith(prefix))


def _norm_path(path: Path) -> str:
    try:
        return os.path.normcase(str(path.resolve(strict=False)))
    except (OSError, RuntimeError, ValueError):
        return os.path.normcase(os.path.abspath(str(path)))


def _manifest_record_path(root: Path, record: dict[str, Any] | None) -> Path | None:
    if not record:
        return None
    bucket = record.get("bucket")
    if bucket == "local":
        ref = record.get("ref")
        return root / ref if isinstance(ref, str) and ref else None
    if bucket == "external":
        raw = record.get("raw") or record.get("ref")
        if not isinstance(raw, str) or not raw:
            return None
        candidate = Path(raw)
        if candidate.is_absolute():
            return candidate
        if raw.startswith(("//", "data:", "blob:")) or _SCHEME_RE.match(raw):
            return None
        return None
    return None


def _manifest_catalog_mismatch_reason(
    root: Path,
    record: dict[str, Any],
    catalog_entry: dict[str, Any],
    payload_path: Path,
) -> str | None:
    manifest_path = _manifest_record_path(root, record)
    if manifest_path is None or _norm_path(manifest_path) != _norm_path(payload_path):
        return "MANIFEST_CATALOG_FILE_MISMATCH"
    manifest_type = record.get("type")
    catalog_type = catalog_entry.get("type")
    if (
        isinstance(manifest_type, str)
        and isinstance(catalog_type, str)
        and manifest_type.strip().lower()
        and catalog_type.strip().lower()
        and manifest_type.strip().lower() != catalog_type.strip().lower()
    ):
        return "MANIFEST_CATALOG_TYPE_MISMATCH"
    if _expected_hash_mismatch(_hash_constraints(record), _hash_constraints(catalog_entry)):
        return "MANIFEST_CATALOG_HASH_MISMATCH"
    return None


def _locate_catalog_payload(
    asset_id: str,
    entry: dict[str, Any],
    storage: Path,
) -> tuple[Path | None, str | None, str | None]:
    """Validate a catalog payload path and return (path, status, reason)."""
    raw = entry.get("file")
    if not isinstance(raw, str) or not raw.strip():
        return None, _STATUS_MISSING, "CATALOG_FILE_MISSING"
    candidate = Path(raw)
    if not candidate.is_absolute():
        return None, _ASSET_UNSAFE_PATH, "UNSAFE_PATH_NOT_ABSOLUTE"
    try:
        if asset_catalog._is_library_redirect(candidate):
            return None, _ASSET_UNSAFE_PATH, "UNSAFE_PATH_SYMLINK_OR_REPARSE"
        asset_catalog._ensure_library_path_has_no_redirects(candidate)
    except asset_catalog.AssetLibraryError:
        return None, _ASSET_UNSAFE_PATH, "UNSAFE_PATH_SYMLINK_OR_REPARSE"
    except (OSError, RuntimeError, ValueError):
        return None, _ASSET_UNSAFE_PATH, "UNSAFE_PATH_OR_REDIRECT"
    try:
        info = candidate.lstat()
    except FileNotFoundError:
        return None, _STATUS_MISSING, "CATALOG_FILE_MISSING"
    except OSError:
        return None, _ASSET_UNREADABLE, "READ_FAILED"
    if _is_reparse_point(info) or not stat.S_ISREG(info.st_mode):
        return None, _ASSET_UNSAFE_PATH, "UNSAFE_PATH_NOT_REGULAR"
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError:
        return None, _STATUS_MISSING, "CATALOG_FILE_MISSING"
    except OSError:
        return None, _ASSET_UNREADABLE, "READ_FAILED"
    if os.path.normcase(str(candidate.absolute())) != os.path.normcase(str(resolved)):
        return None, _ASSET_UNSAFE_PATH, "UNSAFE_PATH_SYMLINK_OR_REPARSE"
    library_root = storage / "assets"
    allowed = {
        os.path.normcase(str((library_root / zone).resolve(strict=False)))
        for zone in ("local", "generated", "stock")
    }
    if os.path.normcase(str(resolved.parent)) not in allowed:
        return None, _ASSET_UNSAFE_PATH, "UNSAFE_PATH_OUTSIDE_LIBRARY"
    if resolved.stem != asset_id:
        return None, _ASSET_UNSAFE_PATH, "UNSAFE_PATH_ASSET_ID_MISMATCH"
    # The checks above already prove a regular payload inside an allowed
    # Library zone with a matching asset stem.  Do not call
    # asset_catalog._validated_asset_payload_path() here: its library_root()
    # would create the storage root/assets directory during a read-only scan.
    return resolved, None, None


def _storage_scope_for_path(root: Path, storage: Path, path: Path) -> str:
    resolved = path.resolve(strict=False)
    if _contained_relative(root, resolved) is not None:
        return "project"
    if _contained_relative(storage / "assets", resolved) is not None:
        return "asset_library"
    if _contained_relative(storage / "audio_library", resolved) is not None:
        return "audio_library"
    return "unknown"


def _lexical_catalog_scope(root: Path, storage: Path, entry: dict[str, Any]) -> str:
    raw = entry.get("file")
    if not isinstance(raw, str) or not raw.strip():
        return "unknown"
    candidate = Path(raw)
    if not candidate.is_absolute():
        return "unknown"
    resolved = candidate.resolve(strict=False)
    if _contained_relative(root, resolved) is not None:
        return "project"
    if _contained_relative(storage / "assets", resolved) is not None:
        return "asset_library"
    if _contained_relative(storage / "audio_library", resolved) is not None:
        return "audio_library"
    return "unknown"


def _infer_asset_type_from_ref(ref: str | None) -> str | None:
    if not isinstance(ref, str) or not ref:
        return None
    suffix = Path(ref).suffix.lower()
    if suffix in _VIDEO_SUFFIXES:
        return "video"
    if suffix in _IMAGE_SUFFIXES:
        return "image"
    if suffix in _AUDIO_SUFFIXES:
        return "audio"
    if suffix in _LUT_SUFFIXES:
        return "lut"
    return None


def _resource_type(
    ref: str,
    manifest_type: str | None,
    plugin_seed_keys: set[str],
) -> str:
    normalized = ref.replace("\\", "/").lstrip("/")
    if normalized == MANIFEST_REF:
        return "manifest"
    if normalized == REVIEW_STATE_REF:
        return "review_state"
    if normalized.startswith(".video-director/reviews/screenshots/"):
        return "review_screenshot"
    if normalized in plugin_seed_keys or normalized.startswith("plugins/"):
        return "plugin_persistent"
    if isinstance(manifest_type, str):
        mapped = _MANIFEST_TYPE_RESOURCE.get(manifest_type.strip().lower())
        if mapped:
            return mapped
    suffix = Path(normalized).suffix.lower()
    if suffix in {".html", ".htm"}:
        return "scene"
    if suffix == ".css":
        return "css"
    if suffix in {".js", ".mjs"}:
        return "js"
    if suffix in _FONT_SUFFIXES:
        return "font"
    if suffix in _LUT_SUFFIXES:
        return "lut"
    if suffix in _SUBTITLE_SUFFIXES:
        return "subtitle"
    if suffix in _VIDEO_SUFFIXES:
        return "media"
    if suffix in _IMAGE_SUFFIXES:
        return "image"
    if suffix in _AUDIO_SUFFIXES:
        return "audio"
    return "other"


def _asset_graph_file_status(
    node: dict[str, Any],
) -> tuple[str | None, str | None]:
    """Map legacy closure file statuses to explicit Asset Graph statuses."""
    status = node.get("status")
    reason = node.get("reason")
    reason_text = str(reason or "")
    if status == _STATUS_INVALID and (
        reason_text == "NOT_A_REGULAR_FILE"
        or "UNSAFE" in reason_text
        or "NOT_REGULAR" in reason_text
    ):
        return _ASSET_UNSAFE_PATH, reason
    if status == _STATUS_UNKNOWN:
        if "CHANGED_DURING_READ" in reason_text:
            return _ASSET_CHANGED_DURING_READ, reason
        if "READ_FAILED" in reason_text:
            return _ASSET_UNREADABLE, "READ_FAILED"
    return status, reason


def _asset_node(
    asset_id: str,
    *,
    status: str,
    reason: str | None,
    sha256: str | None,
    size_bytes: int | None,
    asset_type: str | None,
    storage_scope: str,
    catalog_content_hash: str | None = None,
    integrity_status: str = "UNKNOWN",
    integrity_reason: str | None = "NO_HASH_DECLARED",
) -> dict[str, Any]:
    return {
        "id": f"asset:{asset_id}",
        "node_type": "asset",
        "asset_id": asset_id,
        "status": status,
        "reason": reason,
        "sha256": sha256,
        "size_bytes": size_bytes,
        "asset_type": asset_type,
        "storage_scope": storage_scope,
        "catalog_content_hash": catalog_content_hash,
        "integrity_status": integrity_status,
        "integrity_reason": integrity_reason,
    }


def _manifest_external_is_shared_library(
    storage: Path, record: dict[str, Any] | None
) -> bool:
    if not record or record.get("bucket") != "external":
        return False
    raw = record.get("raw") or record.get("ref")
    if not isinstance(raw, str) or not raw:
        return False
    candidate = Path(raw)
    if not candidate.is_absolute():
        return False
    resolved = candidate.resolve(strict=False)
    return _contained_relative(storage / "assets", resolved) is not None


def _manifest_unresolved_reason(record: dict[str, Any]) -> str:
    reason = record.get("reason")
    if reason == "MANIFEST_PATH_ESCAPES_PROJECT":
        return "UNSAFE_PATH_TRAVERSAL"
    return "UNSAFE_PATH_OR_REDIRECT"


def _local_manifest_asset_status(
    manifest_record: dict[str, Any],
    file_node: dict[str, Any],
) -> tuple[str, str | None]:
    """Verify a project-local manifest asset against its stable file snapshot."""
    file_status = file_node.get("status")
    file_reason = str(file_node.get("reason") or "")
    if file_status == _STATUS_PRESENT:
        actual_sha = file_node.get("sha256")
        constraints = _hash_constraints(manifest_record)
        if not constraints and manifest_record.get("hash_declared"):
            return _ASSET_MANIFEST_CONTENT_MISMATCH, "MANIFEST_HASH_INVALID"
        if constraints and (
            not isinstance(actual_sha, str)
            or _actual_hash_mismatch(constraints, actual_sha)
        ):
            return _ASSET_MANIFEST_CONTENT_MISMATCH, "MANIFEST_CONTENT_MISMATCH"
        # No declared hash is backward-compatible: verify presence only and do
        # not invent an expected digest.
        return _STATUS_PRESENT, None
    if file_status == _STATUS_MISSING:
        return _STATUS_MISSING, "PROJECT_FILE_MISSING"
    if file_status in {_ASSET_CHANGED_DURING_READ, "CHANGED_DURING_READ"} or (
        file_status == _STATUS_UNKNOWN and "CHANGED_DURING_READ" in file_reason
    ):
        return _ASSET_CHANGED_DURING_READ, "CHANGED_DURING_READ"
    if file_status in {_ASSET_UNREADABLE, "UNREADABLE"} or (
        file_status == _STATUS_UNKNOWN and "READ_FAILED" in file_reason
    ):
        return _ASSET_UNREADABLE, "READ_FAILED"
    if file_status == _STATUS_UNKNOWN:
        return _STATUS_UNKNOWN, "UNKNOWN"
    if file_status in {_STATUS_INVALID, _ASSET_UNSAFE_PATH}:
        return _ASSET_UNSAFE_PATH, "UNSAFE_PATH_NOT_REGULAR"
    if file_status == _STATUS_UNRESOLVED:
        return _ASSET_UNSAFE_PATH, "UNSAFE_PATH_OR_REDIRECT"
    if file_status == _STATUS_EXCLUDED:
        return _STATUS_EXCLUDED, file_reason or "EXCLUDED"
    return _STATUS_UNKNOWN, file_reason or "UNKNOWN"


def _resolve_audio_library_asset(
    asset_id: str,
    manifest_record: dict[str, Any] | None,
    audio_library: _AudioLibraryState,
    root: Path,
    storage: Path,
    file_nodes_by_ref: dict[str, dict[str, Any]],
    clip_media_paths_by_asset: dict[str, list[str]],
) -> dict[str, Any] | None:
    """Resolve one identity in the registered audio_library domain.

    Returns ``None`` when this asset id has no audio-library relationship so
    the existing project/catalog/external machinery stays untouched.
    """
    manifest_type = (
        manifest_record.get("type") if manifest_record else None
    )
    if isinstance(manifest_type, str):
        manifest_type = manifest_type.strip().lower() or None
    clip_paths = list(clip_media_paths_by_asset.get(asset_id) or [])
    audio_root = storage / "audio_library"
    manifest_audio_scope = _manifest_record_points_to_audio_library(
        manifest_record, root, storage)
    clip_audio_scope = any(
        _lexical_path_under(audio_root, Path(path)) for path in clip_paths)
    entry = audio_library.entries.get(asset_id)
    if not (
        entry is not None
        or asset_id in audio_library.duplicate_ids
        or manifest_audio_scope
        or clip_audio_scope
    ):
        return None

    scope = "audio_library"
    base_type = manifest_type or (entry.asset_type if entry else None) or "audio"

    def error_node(
        status: str, reason: str | None, asset_type: str | None = None,
    ) -> dict[str, Any]:
        integrity_status, integrity_reason = _manifest_integrity_evidence(
            manifest_record, actual_sha=None, status=status, reason=reason)
        return _asset_node(
            asset_id,
            status=status,
            reason=reason,
            sha256=None,
            size_bytes=None,
            asset_type=asset_type or base_type,
            storage_scope=scope,
            integrity_status=integrity_status,
            integrity_reason=integrity_reason,
        )

    if audio_library.status == _STATUS_INVALID:
        return error_node(
            _AUDIO_LIBRARY_INVALID,
            audio_library.reason or _AUDIO_LIBRARY_INVALID,
        )
    if asset_id in audio_library.duplicate_ids:
        return error_node(
            _AUDIO_LIBRARY_DUPLICATE_ID, "AUDIO_MANIFEST_DUPLICATE_ID")
    if entry is None:
        manifest_lexical = _manifest_record_lexical_path(manifest_record, root)
        candidate_paths = list(clip_paths)
        if manifest_lexical is not None and _lexical_path_under(
                audio_root, manifest_lexical):
            candidate_paths.append(str(manifest_lexical))
        for candidate_path in candidate_paths:
            candidate_lexical = Path(candidate_path)
            if _audio_library_path_has_reparse(audio_root, candidate_lexical):
                return error_node(
                    _ASSET_UNSAFE_PATH, "UNSAFE_PATH_SYMLINK_OR_REPARSE")
            other_id = audio_library.by_path.get(_normcase_abs(candidate_lexical))
            if other_id and other_id != asset_id:
                return error_node(
                    _AUDIO_LIBRARY_IDENTITY_MISMATCH,
                    "AUDIO_LIBRARY_IDENTITY_FILE_MISMATCH",
                )
        reason = (
            "AUDIO_LIBRARY_MANIFEST_MISSING"
            if audio_library.status == "ABSENT"
            else _AUDIO_LIBRARY_ENTRY_MISSING
        )
        return error_node(_AUDIO_LIBRARY_ENTRY_MISSING, reason)
    if entry.status is not None:
        return error_node(
            entry.status,
            entry.reason or entry.status,
            asset_type=manifest_type or entry.asset_type or "audio",
        )

    # A registered identity must not be silently paired with another file
    # through a project Manifest row or a FilmDocument clip src.
    mismatch_status = _AUDIO_LIBRARY_IDENTITY_MISMATCH
    mismatch_reason = "AUDIO_LIBRARY_IDENTITY_FILE_MISMATCH"
    if (manifest_record is not None
            and not _manifest_record_matches_audio_entry(
                manifest_record, root, entry)):
        return error_node(mismatch_status, mismatch_reason)
    for clip_path in clip_paths:
        if (entry.lexical_path is None
                or _normcase_abs(Path(clip_path))
                != _normcase_abs(entry.lexical_path)):
            return error_node(mismatch_status, mismatch_reason)

    file_node = file_nodes_by_ref.get(entry.path_key) if entry.path_key else None
    asset_type = manifest_type or entry.asset_type or "audio"
    if file_node is None:
        return error_node(_STATUS_UNKNOWN, "AUDIO_LIBRARY_FILE_UNRESOLVED", asset_type)
    file_status = file_node.get("status")
    file_reason = str(file_node.get("reason") or "")
    if file_status != _STATUS_PRESENT:
        if file_status == _STATUS_MISSING:
            return error_node(_STATUS_MISSING, "AUDIO_LIBRARY_FILE_MISSING", asset_type)
        if file_status == _STATUS_UNKNOWN and "CHANGED_DURING_READ" in file_reason:
            return error_node(
                _ASSET_CHANGED_DURING_READ, "CHANGED_DURING_READ", asset_type)
        if file_status == _STATUS_UNKNOWN and "READ_FAILED" in file_reason:
            return error_node(_ASSET_UNREADABLE, "READ_FAILED", asset_type)
        if file_status == _STATUS_INVALID:
            return error_node(
                _ASSET_UNSAFE_PATH, "UNSAFE_PATH_NOT_REGULAR", asset_type)
        if file_status == _STATUS_UNRESOLVED:
            return error_node(
                _ASSET_UNSAFE_PATH, "UNSAFE_PATH_OR_REDIRECT", asset_type)
        if file_status == _STATUS_UNKNOWN:
            return error_node(_ASSET_UNREADABLE, "READ_FAILED", asset_type)
        return error_node(str(file_status), file_reason or None, asset_type)

    actual_sha = file_node.get("sha256")
    integrity_status, integrity_reason = _manifest_integrity_evidence(
        manifest_record, actual_sha=actual_sha,
        status=_STATUS_PRESENT, reason=None)
    return _asset_node(
        asset_id,
        status=_STATUS_PRESENT,
        reason=None,
        sha256=actual_sha,
        size_bytes=file_node.get("size_bytes"),
        asset_type=asset_type,
        storage_scope=scope,
        integrity_status=integrity_status,
        integrity_reason=integrity_reason,
    )


def _resolve_asset_node(
    asset_id: str,
    manifest_record: dict[str, Any] | None,
    catalog_assets: dict[str, dict[str, Any]],
    catalog_issue: dict[str, str] | None,
    root: Path,
    storage: Path,
    file_nodes_by_ref: dict[str, dict[str, Any]],
    audio_library: _AudioLibraryState,
    clip_media_paths_by_asset: dict[str, list[str]],
) -> dict[str, Any]:
    """Resolve one business asset id into an explicit Asset Graph node."""
    manifest_type = (
        manifest_record.get("type") if manifest_record else None
    )
    if isinstance(manifest_type, str):
        manifest_type = manifest_type.strip().lower() or None
    catalog_entry = catalog_assets.get(asset_id)
    file_node: dict[str, Any] | None = None
    if manifest_record and manifest_record.get("bucket") == "local":
        ref = manifest_record.get("ref")
        if isinstance(ref, str) and ref:
            file_node = file_nodes_by_ref.get(ref)
    storage_scope = (
        "project" if file_node is not None
        else "asset_library"
        if manifest_record and _manifest_external_is_shared_library(storage, manifest_record)
        else "external" if manifest_record and manifest_record.get("bucket") == "external"
        else "unknown"
    )
    asset_type = manifest_type
    sha256: str | None = None
    size_bytes: int | None = None
    if file_node is not None:
        if file_node["status"] == _STATUS_PRESENT:
            sha256 = file_node.get("sha256")
            size_bytes = file_node.get("size_bytes")
        asset_type = asset_type or _infer_asset_type_from_ref(file_node.get("ref"))
    if manifest_type is None and manifest_record and manifest_record.get("bucket") == "external":
        asset_type = _infer_asset_type_from_ref(manifest_record.get("raw"))

    # An explicit manifest traversal/escape is an unsafe path before any catalog
    # lookup or file read.
    if manifest_record and manifest_record.get("bucket") == "unresolved":
        integrity_status, integrity_reason = _manifest_integrity_evidence(
            manifest_record, actual_sha=None, status=_ASSET_UNSAFE_PATH,
            reason=_manifest_unresolved_reason(manifest_record))
        return _asset_node(
            asset_id,
            status=_ASSET_UNSAFE_PATH,
            reason=_manifest_unresolved_reason(manifest_record),
            sha256=sha256,
            size_bytes=size_bytes,
            asset_type=asset_type,
            storage_scope=storage_scope,
            integrity_status=integrity_status,
            integrity_reason=integrity_reason,
        )

    audio_library_node = _resolve_audio_library_asset(
        asset_id, manifest_record, audio_library, root, storage,
        file_nodes_by_ref, clip_media_paths_by_asset)
    if audio_library_node is not None:
        return audio_library_node

    # Project-local manifest records are verified against the stable-read file
    # snapshot, not against global Catalog health.  A matching local file must
    # not become a false Catalog/UNSAFE/UNREADABLE node when the global Catalog
    # is corrupt, unsafe or lacks the same business id.  Healthy Catalog-backed
    # shared Library/unknown-scope assets still take the catalog identity/path/
    # hash path below and remain Catalog-authoritative fail-closed.
    if (catalog_issue is not None or catalog_entry is None) and (
            manifest_record is not None
            and manifest_record.get("bucket") == "local"
            and file_node is not None):
        status, reason = _local_manifest_asset_status(
            manifest_record, file_node)
        integrity_status, integrity_reason = _manifest_integrity_evidence(
            manifest_record, actual_sha=sha256, status=status, reason=reason)
        return _asset_node(
            asset_id,
            status=status,
            reason=reason,
            sha256=sha256,
            size_bytes=size_bytes,
            asset_type=asset_type,
            storage_scope="project",
            integrity_status=integrity_status,
            integrity_reason=integrity_reason,
        )

    if catalog_issue is not None:
        status = (
            _ASSET_UNSAFE_PATH
            if catalog_issue.get("status") == _ASSET_UNSAFE_PATH
            else _ASSET_UNREADABLE
        )
        return _asset_node(
            asset_id,
            status=status,
            reason=catalog_issue.get("reason") or "CATALOG_UNREADABLE",
            sha256=sha256,
            size_bytes=size_bytes,
            asset_type=asset_type,
            storage_scope=storage_scope,
        )

    if catalog_entry is None:
        if (manifest_record is not None
                and manifest_record.get("bucket") == "missing"):
            return _asset_node(
                asset_id,
                status=_STATUS_MISSING,
                reason="MANIFEST_FILE_MISSING",
                sha256=sha256,
                size_bytes=size_bytes,
                asset_type=asset_type,
                storage_scope=storage_scope,
            )
        status = _ASSET_CATALOG_MISSING
        reason = "CATALOG_ENTRY_MISSING"
        if file_node is not None:
            file_status = file_node.get("status")
            file_reason = str(file_node.get("reason") or "")
            if file_status == _STATUS_UNKNOWN and "CHANGED_DURING_READ" in file_reason:
                status, reason = _ASSET_CHANGED_DURING_READ, "CHANGED_DURING_READ"
            elif file_status == _STATUS_UNKNOWN and "READ_FAILED" in file_reason:
                status, reason = _ASSET_UNREADABLE, "READ_FAILED"
            elif file_status == _STATUS_INVALID:
                status, reason = _ASSET_UNSAFE_PATH, "UNSAFE_PATH_NOT_REGULAR"
        return _asset_node(
            asset_id,
            status=status,
            reason=reason,
            sha256=sha256,
            size_bytes=size_bytes,
            asset_type=asset_type,
            storage_scope=storage_scope,
        )

    catalog_type = catalog_entry.get("type")
    if isinstance(catalog_type, str):
        catalog_type = catalog_type.strip().lower() or None
    else:
        catalog_type = None
    asset_type = catalog_type or asset_type
    catalog_content_hash = (
        catalog_entry.get("content_hash")
        if isinstance(catalog_entry.get("content_hash"), str)
        else None
    )
    payload_path, payload_status, payload_reason = _locate_catalog_payload(
        asset_id, catalog_entry, storage
    )
    if payload_status == _ASSET_UNSAFE_PATH:
        return _asset_node(
            asset_id,
            status=_ASSET_UNSAFE_PATH,
            reason=payload_reason or "UNSAFE_PATH",
            sha256=None,
            size_bytes=None,
            asset_type=asset_type,
            storage_scope=_lexical_catalog_scope(root, storage, catalog_entry),
        )
    if payload_status == _STATUS_MISSING:
        return _asset_node(
            asset_id,
            status=_STATUS_MISSING,
            reason=payload_reason or "CATALOG_FILE_MISSING",
            sha256=None,
            size_bytes=None,
            asset_type=asset_type,
            storage_scope=_lexical_catalog_scope(root, storage, catalog_entry),
            catalog_content_hash=catalog_content_hash,
        )
    if payload_status == _ASSET_UNREADABLE or payload_path is None:
        return _asset_node(
            asset_id,
            status=_ASSET_UNREADABLE,
            reason=payload_reason or "READ_FAILED",
            sha256=None,
            size_bytes=None,
            asset_type=asset_type,
            storage_scope=_lexical_catalog_scope(root, storage, catalog_entry),
            catalog_content_hash=catalog_content_hash,
        )

    storage_scope = _storage_scope_for_path(root, storage, payload_path)
    mismatch_reason = (
        _manifest_catalog_mismatch_reason(root, manifest_record, catalog_entry, payload_path)
        if manifest_record is not None
        else None
    )
    try:
        snapshot = _snapshot(payload_path)
    except OSError:
        return _asset_node(
            asset_id,
            status=_ASSET_UNREADABLE,
            reason="READ_FAILED",
            sha256=None,
            size_bytes=None,
            asset_type=asset_type,
            storage_scope=storage_scope,
            catalog_content_hash=catalog_content_hash,
        )
    if not snapshot["stable"]:
        return _asset_node(
            asset_id,
            status=_ASSET_CHANGED_DURING_READ,
            reason="CHANGED_DURING_READ",
            sha256=None,
            size_bytes=snapshot["size"],
            asset_type=asset_type,
            storage_scope=storage_scope,
            catalog_content_hash=catalog_content_hash,
        )
    actual_sha = snapshot["sha256"]
    size_bytes = snapshot["size"]
    manifest_expected = _hash_constraints(manifest_record) if manifest_record else []
    catalog_expected = _hash_constraints(catalog_entry)
    manifest_actual_mismatch = bool(manifest_expected) and _actual_hash_mismatch(
        manifest_expected, actual_sha
    )
    catalog_actual_mismatch = bool(catalog_expected) and _actual_hash_mismatch(
        catalog_expected, actual_sha
    )
    if mismatch_reason:
        status, reason = _ASSET_MANIFEST_MISMATCH, mismatch_reason
    elif manifest_actual_mismatch:
        status, reason = _ASSET_MANIFEST_MISMATCH, "MANIFEST_CONTENT_MISMATCH"
    elif catalog_actual_mismatch:
        status, reason = _ASSET_CONTENT_MISMATCH, "CATALOG_CONTENT_HASH_MISMATCH"
    else:
        status, reason = _STATUS_PRESENT, None
    integrity_record = manifest_record if manifest_record is not None else catalog_entry
    integrity_status, integrity_reason = _manifest_integrity_evidence(
        integrity_record, actual_sha=actual_sha, status=status, reason=reason)
    return _asset_node(
        asset_id,
        status=status,
        reason=reason,
        sha256=actual_sha,
        size_bytes=size_bytes,
        asset_type=asset_type,
        storage_scope=storage_scope,
        catalog_content_hash=catalog_content_hash,
        integrity_status=integrity_status,
        integrity_reason=integrity_reason,
    )


def _parse_clip_grade(attrs: dict[str, Any]) -> dict[str, Any] | None:
    if "data-film-grade" not in attrs:
        return None
    raw = attrs.get("data-film-grade")
    if isinstance(raw, dict):
        value: Any = raw
    elif isinstance(raw, str):
        try:
            value = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            return {"invalid": True, "lut_asset_id": None}
    else:
        return {"invalid": True, "lut_asset_id": None}
    if not isinstance(value, dict):
        return {"invalid": True, "lut_asset_id": None}
    lut_asset_id = None
    lut = value.get("lut")
    if isinstance(lut, dict) and isinstance(lut.get("asset_id"), str):
        candidate = lut["asset_id"].strip()
        if candidate:
            lut_asset_id = candidate
    return {"invalid": False, "lut_asset_id": lut_asset_id}


def _file_ref_storage_scope(root: Path, storage: Path, ref: str) -> str:
    candidate = Path(os.path.abspath(os.path.normpath(str(root / ref))))
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        resolved = candidate
    return _storage_scope_for_path(root, storage, resolved)


def _legacy_narration_asset_is_local_only(
    clip_ids: list[str],
    clip_legacy_refs: dict[str, str | None],
    *,
    file_nodes_by_ref: dict[str, dict[str, Any]],
    manifest_records_by_id: dict[str, dict[str, Any]],
    manifest_state: str,
    catalog_assets: dict[str, dict[str, Any]],
    catalog_issue: dict[str, str] | None,
    catalog_status: str,
    audio_library: _AudioLibraryState,
) -> bool:
    """True only when every reference is the exact verified legacy clip form.

    The synthetic legacy identity must not shadow a registered Manifest,
    Catalog, or audio-library identity, and it is only resolved when the exact
    project-local file node is already PRESENT after the strict redirect-free
    path checks.
    """
    if not clip_ids:
        return False
    refs: set[str] = set()
    for clip_id in clip_ids:
        ref = clip_legacy_refs.get(clip_id)
        if not ref:
            return False
        refs.add(ref)
    if len(refs) != 1:
        return False
    ref = next(iter(refs))
    if _LEGACY_NARRATION_ASSET_ID in manifest_records_by_id:
        return False
    if manifest_state not in {"PRESENT", "ABSENT"}:
        return False
    if catalog_issue is not None or catalog_status not in {"PRESENT", "ABSENT"}:
        return False
    if _LEGACY_NARRATION_ASSET_ID in catalog_assets:
        return False
    if audio_library.status == _STATUS_INVALID:
        return False
    if _LEGACY_NARRATION_ASSET_ID in audio_library.entries:
        return False
    if _LEGACY_NARRATION_ASSET_ID in audio_library.duplicate_ids:
        return False
    file_node = file_nodes_by_ref.get(ref)
    return bool(file_node and file_node.get("status") == _STATUS_PRESENT)


def _build_asset_graph(
    *,
    project_id: str,
    root: Path,
    storage: Path,
    film_status: str,
    film_sha: str | None,
    film_revision: str | None,
    doc: dict[str, Any] | None,
    closure_nodes: dict[str, dict[str, Any]],
    closure_edges: list[dict[str, str]],
    manifest_records: list[dict[str, Any]],
    manifest_state: str,
    catalog_assets: dict[str, dict[str, Any]],
    catalog_issue: dict[str, str] | None,
    catalog_status: str,
    plugin_seed_keys: set[str],
    audio_library: _AudioLibraryState,
    clip_media_paths_by_asset: dict[str, list[str]],
) -> dict[str, Any]:
    graph_nodes: dict[str, dict[str, Any]] = {}
    edges: set[tuple[str, str, str]] = set()

    manifest_type_by_ref: dict[str, str] = {}
    manifest_records_by_id: dict[str, dict[str, Any]] = {}
    for record in manifest_records:
        ref = record.get("ref")
        if record.get("bucket") == "local" and isinstance(ref, str) and ref:
            record_type = record.get("type")
            if isinstance(record_type, str) and record_type and ref not in manifest_type_by_ref:
                manifest_type_by_ref[ref] = record_type
        asset_id = record.get("id")
        if isinstance(asset_id, str) and asset_id and asset_id not in manifest_records_by_id:
            manifest_records_by_id[asset_id] = record

    file_nodes_by_ref: dict[str, dict[str, Any]] = {}
    for ref in sorted(closure_nodes):
        node = closure_nodes[ref]
        resource_type = _resource_type(
            ref, manifest_type_by_ref.get(ref), plugin_seed_keys
        )
        file_status, file_reason = _asset_graph_file_status(node)
        file_node = {
            "id": f"file:{ref}",
            "node_type": "file",
            "ref": ref,
            "resource_type": resource_type,
            "status": file_status,
            "reason": file_reason,
            "sha256": node.get("sha256"),
            "size_bytes": node.get("size_bytes"),
            "storage_scope": _file_ref_storage_scope(root, storage, ref),
        }
        graph_nodes[file_node["id"]] = file_node
        file_nodes_by_ref[ref] = file_node

    project_node_id = f"project:{project_id}"
    graph_nodes[project_node_id] = {
        "id": project_node_id,
        "node_type": "project",
        "project_id": project_id,
    }
    film_node_id = f"film:{project_id}"
    graph_nodes[film_node_id] = {
        "id": film_node_id,
        "node_type": "film_document",
        "project_id": project_id,
        "ref": fd.FILM_NAME,
        "status": film_status,
        "revision": film_revision,
        "sha256": film_sha,
    }
    edges.add((project_node_id, "contains", film_node_id))
    if f"file:{fd.FILM_NAME}" in graph_nodes:
        edges.add((film_node_id, "references", f"file:{fd.FILM_NAME}"))
    if f"file:{MANIFEST_REF}" in graph_nodes:
        edges.add((project_node_id, "references", f"file:{MANIFEST_REF}"))
    if f"file:{REVIEW_STATE_REF}" in graph_nodes:
        edges.add((project_node_id, "references", f"file:{REVIEW_STATE_REF}"))

    asset_refs: dict[str, dict[str, Any]] = {}
    for asset_id, record in manifest_records_by_id.items():
        asset_refs[asset_id] = {
            "clips": [],
            "grades": [],
            "manifest": record,
        }

    clip_legacy_narration_refs: dict[str, str | None] = {}
    grade_issues: list[dict[str, Any]] = []
    if doc is not None:
        for track in doc.get("tracks", []) or []:
            track_id = str(track.get("id") or "")
            if not track_id:
                continue
            track_node_id = f"track:{track_id}"
            graph_nodes[track_node_id] = {
                "id": track_node_id,
                "node_type": "track",
                "track_id": track_id,
            }
            edges.add((film_node_id, "contains", track_node_id))
            for clip in track.get("clips", []) or []:
                clip_id = str(clip.get("id") or "")
                if not clip_id:
                    continue
                clip_node_id = f"clip:{clip_id}"
                clip_tag = str(clip.get("tag") or "")
                graph_nodes[clip_node_id] = {
                    "id": clip_node_id,
                    "node_type": "clip",
                    "clip_id": clip_id,
                    "tag": clip_tag,
                    "track_id": track_id,
                }
                edges.add((track_node_id, "contains", clip_node_id))
                attrs = clip.get("attrs") or {}
                clip_legacy_narration_refs[clip_id] = _legacy_narration_clip_ref(clip)
                src = str(attrs.get("src") or "").split("#", 1)[0].strip()
                if src:
                    key = _resolve_local(src, fd.FILM_NAME, project_id)
                    if not key:
                        lexical = _audio_library_lexical_for_reference(src, root)
                        audio_entry = _audio_library_entry_for_lexical(
                            audio_library, lexical)
                        if audio_entry is not None and audio_entry.path_key:
                            key = audio_entry.path_key
                    if key and f"file:{key}" in graph_nodes:
                        edges.add((clip_node_id, "references", f"file:{key}"))
                asset_id = str(attrs.get("data-asset-id") or "").strip()
                if asset_id:
                    ref_info = asset_refs.setdefault(
                        asset_id, {"clips": [], "grades": [], "manifest": None}
                    )
                    if clip_id not in ref_info["clips"]:
                        ref_info["clips"].append(clip_id)
                grade = _parse_clip_grade(attrs)
                if grade is not None:
                    grade_node_id = f"grade:{clip_id}"
                    graph_nodes[grade_node_id] = {
                        "id": grade_node_id,
                        "node_type": "grade",
                        "clip_id": clip_id,
                        "status": "INVALID" if grade["invalid"] else _STATUS_PRESENT,
                        "reason": "GRADE_INVALID" if grade["invalid"] else None,
                        "lut_asset_id": grade.get("lut_asset_id"),
                    }
                    edges.add((clip_node_id, "renders-with", grade_node_id))
                    if grade["invalid"]:
                        grade_issues.append({
                            "node_id": grade_node_id,
                            "asset_id": None,
                            "ref": clip_id,
                            "status": _STATUS_INVALID,
                            "reason": "GRADE_INVALID",
                        })
                    lut_asset_id = grade.get("lut_asset_id")
                    if lut_asset_id:
                        ref_info = asset_refs.setdefault(
                            lut_asset_id, {"clips": [], "grades": [], "manifest": None}
                        )
                        if clip_id not in ref_info["grades"]:
                            ref_info["grades"].append(clip_id)
                        edges.add((grade_node_id, "renders-with", f"asset:{lut_asset_id}"))

    narration_info = asset_refs.get(_LEGACY_NARRATION_ASSET_ID)
    if (narration_info is not None
            and not narration_info.get("grades")
            and _legacy_narration_asset_is_local_only(
                narration_info.get("clips", []),
                clip_legacy_narration_refs,
                file_nodes_by_ref=file_nodes_by_ref,
                manifest_records_by_id=manifest_records_by_id,
                manifest_state=manifest_state,
                catalog_assets=catalog_assets,
                catalog_issue=catalog_issue,
                catalog_status=catalog_status,
                audio_library=audio_library,
            )):
        del asset_refs[_LEGACY_NARRATION_ASSET_ID]

    for asset_id in sorted(asset_refs):
        info = asset_refs[asset_id]
        manifest_record = info.get("manifest") or manifest_records_by_id.get(asset_id)
        asset_node = _resolve_asset_node(
            asset_id,
            manifest_record,
            catalog_assets,
            catalog_issue,
            root,
            storage,
            file_nodes_by_ref,
            audio_library,
            clip_media_paths_by_asset,
        )
        graph_nodes[asset_node["id"]] = asset_node
        audio_library_asset_entry = audio_library.entries.get(asset_id)
        if (audio_library_asset_entry is not None
                and audio_library_asset_entry.path_key
                and f"file:{audio_library_asset_entry.path_key}" in graph_nodes):
            edges.add((
                asset_node["id"], "references",
                f"file:{audio_library_asset_entry.path_key}",
            ))
        manifest_file_node = f"file:{MANIFEST_REF}"
        if manifest_record is not None and manifest_file_node in graph_nodes:
            if _hash_constraints(manifest_record):
                edges.add((manifest_file_node, "version-pins", asset_node["id"]))
            else:
                edges.add((manifest_file_node, "references", asset_node["id"]))
            if manifest_record.get("bucket") == "local":
                ref = manifest_record.get("ref")
                if isinstance(ref, str) and ref and f"file:{ref}" in graph_nodes:
                    edges.add((asset_node["id"], "references", f"file:{ref}"))
        for clip_id in info.get("clips", []):
            clip_node_id = f"clip:{clip_id}"
            if clip_node_id in graph_nodes:
                edges.add((clip_node_id, "references", asset_node["id"]))
        for clip_id in info.get("grades", []):
            grade_node_id = f"grade:{clip_id}"
            if grade_node_id in graph_nodes:
                edges.add((grade_node_id, "renders-with", asset_node["id"]))

    # Map legacy closure edges into the Asset Graph vocabulary.
    for edge in closure_edges:
        parent_ref = edge.get("from")
        child_ref = edge.get("to")
        relation = edge.get("relation")
        if parent_ref not in file_nodes_by_ref or child_ref not in file_nodes_by_ref:
            continue
        parent_id = f"file:{parent_ref}"
        child_id = f"file:{child_ref}"
        child_type = file_nodes_by_ref[child_ref].get("resource_type")
        if relation == "review":
            if child_type == "review_screenshot":
                edges.add((child_id, "sidecar-of", parent_id))
            else:
                edges.add((parent_id, "references", child_id))
        elif relation == "manifest":
            edges.add((parent_id, "references", child_id))
        elif relation in {"references", "imports"}:
            if child_type == "subtitle":
                edges.add((child_id, "sidecar-of", parent_id))
            else:
                edges.add((parent_id, relation, child_id))
        else:
            edges.add((parent_id, "references", child_id))

    for ref, file_node in file_nodes_by_ref.items():
        if file_node.get("resource_type") == "plugin_persistent":
            edges.add((project_node_id, "references", f"file:{ref}"))

    asset_nodes_sorted = sorted(
        (node for node in graph_nodes.values() if node.get("node_type") == "asset"),
        key=lambda node: node["id"],
    )
    content_digests: dict[str, list[str]] = {}
    for node in graph_nodes.values():
        if node.get("node_type") not in {"file", "asset"}:
            continue
        digest = node.get("sha256")
        if isinstance(digest, str) and digest:
            content_digests.setdefault(digest, []).append(node["id"])

    issues: list[dict[str, Any]] = []
    if catalog_issue is not None:
        issues.append({
            "node_id": "catalog",
            "asset_id": None,
            "ref": "asset_catalog",
            "status": catalog_issue.get("status"),
            "reason": catalog_issue.get("reason"),
        })
    for node in asset_nodes_sorted:
        if node.get("status") != _STATUS_PRESENT:
            issues.append({
                "node_id": node["id"],
                "asset_id": node.get("asset_id"),
                "ref": None,
                "status": node.get("status"),
                "reason": node.get("reason"),
            })
    issues.extend(grade_issues)
    issues.sort(key=lambda item: (
        str(item.get("status") or ""),
        str(item.get("reason") or ""),
        str(item.get("node_id") or ""),
        str(item.get("asset_id") or ""),
    ))

    graph_edges = [
        {"from": source, "to": target, "relation": relation}
        for source, relation, target in sorted(edges)
        if relation in _ASSET_RELATIONS
    ]
    nodes_sorted = [graph_nodes[key] for key in sorted(graph_nodes)]
    return {
        "schema_version": 1,
        "catalog": {
            "status": catalog_status,
            "reason": catalog_issue.get("reason") if catalog_issue else None,
        },
        "audio_library": {
            "status": audio_library.status,
            "reason": audio_library.reason,
            "entry_count": len(audio_library.entries),
            "duplicate_id_count": len(audio_library.duplicate_ids),
        },
        "node_count": len(nodes_sorted),
        "edge_count": len(graph_edges),
        "asset_count": len(asset_nodes_sorted),
        "nodes": nodes_sorted,
        "edges": graph_edges,
        "issues": issues,
        "duplicate_content": {
            digest: sorted(ids)
            for digest, ids in sorted(content_digests.items())
            if len(ids) > 1
        },
    }


_MISSING_LIKE_ASSET_STATUSES = frozenset({
    _STATUS_MISSING,
    _ASSET_CATALOG_MISSING,
    _AUDIO_LIBRARY_ENTRY_MISSING,
})


def _asset_issue_propagation(
    asset_graph: dict[str, Any],
    local_ref_by_id: dict[str, str],
    missing_refs: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Copy Asset Graph issues into the legacy closure summary buckets.

    Existing consumers read ``missing``/``unresolved`` rather than
    ``asset_graph.issues`` or custom node statuses.  Missing-like shared issues
    go to ``missing``; integrity failures go to ``unresolved``.  External-scope
    Asset ID records already belong to the declared ``external`` list, so their
    Catalog-missing node stays visible in ``asset_graph.issues`` without
    turning an explicitly external reference into a broken local dependency.

    The boolean reports whether an Asset Graph missing issue was seen (even
    when its project-relative file node already covers the detailed ``missing``
    entry).  The caller then adds one aggregate unresolved blocker so legacy
    audit consumers cannot report a missing-only Asset Graph closure as VALID.
    """
    nodes = asset_graph.get("nodes")
    scopes: dict[str, str] = {}
    if isinstance(nodes, list):
        for node in nodes:
            if (isinstance(node, dict) and node.get("node_type") == "asset"
                    and isinstance(node.get("id"), str)):
                scopes[node["id"]] = str(node.get("storage_scope") or "")
    missing_entries: list[dict[str, Any]] = []
    unresolved_entries: list[dict[str, Any]] = []
    has_missing_issue = False
    issues = asset_graph.get("issues")
    if not isinstance(issues, list):
        return missing_entries, unresolved_entries, has_missing_issue
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        node_id = issue.get("node_id")
        asset_id = issue.get("asset_id")
        if isinstance(node_id, str) and scopes.get(node_id) == "external":
            continue
        status = issue.get("status")
        reason = issue.get("reason") or status or "ASSET_GRAPH_ISSUE"
        entry = dict(issue)
        entry["reason"] = reason
        local_ref = (
            local_ref_by_id.get(asset_id) if isinstance(asset_id, str) else None)
        if status in _MISSING_LIKE_ASSET_STATUSES:
            has_missing_issue = True
            if local_ref:
                # A project-local missing file already appears in legacy
                # ``missing`` from its file node; do not duplicate it.
                if local_ref in missing_refs:
                    continue
                entry["ref"] = local_ref
                entry["discovered_from"] = MANIFEST_REF
            else:
                entry["ref"] = (
                    (node_id if isinstance(node_id, str) and node_id else None)
                    or (f"asset:{asset_id}" if asset_id else None)
                    or "asset_graph"
                )
                entry["discovered_from"] = "asset_graph"
            missing_entries.append(entry)
            continue
        if local_ref:
            entry["ref"] = local_ref
            entry["discovered_from"] = MANIFEST_REF
        else:
            entry["ref"] = (
                issue.get("ref")
                or (node_id if isinstance(node_id, str) and node_id else None)
                or (f"asset:{asset_id}" if asset_id else None)
                or "asset_graph"
            )
            entry["discovered_from"] = "asset_graph"
        unresolved_entries.append(entry)
    return missing_entries, unresolved_entries, has_missing_issue


def _missing_identity(item: dict[str, Any]) -> tuple[str, ...]:
    return (
        str(item.get("ref") or ""),
        str(item.get("status") or ""),
        str(item.get("reason") or ""),
        str(item.get("sha256") or ""),
        str(item.get("discovered_from") or ""),
        str(item.get("asset_id") or ""),
    )


def _normalize_missing(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, ...]] = set()
    unique: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        key = _missing_identity(item)
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    unique.sort(key=_missing_identity)
    return unique


def _unresolved_identity(item: dict[str, Any]) -> tuple[str, ...]:
    return (
        str(item.get("ref") or ""),
        str(item.get("discovered_from") or ""),
        str(item.get("reason") or ""),
        str(item.get("status") or ""),
        str(item.get("location") or ""),
        str(item.get("kind") or ""),
        str(item.get("node_id") or ""),
        str(item.get("asset_id") or ""),
    )


def _missing_dependency_blocker() -> dict[str, Any]:
    """One bounded aggregate marker for a missing-only Asset Graph closure."""
    return {
        "ref": "<missing-dependencies>",
        "discovered_from": "closure",
        "reason": "ASSET_DEPENDENCY_MISSING",
    }


def _normalize_unresolved(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, ...]] = set()
    unique: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        key = _unresolved_identity(item)
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    unique.sort(key=_unresolved_identity)
    return unique


def compute_dependency_closure(
    project_id: str,
    *,
    seed_sources: Iterable[str] | None = None,
    max_nodes: int = 5000,
) -> dict[str, Any]:
    """Compute the read-only local dependency closure and Asset Graph of a film.

    ``seed_sources`` may add explicit project-relative references (e.g. plugin
    persistent resources) on top of ``film.html`` and its parsed clip sources.
    Returns a report; never writes to the project.
    """
    pid = fd.validate_project_id(project_id)
    storage_source = _readonly_storage_root()
    # Validate the original, un-resolved storage and project paths first:
    # resolve() would follow a symlink/junction and erase the redirect evidence.
    _assert_lexical_ancestry_safe(
        storage_source, code="STORAGE_PATH_UNSAFE", label="storage 根")
    _assert_lexical_ancestry_safe(
        storage_source / pid, code="PROJECT_PATH_UNSAFE", label="项目根")
    storage = storage_source.resolve()
    root = _readonly_project_root(pid, storage)  # read-only, never mkdirs
    audio_library = _load_audio_library_readonly(storage, root)

    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, str]] = []
    externals: list[dict[str, str]] = []
    unresolved: list[dict[str, str]] = []
    film_status = _STATUS_MISSING
    film_sha: str | None = None
    film_text: str | None = None

    film_path = root / fd.FILM_NAME
    if film_path.is_file() and not film_path.is_symlink():
        film_status = _STATUS_PRESENT
        try:
            snapshot = _snapshot(film_path)
        except OSError:
            film_status = _STATUS_UNKNOWN
        else:
            if snapshot["stable"]:
                film_sha = snapshot["sha256"]
                try:
                    film_text = snapshot["data"].decode("utf-8")
                except UnicodeDecodeError:
                    film_text = None
            else:
                film_status = _STATUS_UNKNOWN

    doc = _parse_film_document(film_text)
    legacy_narration_refs = _legacy_narration_refs(doc)
    film_revision = (
        fd.revision_of(film_text)
        if film_text is not None and film_status == _STATUS_PRESENT
        else None
    )

    queue: list[tuple[str, str, str | None]] = []
    seeds: list[str] = []
    if film_status == _STATUS_PRESENT:
        seeds.append(fd.FILM_NAME)
    clip_media_paths_by_asset: dict[str, list[str]] = {}
    audio_asset_seed_keys: list[str] = []
    # Clip seeds come from the exact film snapshot that produced the hash.
    if doc is not None:
        for track in doc.get("tracks", []) or []:
            for clip in track.get("clips", []) or []:
                attrs = clip.get("attrs") or {}
                src = str(attrs.get("src") or "").split("#", 1)[0].strip()
                if src and src not in seeds:
                    seeds.append(src)
                asset_id = str(attrs.get("data-asset-id") or "").strip()
                if asset_id:
                    lexical = _audio_library_lexical_for_reference(src, root)
                    if lexical is not None:
                        clip_media_paths_by_asset.setdefault(asset_id, []).append(
                            _normcase_abs(lexical))
                    audio_entry = audio_library.entries.get(asset_id)
                    if (audio_entry is not None and audio_entry.path_key
                            and audio_entry.status in (None, _STATUS_MISSING)
                            and audio_entry.path_key not in audio_asset_seed_keys):
                        audio_asset_seed_keys.append(audio_entry.path_key)
    plugin_seed_keys: set[str] = set()
    if seed_sources:
        for item in seed_sources:
            raw = str(item).split("#", 1)[0].strip()
            if not raw:
                continue
            seeds.append(raw)
            key = _resolve_local(raw, fd.FILM_NAME, pid)
            if key:
                plugin_seed_keys.add(key)
    for item in seeds:
        key = _resolve_local(item, fd.FILM_NAME, pid) if item else None
        if key:
            queue.append((key, "seed", None))
            continue
        audio_key = _audio_library_seed_key(
            item, root, storage, audio_library) if item else None
        if audio_key:
            queue.append((audio_key, "audio_library", None))
    for audio_key in audio_asset_seed_keys:
        queue.append((audio_key, "audio_library", None))

    catalog_assets, catalog_issue, catalog_status = _load_catalog_readonly(storage)

    manifest_state, manifest_reason = _manifest_state(root)
    if manifest_state == "PRESENT":
        queue.append((MANIFEST_REF, "seed", None))
    elif manifest_state == "INVALID":
        nodes[MANIFEST_REF] = {
            "ref": MANIFEST_REF,
            "kind": "invalid",
            "status": _STATUS_INVALID,
            "size_bytes": None,
            "sha256": None,
            "reason": manifest_reason or "MANIFEST_NOT_REGULAR",
        }

    review_exists, _review_local, _review_externals, _review_unresolved, review_error = (
        _review_state_readonly(pid, root)
    )
    if review_error:
        nodes[REVIEW_STATE_REF] = {
            "ref": REVIEW_STATE_REF,
            "kind": "invalid",
            "status": _STATUS_INVALID,
            "size_bytes": None,
            "sha256": None,
            "reason": review_error,
        }
    elif review_exists:
        queue.append((REVIEW_STATE_REF, "seed", None))

    duplicate_bytes: dict[str, list[str]] = {}
    manifest_records: list[dict[str, Any]] = []

    while queue:
        key, relation, parent = queue.pop(0)
        if key in nodes:
            if parent is not None:
                edges.append({"from": parent, "to": key, "relation": relation})
            continue
        if len(nodes) >= max_nodes:
            unresolved.append({"ref": key, "reason": "NODE_BUDGET_EXCEEDED"})
            continue
        if _is_protected(key):
            nodes[key] = {
                "ref": key,
                "kind": "protected",
                "status": _STATUS_EXCLUDED,
                "size_bytes": None,
                "sha256": None,
                "reason": "PROTECTED_PROJECT_INTERNAL_PATH",
            }
            if parent is not None:
                edges.append({"from": parent, "to": key, "relation": relation})
            continue
        if _is_rebuildable(key):
            size = None
            try:
                size = _readonly_media_path(pid, key, root, storage).stat().st_size
            except (fd.FilmError, OSError):
                pass
            nodes[key] = {
                "ref": key,
                "kind": "rebuildable",
                "status": _STATUS_EXCLUDED,
                "size_bytes": size,
                "sha256": None,
                "reason": "REBUILDABLE_OUTPUT",
            }
            if parent is not None:
                edges.append({"from": parent, "to": key, "relation": relation})
            continue
        if key in legacy_narration_refs:
            legacy_status, legacy_reason = _legacy_narration_file_state(root, key)
            if legacy_status != _STATUS_PRESENT:
                nodes[key] = {
                    "ref": key,
                    "kind": "missing" if legacy_status == _STATUS_MISSING else "invalid",
                    "status": legacy_status,
                    "size_bytes": None,
                    "sha256": None,
                    "reason": legacy_reason,
                }
                if parent is not None:
                    edges.append({"from": parent, "to": key, "relation": relation})
                if legacy_status != _STATUS_MISSING:
                    unresolved.append({
                        "ref": key,
                        "discovered_from": parent or fd.FILM_NAME,
                        "reason": legacy_reason or "UNSAFE_PATH",
                    })
                continue
        try:
            path = _readonly_media_path(pid, key, root, storage)
        except fd.FilmError as exc:
            status = _STATUS_UNRESOLVED if int(getattr(exc, "status", 0) or 0) == 403 else _STATUS_MISSING
            nodes[key] = {
                "ref": key,
                "kind": "missing",
                "status": status,
                "size_bytes": None,
                "sha256": None,
                "reason": str(exc),
            }
            if parent is not None:
                edges.append({"from": parent, "to": key, "relation": relation})
            continue
        if path.is_symlink() or not path.is_file():
            nodes[key] = {
                "ref": key,
                "kind": "invalid",
                "status": _STATUS_INVALID if path.exists() else _STATUS_MISSING,
                "size_bytes": None,
                "sha256": None,
                "reason": "NOT_A_REGULAR_FILE",
            }
            if parent is not None:
                edges.append({"from": parent, "to": key, "relation": relation})
            continue
        try:
            snapshot = _snapshot(path)
        except OSError:
            nodes[key] = {
                "ref": key,
                "kind": "unreadable",
                "status": _STATUS_UNKNOWN,
                "size_bytes": None,
                "sha256": None,
                "reason": "READ_FAILED",
            }
            if parent is not None:
                edges.append({"from": parent, "to": key, "relation": relation})
            continue
        digest, size, stable = snapshot["sha256"], snapshot["size"], snapshot["stable"]
        status = _STATUS_PRESENT if stable else _STATUS_UNKNOWN
        nodes[key] = {
            "ref": key,
            "kind": "file",
            "status": status,
            "size_bytes": size,
            "sha256": digest if stable else None,
            "reason": None if stable else "CHANGED_DURING_READ",
        }
        if parent is not None:
            edges.append({"from": parent, "to": key, "relation": relation})
        if stable:
            duplicate_bytes.setdefault(digest, []).append(key)
        if key == MANIFEST_REF:
            if not stable:
                continue
            (
                _manifest_refs,
                _manifest_externals,
                _manifest_unresolved,
                manifest_error,
                manifest_records,
            ) = _manifest_declared_references(root, snapshot["data"])
            if manifest_error:
                nodes[key]["status"] = _STATUS_INVALID
                nodes[key]["reason"] = manifest_error
                manifest_records = []
                continue
            seen_local: set[str] = set()
            for record in manifest_records:
                bucket = record.get("bucket")
                if bucket == "external":
                    record_id = record.get("id")
                    if (
                        isinstance(record_id, str)
                        and record_id in catalog_assets
                    ) or _manifest_external_is_shared_library(storage, record):
                        # Catalog-owned shared library assets are represented as
                        # Asset Catalog Asset nodes, never as plain externals.
                        continue
                    if _manifest_record_is_audio_library_domain(
                            record, root, storage, audio_library):
                        audio_entry = (
                            audio_library.entries.get(record_id)
                            if isinstance(record_id, str) else None
                        )
                        if (audio_entry is not None and audio_entry.path_key
                                and audio_entry.status in (None, _STATUS_MISSING)
                                and _manifest_record_matches_audio_entry(
                                    record, root, audio_entry)):
                            child = audio_entry.path_key
                            if child not in nodes:
                                queue.append((child, "manifest", key))
                            else:
                                edges.append({
                                    "from": key, "to": child,
                                    "relation": "manifest",
                                })
                        continue
                    externals.append({
                        "ref": record.get("ref"),
                        "discovered_from": key,
                    })
                elif bucket == "unresolved":
                    unresolved.append({
                        "ref": record.get("ref"),
                        "discovered_from": key,
                        "reason": record.get("reason") or "UNRESOLVABLE_REFERENCE",
                    })
                elif bucket == "local":
                    child = record.get("ref")
                    if not isinstance(child, str) or not child or child == key:
                        continue
                    if child in seen_local:
                        continue
                    seen_local.add(child)
                    if child not in nodes:
                        queue.append((child, "manifest", key))
                    else:
                        edges.append({"from": key, "to": child, "relation": "manifest"})
            continue
        if key == REVIEW_STATE_REF:
            if not stable:
                continue
            _exists, review_local, review_externals, review_unresolved, review_parse_error = (
                _review_state_readonly(pid, root, data=snapshot["data"])
            )
            if review_parse_error:
                nodes[key]["status"] = _STATUS_INVALID
                nodes[key]["reason"] = review_parse_error
                continue
            for external_ref in review_externals:
                externals.append({
                    "ref": external_ref,
                    "discovered_from": key,
                })
            for unresolved_ref, unresolved_reason in review_unresolved:
                unresolved.append({
                    "ref": unresolved_ref,
                    "discovered_from": key,
                    "reason": unresolved_reason,
                })
            for child, child_relation in review_local:
                if child not in nodes:
                    queue.append((child, child_relation, key))
                else:
                    edges.append({"from": key, "to": child, "relation": child_relation})
            continue
        suffix = path.suffix.lower()
        # Only a stable snapshot may contribute dependency edges: hashing one
        # content version and parsing another would break content addressing.
        if suffix in _DISCOVER_SUFFIXES and stable:
            try:
                text = snapshot["data"].decode("utf-8")
            except UnicodeDecodeError:
                nodes[key]["reason"] = "NON_UTF8_DISCOVERY_SKIPPED"
                continue
            for discovered in _discover(
                    key, suffix, text, pid, root, storage, audio_library):
                child_relation = discovered.relation
                child = discovered.ref
                child_reason = discovered.reason
                if child_relation == "external":
                    externals.append({"ref": child, "discovered_from": key})
                    continue
                if child_relation == "unresolved":
                    entry = {
                        "ref": child,
                        "discovered_from": key,
                        "reason": child_reason or "UNRESOLVABLE_REFERENCE",
                    }
                    if discovered.kind:
                        entry["kind"] = discovered.kind
                    if discovered.location:
                        entry["location"] = f"{key}:{discovered.location}"
                    if discovered.specifier:
                        entry["specifier"] = discovered.specifier
                    unresolved.append(entry)
                    continue
                if child_relation == "unsafe":
                    unresolved.append({
                        "ref": child,
                        "discovered_from": key,
                        "reason": "UNSAFE_REFERENCE",
                    })
                    continue
                if child not in nodes:
                    queue.append((child, child_relation, key))
                else:
                    edges.append({"from": key, "to": child, "relation": child_relation})

    present = [n for n in nodes.values() if n["status"] == _STATUS_PRESENT]
    asset_graph = _build_asset_graph(
        project_id=pid,
        root=root,
        storage=storage,
        film_status=film_status,
        film_sha=film_sha,
        film_revision=film_revision,
        doc=doc,
        closure_nodes=nodes,
        closure_edges=edges,
        manifest_records=manifest_records,
        manifest_state=manifest_state,
        catalog_assets=catalog_assets,
        catalog_issue=catalog_issue,
        catalog_status=catalog_status,
        plugin_seed_keys=plugin_seed_keys,
        audio_library=audio_library,
        clip_media_paths_by_asset=clip_media_paths_by_asset,
    )
    local_ref_by_id = {
        record["id"]: record["ref"]
        for record in manifest_records
        if (record.get("bucket") == "local"
            and isinstance(record.get("id"), str) and record.get("id")
            and isinstance(record.get("ref"), str) and record.get("ref"))
    }
    missing_items = [
        node for node in nodes.values() if node["status"] == _STATUS_MISSING]
    asset_missing, asset_unresolved, has_missing_asset_issue = (
        _asset_issue_propagation(
            asset_graph, local_ref_by_id, {node["ref"] for node in missing_items}))
    missing_items = _normalize_missing(list(missing_items) + asset_missing)
    if (has_missing_asset_issue and missing_items
            and not unresolved and not asset_unresolved):
        unresolved.append(_missing_dependency_blocker())
    unresolved.extend(asset_unresolved)
    unresolved = _normalize_unresolved(unresolved)
    return {
        "schema_version": 1,
        "project_id": pid,
        "film": {
            "name": fd.FILM_NAME,
            "status": film_status,
            "sha256": film_sha,
            "revision": film_revision,
        },
        "node_count": len(nodes),
        "edge_count": len(edges),
        "present_count": len(present),
        "total_bytes": sum(int(n["size_bytes"] or 0) for n in present),
        "nodes": [nodes[key] for key in sorted(nodes)],
        "edges": sorted(edges, key=lambda e: (e["from"], e["relation"], e["to"])),
        "missing": missing_items,
        "unresolved": unresolved,
        "issues": asset_graph["issues"],
        "external": sorted(externals, key=lambda n: (n["discovered_from"], n["ref"])),
        "duplicate_content": {
            digest: sorted(refs) for digest, refs in sorted(duplicate_bytes.items()) if len(refs) > 1
        },
        "asset_graph": asset_graph,
    }
