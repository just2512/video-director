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
import os
import re
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, unquote, urlsplit

from video_director import film_document as fd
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
    r"""(['"])(\.[^'"\r\n]+)\1""",
    re.I,
)
_JSON_PATH_RE = re.compile(r'"([^"]+)"\s*:\s*"(\.[^"\r\n]+)"')

_STATUS_PRESENT = "PRESENT"
_STATUS_MISSING = "MISSING"
_STATUS_EXCLUDED = "EXCLUDED"
_STATUS_UNRESOLVED = "UNRESOLVED"
_STATUS_UNKNOWN = "UNKNOWN"
_STATUS_EXTERNAL = "EXTERNAL"
_STATUS_INVALID = "INVALID"


def _sha256_stream(path: Path) -> tuple[str, int, bool]:
    """Return (sha256, size, stable) for a regular file.

    ``stable`` is False when the path/descriptor identity or size changed while
    hashing, so callers never present a drifting file as a stable dependency.
    """
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        size = 0
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
        after = os.fstat(stream.fileno())
    current = path.stat()
    stable = (
        (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
        == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
        == (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)
        and size == int(after.st_size)
    )
    return digest.hexdigest(), size, stable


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


def _classify_external(value: str) -> str:
    raw = _html.unescape(str(value or "")).strip()
    if not raw:
        return _STATUS_UNRESOLVED
    if raw.startswith(("data:", "blob:")):
        return _STATUS_EXTERNAL
    if raw.startswith(("//", "#")):
        return _STATUS_UNRESOLVED
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc:
        return _STATUS_EXTERNAL
    return _STATUS_UNRESOLVED


def _discover_html(text: str, page_src: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for match in _ATTR_RE.finditer(text):
        raw = _html.unescape(match.group(3)).strip()
        key = _resolve_local(raw, page_src)
        if key:
            found.append((key, "references"))
            continue
        if not raw or raw.startswith("#"):
            continue
        if _classify_external(raw) == _STATUS_EXTERNAL:
            found.append((raw, "external"))
        else:
            found.append((raw, "unresolved"))
    for match in _STYLE_ATTR_RE.finditer(text):
        found.extend(_discover_css(_html.unescape(match.group(2)), page_src))
    for match in re.finditer(r"<style\b[^>]*>(.*?)</style\s*>", text, re.I | re.S):
        found.extend(_discover_css(match.group(1), page_src))
    return found


def _discover_css(text: str, page_src: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for match in _CSS_URL_RE.finditer(text):
        key = _resolve_local(match.group(2), page_src)
        if key:
            found.append((key, "references"))
    for match in _CSS_IMPORT_RE.finditer(text):
        key = _resolve_local(match.group(3), page_src)
        if key:
            found.append((key, "imports"))
    return found


def _discover_js(text: str, page_src: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for match in _JS_IMPORT_RE.finditer(text):
        key = _resolve_local(match.group(2), page_src)
        if key:
            found.append((key, "imports"))
    return found


def _discover_json(text: str, page_src: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for match in _JSON_PATH_RE.finditer(text):
        key = _resolve_local(match.group(2), page_src)
        if key:
            found.append((key, "references"))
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


def _film_seed_sources(project_id: str, root: Path) -> list[str]:
    """Clip ``src`` references recorded in the film document, when parseable."""
    film_path = root / fd.FILM_NAME
    if not film_path.is_file():
        return []
    try:
        text = film_path.read_text(encoding="utf-8")
        doc = fd.parse_film(text)
    except (OSError, UnicodeError, fd.FilmError, ValueError):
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

    film_path = root / fd.FILM_NAME
    if film_path.is_file() and not film_path.is_symlink():
        film_status = _STATUS_PRESENT
        try:
            digest, _, stable = _sha256_stream(film_path)
            film_sha = digest if stable else None
            if not stable:
                film_status = _STATUS_UNKNOWN
        except OSError:
            film_status = _STATUS_UNKNOWN

    queue: list[tuple[str, str, str | None]] = []
    seeds: list[str] = []
    if film_status == _STATUS_PRESENT:
        seeds.append(fd.FILM_NAME)
    seeds.extend(_film_seed_sources(pid, root))
    if seed_sources:
        seeds.extend(str(item).split("#", 1)[0].strip() for item in seed_sources)
    for item in seeds:
        key = _resolve_local(item, fd.FILM_NAME) if item else None
        if key:
            queue.append((key, "seed", None))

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
            digest, size, stable = _sha256_stream(path)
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
        suffix = path.suffix.lower()
        if suffix in _DISCOVER_SUFFIXES:
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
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
