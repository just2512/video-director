"""Read-only dependency closure and reference graph for a FilmDocument project.

B1 of the capability-enhancement plan (§5.5).  ``SceneResourceSnapshot`` keeps
owning render-time immutable copies of the closure; this module only *reports*
which project-local files a film version depends on, with content identity,
missing-resource diagnostics and explicit external/unresolved classification.

Guarantees:
- No writes: every path is opened read-only; nothing is copied or created.
- The same canonical scene-URL resolver (``film_scene_runtime._asset_url``) is
  reused so closure discovery cannot drift from runtime rewriting.
- Paths are restricted by ``film_document.media_path_for_src`` (project root,
  shared asset library, audio library).  Traversal and cross-project reads are
  rejected as ``UNRESOLVED``.
- A file that changes while being hashed is reported ``UNKNOWN`` instead of a
  fabricated stable digest.
"""
from __future__ import annotations

import hashlib
import html as _html
import json
import os
import re
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from video_director import film_document as fd
from video_director import project_review_state as review_state
from video_director.film_scene_runtime import (
    _ATTR_RE,
    _CSS_IMPORT_RE,
    _CSS_URL_RE,
    _STYLE_ATTR_RE,
    _asset_url,
)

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
# Relative ES-module / dynamic import / import.meta.url forms only.
_JS_IMPORT_RE = re.compile(
    r"""(?:import\s*(?:\(\s*|(?:[\w*\s{},]*?)\bfrom\s*)?|new\s+URL\s*\(\s*)"""
    r"""(['"])([^'"\r\n]+)\1""",
    re.IGNORECASE,
)
_JSON_PATH_RE = re.compile(r'"([^"]+)"\s*:\s*"(\.[^"\r\n]+)"')

_STATUS_PRESENT = "PRESENT"
_STATUS_MISSING = "MISSING"
_STATUS_EXCLUDED = "EXCLUDED"
_STATUS_UNRESOLVED = "UNRESOLVED"
_STATUS_UNKNOWN = "UNKNOWN"
_STATUS_EXTERNAL = "EXTERNAL"
_STATUS_INVALID = "INVALID"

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
) -> tuple[list[str], list[dict[str, str]], list[dict[str, str]], str | None]:
    """Read only the documented ``file`` field from the asset manifest.

    Project-local files become closure refs; absolute paths outside the
    project (for example the shared asset library) are EXTERNAL and are never
    copied into the project CAS.  Traversal or path-swap escapes are
    UNRESOLVED.  The manifest itself is hashed by the caller.
    """
    try:
        entries = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return [], [], [], "MANIFEST_JSON_INVALID"
    if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
        return [], [], [], "MANIFEST_STRUCTURE_INVALID"
    refs: list[str] = []
    externals: list[dict[str, str]] = []
    unresolved: list[dict[str, str]] = []
    for entry in entries:
        value = entry.get("file")
        if not isinstance(value, str) or not value.strip():
            continue
        raw = value.strip()
        candidate = Path(raw)
        if not candidate.is_absolute() and (
                raw.startswith(("//", "data:", "blob:")) or _SCHEME_RE.match(raw)):
            externals.append({"ref": raw, "discovered_from": MANIFEST_REF})
            continue
        if candidate.is_absolute():
            lexical = Path(os.path.abspath(raw))
            if _contained_relative(root, lexical) is None:
                # Absolute path outside this project: an external reference,
                # not bytes this history store may copy or restore.
                externals.append({"ref": raw, "discovered_from": MANIFEST_REF})
                continue
            try:
                resolved = candidate.resolve(strict=False)
            except OSError:
                unresolved.append({
                    "ref": raw, "discovered_from": MANIFEST_REF,
                    "reason": "MANIFEST_PATH_UNRESOLVABLE",
                })
                continue
            key = _contained_relative(root, resolved)
            if not key:
                unresolved.append({
                    "ref": raw, "discovered_from": MANIFEST_REF,
                    "reason": "MANIFEST_PATH_ESCAPES_PROJECT",
                })
                continue
        else:
            normalized = raw.replace("\\", "/")
            lexical = Path(os.path.normpath(str(root / normalized)))
            if _contained_relative(root, lexical) is None:
                unresolved.append({
                    "ref": raw, "discovered_from": MANIFEST_REF,
                    "reason": "MANIFEST_PATH_ESCAPES_PROJECT",
                })
                continue
            try:
                resolved = lexical.resolve(strict=False)
            except OSError:
                unresolved.append({
                    "ref": raw, "discovered_from": MANIFEST_REF,
                    "reason": "MANIFEST_PATH_UNRESOLVABLE",
                })
                continue
            key = _contained_relative(root, resolved)
            if not key:
                unresolved.append({
                    "ref": raw, "discovered_from": MANIFEST_REF,
                    "reason": "MANIFEST_PATH_ESCAPES_PROJECT",
                })
                continue
        if key and key not in refs:
            refs.append(key)
    return refs, externals, unresolved, None


