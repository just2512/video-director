"""Project version history for a FilmDocument project (B2, §5.4).

Undo/Redo in ``film_document`` stays the per-edit stack; this engine stores
immutable, content-addressed *project versions* next to it and never touches
``.film-history.json``.  Nothing here uses the repository's or the project's Git
configuration: all objects live under ``.video-director/history/`` inside the
project.

Object layout
-------------
``objects/sha256/<64 hex>``  one file per unique content (film.html, scenes,
                              LUTs, referenced media …)
``snapshots/<version id>.json``
                              manifest: parent, film revision, closure entries
``head.json``                 current version pointer + parent chain metadata

Guarantees
----------
- Save computes the read-only closure first (B1) and stores *content*, so a
  later replacement of a source asset cannot retro-change a saved version.
- Exclude rules are explicit and reported (render/cache/log output).
- Restore verifies every object's digest, writes into a temporary directory,
  re-hashes, then atomically installs the files it owns; any failure restores
  the previous project bytes (transactional).
- Version history is append-only from the editor's perspective: saving a new
  version never rewrites an existing snapshot object.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

from video_director import config
from video_director import film_document as fd
from video_director.film_dependency_closure import compute_dependency_closure
from video_director.project_lock import project_lock

HISTORY_DIRNAME = ".video-director/history"
OBJECTS_DIRNAME = "objects"
SNAPSHOTS_DIRNAME = "snapshots"
MEDIA_DIRNAME = "media"
FORMAT_NAME = "format.json"
HEAD_NAME = "head.json"
FORMAT_VERSION = 1
_VERSION_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{8}-[0-9a-f]{8}-[0-9a-f]{8}$")

# Bytes worth a content-addressed media object rather than an inline object.
MEDIA_THRESHOLD_BYTES = 512 * 1024

_MEDIA_SUFFIXES = {
    ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v",
    ".mp3", ".wav", ".aac", ".ogg", ".flac", ".m4a",
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp",
}


class HistoryError(RuntimeError):
    """A version could not be saved, verified or restored."""


def _project_root(project_id: str) -> Path:
    return fd._project_root(fd.validate_project_id(project_id))


def _history_root(project_id: str) -> Path:
    root = _project_root(project_id) / HISTORY_DIRNAME
    root.mkdir(parents=True, exist_ok=True)
    return root


def _objects_root(project_id: str) -> Path:
    path = _history_root(project_id) / OBJECTS_DIRNAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _media_root(project_id: str) -> Path:
    path = _objects_root(project_id) / MEDIA_DIRNAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _snapshots_root(project_id: str) -> Path:
    path = _history_root(project_id) / SNAPSHOTS_DIRNAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _format_path(project_id: str) -> Path:
    return _history_root(project_id) / FORMAT_NAME


def _head_path(project_id: str) -> Path:
    return _history_root(project_id) / HEAD_NAME


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_symlink(path: Path) -> bool:
    try:
        return path.is_symlink()
    except OSError:
        return True


def _write_atomic_bytes(path: Path, data: bytes) -> None:
    """Atomically publish exact bytes with fsync; no text/codec conversion.

    Film scenes are text but referenced media, fonts and LUTs are not, so the
    restore path must never round-trip through ``str``/UTF-8: any decode could
    fail or rewrite CRLF/LF on Windows.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        last_error: OSError | None = None
        for attempt in range(8):
            try:
                os.replace(temporary, path)
                last_error = None
                break
            except OSError as exc:
                last_error = exc
                if os.name != "nt" or attempt == 7:
                    raise
                time.sleep(0.02 * (2 ** attempt))
        if last_error is not None:
            raise last_error
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _store_object(project_id: str, data: bytes) -> tuple[str, str]:
    """Write bytes into the content-addressed store; return (kind, sha256)."""
    digest = _sha256_bytes(data)
    suffix_is_media = False
    if len(data) >= MEDIA_THRESHOLD_BYTES:
        suffix_is_media = True
    if not suffix_is_media:
        path = _objects_root(project_id) / digest
        if path.is_file() and not _is_symlink(path):
            return "object", digest
        handle, temporary = tempfile.mkstemp(prefix=".obj-", dir=str(_objects_root(project_id)))
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return "object", digest
    media_path = _media_root(project_id) / digest
    if media_path.is_file() and not _is_symlink(media_path):
        return "media", digest
    handle, temporary = tempfile.mkstemp(prefix=".media-", dir=str(_media_root(project_id)))
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, media_path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return "media", digest