def _snapshot(path: Path) -> dict[str, Any]:
    """Read a file exactly once and hash that same byte stream.

    Returns digest, size and the UTF-8 text of the *same* bytes so a caller can
    never attribute the hash of one content version to references discovered in
    another.  ``stable`` is False when the path/descriptor identity or size
    changed inside the read window, or the trailing stat did not match.
    """
    digest = hashlib.sha256()
    chunks: list[bytes] = []
    size = 0
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
            chunks.append(chunk)
            size += len(chunk)
        after = os.fstat(stream.fileno())
    current = path.stat()
    stable = (
        (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
        == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
        == (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)
        and size == int(after.st_size)
    )
    data = b"".join(chunks)
    del chunks
    return {"sha256": digest.hexdigest(), "size": size, "stable": stable, "data": data}


def _resolve_local(value: str, page_src: str) -> str | None:
    """Resolve a page reference to a normalized project-relative key.

    Reuses the runtime resolver; returns None for external URLs, fragments and
    traversal that the canonical resolver rejects.
    """
    rewritten = _asset_url(str(value or ""), "closure", page_src, "/closure")
    if not rewritten:
        return None
    query = parse_qs(urlsplit(rewritten).query)
    values = query.get("src") or []
    if not values:
        return None
    key = unquote(values[0]).split("#", 1)[0].strip()
    return key or None


def _classify_reference(value: str, page_src: str) -> tuple[str, str] | None:
    """Classify one reference into exactly one bucket.

    Returns ``None`` for a *non-resource* reference (fragment-only such as
    ``#section`` or ``url(#gradient)``, and an empty value): these are neither
    external dependencies nor unresolvable ones, so they must not create a
    dependency node nor pollute the diagnostics.

    Otherwise returns ``(relation, target)`` where relation is ``references``,
    ``imports``, ``external`` or ``unresolved``.  A reference is never
    discarded: external URLs are kept in EXTERNAL, everything that cannot be
    resolved to a project-local file is kept in UNRESOLVED, and only resolvable
    local references become closure nodes.
    """
    raw = _html.unescape(str(value or "")).strip()
    if not raw or raw.startswith("#"):
        return None
    key = _resolve_local(raw, page_src)
    if key:
        return "references", key
    if raw.startswith(("//", "data:", "blob:")) or _SCHEME_RE.match(raw):
        return "external", raw
    return "unresolved", raw


def _as_node(reference: tuple[str, str]) -> tuple[str, str]:
    """Normalize ``(relation, target)`` into the report's ``(target, relation)``."""
    relation, target = reference
    return (target, relation)


def _discover_html(text: str, page_src: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for match in _ATTR_RE.finditer(text):
        reference = _classify_reference(match.group(3), page_src)
        if reference:
            found.append(_as_node(reference))
    for match in _STYLE_ATTR_RE.finditer(text):
        found.extend(_discover_css(_html.unescape(match.group(2)), page_src))
    for match in re.finditer(r"<style\b[^>]*>(.*?)</style\s*>", text, re.IGNORECASE | re.DOTALL):
        found.extend(_discover_css(match.group(1), page_src))
    return found


def _discover_css(text: str, page_src: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for match in _CSS_URL_RE.finditer(text):
        reference = _classify_reference(match.group(2), page_src)
        if reference:
            found.append(_as_node(reference))
    for match in _CSS_IMPORT_RE.finditer(text):
        reference = _classify_reference(match.group(3), page_src)
        if reference:
            found.append((reference[1], "imports" if reference[0] == "references" else reference[0]))
    return found


def _discover_js(text: str, page_src: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for match in _JS_IMPORT_RE.finditer(text):
        reference = _classify_reference(match.group(2), page_src)
        if reference:
            found.append((reference[1], "imports" if reference[0] == "references" else reference[0]))
    return found


def _discover_json(text: str, page_src: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for match in _JSON_PATH_RE.finditer(text):
        reference = _classify_reference(match.group(2), page_src)
        if reference:
            found.append(_as_node(reference))
    return found


def _discover(ref: str, suffix: str, text: str) -> list[tuple[str, str]]:
    if suffix in {".html", ".htm"}:
        return _discover_html(text, ref)
    if suffix == ".css":
        return _discover_css(text, ref)
    if suffix in {".js", ".mjs"}:
        return _discover_js(text, ref)
    if suffix == ".json":
        return _discover_json(text, ref)
    return []


def _is_protected(key: str) -> bool:
    normalized = key.replace("\\", "/").lstrip("/")
    return any(normalized.startswith(prefix) for prefix in _PROTECTED_PREFIXES)


def _is_rebuildable(key: str) -> bool:
    normalized = key.replace("\\", "/").lstrip("/")
    return any(normalized.startswith(prefix) for prefix in _REBUILDABLE_PREFIXES)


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
    try:
        doc = fd.parse_film(film_text)
    except (fd.FilmError, ValueError):
        return []
    seeds: list[str] = []
    for track in doc.get("tracks", []) or []:
        for clip in track.get("clips", []) or []:
            src = str((clip.get("attrs") or {}).get("src") or "").split("#", 1)[0].strip()
            if src and src not in seeds:
                seeds.append(src)
    return seeds


def compute_dependency_closure(
    project_id: str,
    *,
    seed_sources: Iterable[str] | None = None,
    max_nodes: int = 5000,
) -> dict[str, Any]:
    """Compute the read-only local dependency closure of one project film.

    ``seed_sources`` may add explicit project-relative references (e.g. plugin
    persistent resources) on top of ``film.html`` and its parsed clip sources.
    Returns a report; never writes to the project.
    """
    pid = fd.validate_project_id(project_id)
    root = fd._project_root(pid)  # project-scoped, traversal-checked root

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

    queue: list[tuple[str, str, str | None]] = []
    seeds: list[str] = []
    if film_status == _STATUS_PRESENT:
        seeds.append(fd.FILM_NAME)
    # Clip seeds come from the exact film snapshot that produced the hash.
    seeds.extend(_film_seed_sources(pid, root, film_text))
    if seed_sources:
        seeds.extend(str(item).split("#", 1)[0].strip() for item in seed_sources)
    for item in seeds:
        key = _resolve_local(item, fd.FILM_NAME) if item else None
        if key:
            queue.append((key, "seed", None))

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

    review_exists, _review_screenshots, review_error = (
        review_state.review_state_dependencies(pid)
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
                size = fd.media_path_for_src(pid, key).stat().st_size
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
        try:
            path = fd.media_path_for_src(pid, key)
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
        except OSError as exc:
            nodes[key] = {
                "ref": key,
                "kind": "unreadable",
                "status": _STATUS_UNKNOWN,
                "size_bytes": None,
                "sha256": None,
                "reason": f"READ_FAILED: {exc}",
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
            manifest_refs, manifest_externals, manifest_unresolved, manifest_error = (
                _manifest_declared_references(root, snapshot["data"])
            )
            if manifest_error:
                nodes[key]["status"] = _STATUS_INVALID
                nodes[key]["reason"] = manifest_error
                continue
            externals.extend(manifest_externals)
            unresolved.extend(manifest_unresolved)
            for child in manifest_refs:
                if child == key:
                    continue
                if child not in nodes:
                    queue.append((child, "manifest", key))
                else:
                    edges.append({"from": key, "to": child, "relation": "manifest"})
            continue
        if key == REVIEW_STATE_REF:
            if not stable:
                continue
            _exists, screenshots, review_parse_error = (
                review_state.review_state_dependencies(pid)
            )
            if review_parse_error:
                nodes[key]["status"] = _STATUS_INVALID
                nodes[key]["reason"] = review_parse_error
                continue
            for child in screenshots:
                if child not in nodes:
                    queue.append((child, "review", key))
                else:
                    edges.append({"from": key, "to": child, "relation": "review"})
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
            for child, child_relation in _discover(key, suffix, text):
                if child_relation == "external":
                    externals.append({"ref": child, "discovered_from": key})
                    continue
                if child_relation == "unresolved":
                    unresolved.append({
                        "ref": child,
                        "discovered_from": key,
                        "reason": "UNRESOLVABLE_REFERENCE",
                    })
                    continue
                if child not in nodes:
                    queue.append((child, child_relation, key))
                else:
                    edges.append({"from": key, "to": child, "relation": child_relation})

    present = [n for n in nodes.values() if n["status"] == _STATUS_PRESENT]
    return {
        "schema_version": 1,
        "project_id": pid,
        "film": {"name": fd.FILM_NAME, "status": film_status, "sha256": film_sha},
        "node_count": len(nodes),
        "edge_count": len(edges),
        "present_count": len(present),
        "total_bytes": sum(int(n["size_bytes"] or 0) for n in present),
        "nodes": [nodes[key] for key in sorted(nodes)],
        "edges": sorted(edges, key=lambda e: (e["from"], e["relation"], e["to"])),
        "missing": sorted(
            [n for n in nodes.values() if n["status"] == _STATUS_MISSING],
            key=lambda n: n["ref"],
        ),
        "unresolved": sorted(unresolved, key=lambda n: n["ref"]),
        "external": sorted(externals, key=lambda n: (n["discovered_from"], n["ref"])),
        "duplicate_content": {
            digest: sorted(refs) for digest, refs in sorted(duplicate_bytes.items()) if len(refs) > 1
        },
    }