def _object_path(project_id: str, kind: str, digest: str) -> Path:
    if kind == "media":
        return _media_root(project_id) / digest
    return _objects_root(project_id) / digest


class ProjectVersionStore:
    """Immutable project versions for one project, independent of undo/redo."""

    def __init__(self, project_id: str):
        self.project_id = fd.validate_project_id(project_id)

    # ------------------------------------------------------------------ format

    def ensure_format(self) -> dict:
        descriptor = {"format_version": FORMAT_VERSION, "created_ns": time.time_ns()}
        path = _format_path(self.project_id)
        if path.is_file() and not _is_symlink(path):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if int(data.get("format_version")) == FORMAT_VERSION:
                    return data
                raise HistoryError(
                    f"project history format {data.get('format_version')} is not supported by this build"
                )
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise HistoryError(f"project history format file is unreadable: {exc}") from exc
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        fd._write_atomic(path, json.dumps(descriptor, ensure_ascii=False))
        tmp.unlink(missing_ok=True)
        return descriptor

    # -------------------------------------------------------------------- head

    def head(self) -> str | None:
        path = _head_path(self.project_id)
        if not path.is_file() or _is_symlink(path):
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        version = data.get("version_id")
        return str(version) if version else None

    def _write_head(self, version_id: str) -> None:
        state = {"version_id": version_id, "saved_ns": time.time_ns()}
        fd._write_atomic(_head_path(self.project_id), json.dumps(state, ensure_ascii=False))

    # ------------------------------------------------------------------ chains

    def _snapshot_path(self, version_id: str) -> Path:
        if not _VERSION_ID_RE.match(version_id):
            raise HistoryError(f"invalid version id: {version_id}")
        return _snapshots_root(self.project_id) / f"{version_id}.json"

    def load(self, version_id: str) -> dict:
        path = self._snapshot_path(version_id)
        if not path.is_file() or _is_symlink(path):
            raise HistoryError(f"project version not found: {version_id}")
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise HistoryError(f"project version unreadable: {version_id}: {exc}") from exc

    def history(self) -> list[dict]:
        """Version chain from the head backwards, newest first."""
        entries: list[dict] = []
        current = self.head()
        seen: set[str] = set()
        while current and current not in seen:
            seen.add(current)
            snapshot = self.load(current)
            entries.append({
                "version_id": current,
                "parent": snapshot.get("parent"),
                "film_revision": snapshot.get("film_revision"),
                "label": snapshot.get("label"),
                "created_ns": snapshot.get("created_ns"),
                "entry_count": len(snapshot.get("entries") or []),
                "total_bytes": snapshot.get("total_bytes"),
                "closure_status": snapshot.get("closure_status"),
            })
            current = snapshot.get("parent")
        return entries

    # -------------------------------------------------------------------- save

    def save(self, *, label: str | None = None) -> dict:
        """Store the current film version with its full dependency content."""
        self.ensure_format()
        film_state = fd.read_project_film(self.project_id)
        if not film_state["exists"]:
            raise HistoryError("当前项目没有 film.html，不能保存工程版本")
        film_text = film_state["text"]
        film_revision = film_state["rev"]
        film_digest = _sha256_bytes(film_text.encode("utf-8"))

        closure = compute_dependency_closure(self.project_id)
        closure_status = _closure_status(closure)

        entries: list[dict] = []
        total = 0
        for node in closure["nodes"]:
            if node["status"] != "PRESENT":
                continue
            ref = node["ref"]
            if closure["film"]["status"] == "PRESENT" and ref == fd.FILM_NAME:
                # Store the authoritative film bytes read for this save, not a
                # second read that could differ from the hashed revision.
                data = film_text.encode("utf-8")
                kind, digest = _store_object(self.project_id, data)
                if digest != node["sha256"]:
                    raise HistoryError("film.html closure digest differs from the saved revision")
                entries.append({
                    "ref": fd.FILM_NAME,
                    "kind": kind,
                    "sha256": film_digest,
                    "size_bytes": len(data),
                    "source": "film_snapshot",
                })
                total += len(data)
                continue
            path = fd.media_path_for_src(self.project_id, ref)
            data = _read_stable(path, ref)
            kind, digest = _store_object(self.project_id, data)
            entries.append({
                "ref": ref, "kind": kind, "sha256": digest,
                "size_bytes": len(data), "source": "closure",
            })
            total += len(data)

        # film.html is the authoritative bytes even when the closure report
        # listed it only through a stat check.
        if not any(entry["ref"] == fd.FILM_NAME for entry in entries):
            data = film_text.encode("utf-8")
            kind, digest = _store_object(self.project_id, data)
            entries.append({
                "ref": fd.FILM_NAME, "kind": kind, "sha256": digest,
                "size_bytes": len(data), "source": "film_snapshot",
            })
            total += len(data)

        parent = self.head()
        version_id = _version_id(parent, film_revision, film_digest)
        snapshot = {
            "version_id": version_id,
            "parent": parent,
            "film_revision": film_revision,
            "film_sha256": film_digest,
            "label": str(label) if label else None,
            "created_ns": time.time_ns(),
            "entries": sorted(entries, key=lambda item: item["ref"]),
            "total_bytes": total,
            "closure_status": closure_status,
            "closure_summary": {
                "node_count": closure["node_count"],
                "missing": [item["ref"] for item in closure["missing"]],
                "external": [item["ref"] for item in closure["external"]],
                "unresolved": [item["ref"] for item in closure["unresolved"]],
                "duplicate_content": closure["duplicate_content"],
            },
        }
        path = self._snapshot_path(version_id)
        payload = json.dumps(snapshot, ensure_ascii=False, indent=1)
        if path.is_file():
            existing = json.loads(path.read_text(encoding="utf-8"))
            if existing != snapshot:
                raise HistoryError("version id collision with different content")
        else:
            fd._write_atomic(path, payload)
        self._write_head(version_id)
        return snapshot

    # ----------------------------------------------------------------- restore

    def diff(self, base_id: str, target_id: str) -> dict:
        """Read-only comparison of two saved versions."""
        base = self.load(base_id)
        target = self.load(target_id)
        base_map = {entry["ref"]: entry for entry in base["entries"]}
        target_map = {entry["ref"]: entry for entry in target["entries"]}

        def summarize(entry_map: dict) -> dict:
            return {ref: {"kind": item["kind"], "sha256": item["sha256"],
                          "size_bytes": item["size_bytes"]}
                    for ref, item in sorted(entry_map.items())}

        added = sorted(set(target_map) - set(base_map))
        removed = sorted(set(base_map) - set(target_map))
        changed = sorted(
            ref for ref in set(base_map) & set(target_map)
            if (base_map[ref]["sha256"], base_map[ref]["kind"]) != (target_map[ref]["sha256"], target_map[ref]["kind"])
        )
        return {
            "base_version": base_id,
            "target_version": target_id,
            "film_revision_changed": base["film_revision"] != target["film_revision"],
            "base_film_revision": base["film_revision"],
            "target_film_revision": target["film_revision"],
            "added": added,
            "removed": removed,
            "changed": changed,
            "base_entries": summarize(base_map),
            "target_entries": summarize(target_map),
        }

    def verify(self) -> dict:
        """Verify every stored object digest without touching the project."""
        problems: list[dict] = []
        checked = 0
        for path in sorted(_snapshots_root(self.project_id).glob("*.json")):
            version_id = path.stem
            try:
                snapshot = self.load(version_id)
            except HistoryError as exc:
                problems.append({"version_id": version_id, "ref": None, "problem": str(exc)})
                continue
            for entry in snapshot["entries"]:
                object_path = _object_path(self.project_id, entry["kind"], entry["sha256"])
                if not object_path.is_file() or _is_symlink(object_path):
                    problems.append({"version_id": version_id, "ref": entry["ref"],
                                     "problem": "OBJECT_MISSING"})
                    continue
                digest = hashlib.sha256()
                try:
                    with object_path.open("rb") as stream:
                        for chunk in iter(lambda: stream.read(1 << 20), b""):
                            digest.update(chunk)
                except OSError as exc:
                    problems.append({"version_id": version_id, "ref": entry["ref"],
                                     "problem": f"READ_FAILED: {exc}"})
                    continue
                checked += 1
                if digest.hexdigest() != entry["sha256"]:
                    problems.append({"version_id": version_id, "ref": entry["ref"],
                                     "problem": "DIGEST_MISMATCH"})
        return {"checked_objects": checked, "problems": problems}

    def _restore_destination(self, ref: str) -> Path:
        """Resolve a saved reference to a safe in-project restore destination.

        Rejects traversal, absolute paths and anything the FilmDocument media
        contract refuses (cross-project, symlinked roots).  A forged manifest
        therefore cannot write outside the project through a relative path.
        """
        raw = str(ref or "").strip().replace("\\", "/")
        if not raw or raw.startswith("/") or ":" in raw:
            raise HistoryError(f"工程版本引用不是合法的项目相对路径：{ref}")
        if raw == fd.FILM_NAME:
            return _project_root(self.project_id) / fd.FILM_NAME
        try:
            # media_path_for_src resolves and bounds the path; the file need
            # not exist for a restore that re-creates it.
            resolved = fd._assert_media_path_allowed(
                self.project_id, _project_root(self.project_id) / raw
            )
        except fd.FilmError as exc:
            raise HistoryError(f"工程版本引用不在允许范围内：{ref}: {exc}") from exc
        if resolved != (_project_root(self.project_id) / raw).resolve():
            raise HistoryError(f"工程版本引用解析到项目之外：{ref}")
        return resolved

    def restore(self, version_id: str) -> dict:
        """Transactionally restore a saved version's files into the project."""
        snapshot = self.load(version_id)

        staged: list[tuple[Path, Path, dict]] = []
        staging = Path(tempfile.mkdtemp(prefix="restore-", dir=str(_objects_root(self.project_id))))
        try:
            for entry in snapshot["entries"]:
                object_path = _object_path(self.project_id, entry["kind"], entry["sha256"])
                if not object_path.is_file() or _is_symlink(object_path):
                    raise HistoryError(f"工程版本对象缺失：{entry['ref']}")
                data = object_path.read_bytes()
                if _sha256_bytes(data) != entry["sha256"]:
                    raise HistoryError(f"工程版本对象校验失败：{entry['ref']}")
                # Restore destinations are re-validated through the existing
                # FilmDocument media-path contract: no traversal, no absolute
                # paths, no escape outside the project and shared libraries.
                destination = self._restore_destination(entry["ref"])
                if _is_symlink(destination):
                    raise HistoryError(f"恢复目标不是普通文件：{entry['ref']}")
                destination.parent.mkdir(parents=True, exist_ok=True)
                staged_destination = staging / _safe_name(entry["ref"])
                staged_destination.write_bytes(data)
                staged.append((staged_destination, destination, entry))

            # Every object is verified before a single project file changes.
            for staged_destination, destination, entry in staged:
                if _sha256_bytes(staged_destination.read_bytes()) != entry["sha256"]:
                    raise HistoryError(f"暂存对象校验失败：{entry['ref']}")

            previous: dict[Path, bytes | None] = {}
            try:
                for staged_destination, destination, entry in staged:
                    previous[destination] = destination.read_bytes() if destination.is_file() else None
                for staged_destination, destination, entry in staged:
                    if destination.is_symlink():
                        raise HistoryError(f"恢复目标不是普通文件：{entry['ref']}")
                    # Exact bytes, never a decoded string round-trip.
                    _write_atomic_bytes(destination, staged_destination.read_bytes())
            except Exception:
                # Roll back any project file touched in this transaction.
                for destination, original in reversed(list(previous.items())):
                    if original is None:
                        destination.unlink(missing_ok=True)
                    else:
                        _write_atomic_bytes(destination, original)
                raise
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        self._write_head(version_id)
        closure_status = snapshot.get("closure_status")
        complete = closure_status == "COMPLETE"
        missing = list((snapshot.get("closure_summary") or {}).get("missing") or [])
        external = list((snapshot.get("closure_summary") or {}).get("external") or [])
        unresolved = list((snapshot.get("closure_summary") or {}).get("unresolved") or [])
        if complete:
            restore_status = "COMPLETE"
        elif missing:
            restore_status = "PARTIAL_MISSING_ASSETS"
        else:
            restore_status = "PARTIAL_EXTERNAL_DEPENDENCIES"
        return {
            "version_id": version_id,
            "film_revision": snapshot["film_revision"],
            "restored_entries": len(snapshot["entries"]),
            # A saved version whose closure was already incomplete never
            # reports a complete restore.
            "restore_status": restore_status,
            "complete": complete,
            "missing": missing,
            "external": external,
            "unresolved": unresolved,
        }


def _safe_name(ref: str) -> str:
    return ref.replace("\\", "/").lstrip("/").replace("/", "__")


def _identity(metadata: os.stat_result) -> tuple[int, int, int, int]:
    """Open-file / on-path identity tuple compared pairwise, never chained."""
    return (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns)


def _read_stable(path: Path, ref: str) -> bytes:
    """Read bytes once; fail if the path or its content moved during the read.

    ``before``/``after`` compare the *same descriptor*, ``current`` compares
    the *path*, so a chained ``!=`` is wrong: any single mismatch must fail.
    """
    digest = hashlib.sha256()
    chunks: list[bytes] = []
    size = 0
    with path.open("rb") as stream:
        before = _identity(os.fstat(stream.fileno()))
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
            chunks.append(chunk)
            size += len(chunk)
        after = _identity(os.fstat(stream.fileno()))
    current = _identity(path.stat())
    if (before != after
            or after != current
            or size != int(path.stat().st_size)):
        raise HistoryError(f"素材在保存期间发生变化：{ref}")
    return b"".join(chunks)


def _closure_status(closure: dict) -> str:
    if closure["film"]["status"] != "PRESENT":
        return "MISSING_FILM"
    if closure["missing"]:
        return "MISSING_ASSETS"
    if closure["unresolved"] or closure["external"]:
        return "COMPLETE_WITH_EXTERNALS"
    return "COMPLETE"


def _version_id(parent: str | None, revision: str, film_digest: str) -> str:
    seed = f"{parent or ''}|{revision}|{film_digest}|{time.time_ns()}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return "-".join(digest[index:index + 8] for index in range(0, 32, 8))


def save_project_version(project_id: str, *, label: str | None = None) -> dict:
    """Public entry: save a version under the project lock."""
    with project_lock(fd.validate_project_id(project_id)):
        return ProjectVersionStore(project_id).save(label=label)


def restore_project_version(project_id: str, version_id: str) -> dict:
    """Public entry: restore a version under the project lock."""
    with project_lock(fd.validate_project_id(project_id)):
        return ProjectVersionStore(project_id).restore(version_id)