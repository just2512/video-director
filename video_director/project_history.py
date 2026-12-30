"""Project version history for a FilmDocument project (B2, §5.4).

Undo/Redo in ``film_document`` stays the per-edit stack; this engine stores
immutable project *versions* next to it and never touches
``.film-history.json``.

Storage layout (all inside the project root)
--------------------------------------------
``.video-director/history/format.json``     store format + migration state
``.video-director/history/git/``            private Git database: version DAG
``.video-director/history/media/<sha256>``  content-addressed media objects
``.video-director/history/transactions/``   crash-safe restore journal
``history/objects/<sha256>``                small file objects (scenes, LUTs…)

A version is a Git commit whose tree maps every closure reference to a media
object id; large media never enters Git as deltas, only as CAS pointers.  The
private database is unrelated to any personal ``.git``: every invocation passes
an explicit ``--git-dir``/``--work-tree`` and isolated environment.

Guarantees
----------
- Save computes the read-only closure (B1) and stores *content*, so replacing
  a source asset later cannot retro-change a saved version.
- Version history is a real DAG: restoring an old version and saving again
  keeps the newer commits reachable through their refs.
- Restore is crash-safe: the intent is journaled (per-file before/after SHA and
  backup objects) before any byte changes, and an interrupted restore is
  completed or rolled back on the next start.
- Restore destinations are re-validated through the FilmDocument media contract.
- ``head`` corruption is fatal instead of silently looking like empty history.
- Objects reused from a previous save are re-hashed before reuse.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import time
from pathlib import Path

from video_director import config
from video_director import film_document as fd
from video_director.project_lock import project_lock

HISTORY_DIRNAME = ".video-director/history"
OBJECTS_DIRNAME = "objects"
MEDIA_DIRNAME = "media"
GIT_DIRNAME = "git"
TRANSACTIONS_DIRNAME = "transactions"
FORMAT_NAME = "format.json"
REF_PREFIX = "refs/heads"
HEAD_REF = "refs/heads/main"
VERSION_REF_PREFIX = "refs/heads/version"
FORMAT_VERSION = 2
MEDIA_THRESHOLD_BYTES = 512 * 1024
_VERSION_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{8}-[0-9a-f]{8}-[0-9a-f]{8}$")

_STATUS_PRESENT = "PRESENT"
_STATUS_MISSING = "MISSING"
_STATUS_UNKNOWN = "UNKNOWN"
_STATUS_INVALID = "INVALID"


_REPARSE_POINT_ATTRIBUTE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class HistoryError(RuntimeError):
    """A version could not be saved, verified or restored."""


def _raw_storage_root(*, create: bool) -> Path:
    """Return the configured storage root path without resolving links.

    Legacy zero-arg test doubles accept no ``create`` keyword; the path they
    return is still inspected and validated by :func:`_project_root`, so the
    fallback never bypasses the storage-root safety guard.
    """
    try:
        return config.composer_storage_root(create=create)
    except TypeError:
        root = config.composer_storage_root()
        if create:
            root.mkdir(parents=True, exist_ok=True)
        return root


def _project_root(project_id: str, *, create: bool = True) -> Path:
    """Return this project's directory without ever following a linked root.

    The raw storage root itself is inspected with ``lstat`` *before* any
    ``resolve()`` or creation, so a symlink, Windows reparse point/junction or
    non-directory storage root fails closed instead of redirecting every
    History read, write, restore and journal operation outside.

    ``create=False`` is threaded to :func:`config.composer_storage_root` so a
    read-only caller never creates the storage root (it still proves the
    project directory exists and is a real directory).

    ``fd._project_root`` resolves the project directory before returning it, so
    a junction/symlink planted at ``<storage>/p1`` would silently retarget every
    History read, write, restore and journal operation at a sibling project.
    History therefore derives the *lexical* expected directory from the storage
    root and the validated id, inspects it with ``lstat`` first (rejecting a
    link, Windows reparse point, non-directory or unreadable/missing entry) and
    only then confirms that resolving it lands on that same directory.  Global
    FilmDocument path semantics are intentionally left unchanged.

    TOCTOU (not closed): ``lstat`` then ``resolve`` then later path-based use;
    a same-user swap between the check and any operation is not blocked.
    """
    pid = fd.validate_project_id(project_id)
    try:
        raw_storage = _raw_storage_root(create=False)
    except OSError as exc:
        raise HistoryError(
            f"cannot resolve project storage root: {exc}") from exc
    try:
        storage_metadata = raw_storage.lstat()
    except FileNotFoundError:
        if not create:
            raise HistoryError("project storage root is missing") from None
        try:
            raw_storage = _raw_storage_root(create=True)
        except OSError as exc:
            raise HistoryError(
                f"cannot create project storage root: {exc}") from exc
        try:
            storage_metadata = raw_storage.lstat()
        except OSError as exc:
            raise HistoryError(
                f"project storage root is missing or unreadable: {exc}") from exc
    except OSError as exc:
        raise HistoryError(
            f"project storage root is unreadable: {exc}") from exc
    try:
        linked_storage = _is_linked_entry(storage_metadata) or bool(
            getattr(raw_storage, "is_junction", lambda: False)())
    except OSError as exc:
        raise HistoryError(
            f"project storage root is unreadable: {exc}") from exc
    if linked_storage or not stat.S_ISDIR(storage_metadata.st_mode):
        raise HistoryError(
            "项目存储根目录是符号链接、重解析点、联接或不是目录，已拒绝使用")
    try:
        storage = raw_storage.resolve()
    except OSError as exc:
        raise HistoryError(
            f"cannot resolve project storage root: {exc}") from exc
    expected = storage / pid
    try:
        metadata = expected.lstat()
    except OSError as exc:
        raise HistoryError(
            f"project root is missing or unreadable: {pid}: {exc}") from exc
    if _is_linked_entry(metadata) or not stat.S_ISDIR(metadata.st_mode):
        raise HistoryError(
            f"项目目录是符号链接、重解析点或不是目录：{pid}")
    try:
        resolved = expected.resolve()
    except OSError as exc:
        raise HistoryError(f"project root is unreadable: {pid}: {exc}") from exc
    if resolved != expected:
        raise HistoryError(
            f"项目目录解析后不是自身（可能指向其他项目）：{pid}")
    return expected


def _is_linked_entry(metadata: os.stat_result) -> bool:
    """True for a symlink or a Windows reparse point (junction)."""
    if stat.S_ISLNK(metadata.st_mode):
        return True
    return bool(int(getattr(metadata, "st_file_attributes", 0) or 0)
                & _REPARSE_POINT_ATTRIBUTE)


def _read_regular_text(path: Path, *, missing_ok: bool = False,
                       errors: str = "strict") -> str | None:
    """Read a metadata file without ever following a link or reparse point.

    ``lstat`` is inspected first, so a file symlink/reparse point or a
    non-regular entry fails closed instead of resolving to an outside file.
    Returns ``None`` when the file is absent and ``missing_ok`` is true;
    otherwise raises :class:`HistoryError` on absence, a link, a non-regular
    entry, or an OS/decoding failure so the caller aborts the whole operation.
    """
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        if missing_ok:
            return None
        raise HistoryError(f"metadata file missing: {path.name}") from None
    except OSError as exc:
        raise HistoryError(
            f"metadata file unreadable: {path.name}: {exc}") from exc
    if _is_linked_entry(metadata) or not stat.S_ISREG(metadata.st_mode):
        raise HistoryError(
            f"metadata file is a link or not a regular file: {path.name}")
    try:
        return path.read_text(encoding="utf-8", errors=errors)
    except (OSError, UnicodeError) as exc:
        raise HistoryError(
            f"metadata file unreadable: {path.name}: {exc}") from exc


def _safe_directory(project_id: str, *parts: str, create: bool) -> Path | None:
    """Resolve a directory below the project root, validating every component.

    The walk starts at the already-validated project root and inspects each
    requested component with ``lstat`` *before* entering it, so a symlink,
    Windows junction/reparse point or non-directory anywhere on the path fails
    closed instead of redirecting history metadata, CAS objects, journals,
    backups or reads outside the project.

    A missing component is created one level at a time (never ``parents=True``)
    when ``create`` is true, then re-inspected immediately.  With
    ``create=False`` a missing component returns ``None`` and nothing is made.

    TOCTOU (not closed): this is a check-then-use guard.  The returned path is
    lexical, and every later ``mkdir``/``mkstemp``/``os.replace``/read/git
    operation reopens it by path.  A same-user process that renames a validated
    component and substitutes a junction in that window can still redirect the
    single operation.  Pre-planted links fail closed; handle-relative
    (``O_NOFOLLOW``/dir_fd) traversal is not implemented.
    """
    current = _project_root(project_id, create=create)
    for part in parts:
        if part in ("", ".", "..") or "/" in part or "\\" in part or ":" in part:
            raise HistoryError(f"unsafe history directory component: {part!r}")
        current = current / part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            if not create:
                return None
            try:
                current.mkdir()
            except FileExistsError:
                pass
            except OSError as exc:
                raise HistoryError(
                    f"cannot create history directory: {current}: {exc}") from exc
            try:
                metadata = current.lstat()
            except OSError as exc:
                raise HistoryError(
                    f"cannot validate history directory: {current}: {exc}") from exc
        except OSError as exc:
            raise HistoryError(
                f"cannot validate history directory: {current}: {exc}") from exc
        if _is_linked_entry(metadata):
            raise HistoryError(
                f"history directory is a symlink or reparse point: {current}")
        if not stat.S_ISDIR(metadata.st_mode):
            raise HistoryError(f"history path is not a directory: {current}")
    return current


_HISTORY_PARTS = tuple(HISTORY_DIRNAME.split("/"))


def _required(directory: Path | None) -> Path:
    if directory is None:
        raise HistoryError("history directory is missing")
    return directory


def _history_root(project_id: str) -> Path:
    return _required(_safe_directory(project_id, *_HISTORY_PARTS, create=True))


def _git_dir(project_id: str) -> Path:
    return _required(_safe_directory(
        project_id, *_HISTORY_PARTS, GIT_DIRNAME, create=True))


def _media_root(project_id: str) -> Path:
    return _required(_safe_directory(
        project_id, *_HISTORY_PARTS, OBJECTS_DIRNAME, MEDIA_DIRNAME, create=True))


def _objects_root(project_id: str) -> Path:
    return _required(_safe_directory(
        project_id, *_HISTORY_PARTS, OBJECTS_DIRNAME, create=True))


def _format_path(project_id: str) -> Path:
    return _history_root(project_id) / FORMAT_NAME


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_cas_object(path: Path, expected_sha: str,
                     expected_size: int | None = None) -> bytes:
    """Read one content-addressed object, failing closed on a linked leaf.

    A pre-planted file symlink/reparse point at the CAS object leaf is refused
    by ``lstat`` before a single byte is read, so it can never redirect the
    read to an outside file — even when that file happens to hold matching
    bytes.  The SHA-256 is always verified; the recorded length is verified too
    when the caller's manifest provides it (the restore journal does not record
    a length, so that path verifies the digest only).

    TOCTOU (not closed): ``lstat`` then ``read_bytes`` by path.  A same-user
    process can swap the leaf between the two; handle-relative
    (``O_NOFOLLOW``/dir_fd) reads are not implemented.
    """
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise HistoryError(
            f"CAS object missing or unreadable: {path.name}: {exc}") from exc
    if _is_linked_entry(metadata) or not stat.S_ISREG(metadata.st_mode):
        raise HistoryError(
            f"CAS object is a link or not a regular file: {path.name}")
    if expected_size is not None and metadata.st_size != expected_size:
        raise HistoryError(f"CAS object size mismatch: {path.name}")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise HistoryError(
            f"CAS object unreadable: {path.name}: {exc}") from exc
    if expected_size is not None and len(data) != expected_size:
        raise HistoryError(f"CAS object size mismatch: {path.name}")
    if _sha256_bytes(data) != expected_sha:
        raise HistoryError(
            f"content-addressed object corrupted: {path.name}")
    return data


def _is_symlink(path: Path) -> bool:
    try:
        return path.is_symlink()
    except OSError:
        return True


def _write_atomic_bytes(path: Path, data: bytes) -> None:
    """Atomically publish exact bytes with fsync; no text/codec conversion.

    History metadata callers must pass a parent directory that
    :func:`_safe_directory` already validated; the ``mkdir`` below exists for
    non-history destinations (project media files) whose parents may be absent.
    It is still check-then-use: a parent swapped to a junction after validation
    is followed by this mkdir/replace.  ``history_git_store.init_repository``
    now refuses a missing/linked ``git`` directory instead of creating it, but
    the same race remains for a swap after that check.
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


def _store_object(project_id: str, data: bytes, *, verify_existing: bool = True) -> tuple[str, str]:
    """Write/verify bytes in the CAS; return (kind, sha256).

    A pre-existing object is re-hashed before it is trusted, so a corrupted
    entry can never silently satisfy a new save.
    """
    digest = _sha256_bytes(data)
    use_media = len(data) >= MEDIA_THRESHOLD_BYTES
    root = _media_root(project_id) if use_media else _objects_root(project_id)
    path = root / digest
    prefix = ".media-" if use_media else ".obj-"
    if path.is_file() and not _is_symlink(path):
        if verify_existing:
            _read_cas_object(path, digest)
        return ("media" if use_media else "object"), digest
    handle, temporary = tempfile.mkstemp(prefix=prefix, dir=str(root))
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return ("media" if use_media else "object"), digest


def _object_path(project_id: str, kind: str, digest: str) -> Path:
    # ``digest`` becomes a file name.  A forged manifest/journal entry must not
    # smuggle a path or alias in here, so only a content-address digest is
    # accepted; every CAS read funnels through this choke point.
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise HistoryError("invalid CAS digest for project history")
    if kind == "media":
        return _media_root(project_id) / digest
    return _objects_root(project_id) / digest


# A version's Git tree never contains media bytes: every closure reference maps
# to a small, deterministic pointer blob that names the content-addressed object
# holding the bytes.  The pointer is content-addressed itself, so identical
# content always produces an identical blob id and a re-save is idempotent.
POINTER_FORMAT = "cas-pointer-v1"


def _pointer_bytes(kind: str, digest: str, size_bytes: int) -> bytes:
    """Serialize one CAS pointer deterministically (no whitespace, sorted keys)."""
    if kind not in ("object", "media"):
        raise HistoryError(f"未知的工程版本对象类型：{kind}")
    if not re.fullmatch(r"[0-9a-f]{64}", str(digest or "")):
        raise HistoryError("CAS 指针的对象摘要不合法")
    payload = {
        "format": POINTER_FORMAT,
        "kind": kind,
        "sha256": str(digest),
        "size_bytes": int(size_bytes),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _parse_pointer(data: bytes) -> dict:
    """Parse a CAS pointer written by :func:`_pointer_bytes`; fail closed."""
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise HistoryError(f"工程版本 Git 对象不是合法的 CAS 指针：{exc}") from exc
    if not isinstance(payload, dict) or payload.get("format") != POINTER_FORMAT:
        raise HistoryError("工程版本 Git 对象不是 CAS 指针")
    kind = payload.get("kind")
    digest = payload.get("sha256")
    size = payload.get("size_bytes")
    if kind not in ("object", "media"):
        raise HistoryError("CAS 指针的对象类型不合法")
    if not re.fullmatch(r"[0-9a-f]{64}", str(digest or "")):
        raise HistoryError("CAS 指针的对象摘要不合法")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise HistoryError("CAS 指针的大小不合法")
    return {"kind": kind, "sha256": digest, "size_bytes": size}


def _identity(metadata: os.stat_result) -> tuple[int, int, int, int]:
    return (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns)


def _read_stable(path: Path, ref: str) -> bytes:
    """Read bytes once; fail if the path or its content moved during the read."""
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
    if before != after or after != current or size != int(path.stat().st_size):
        raise HistoryError(f"素材在保存期间发生变化：{ref}")
    return b"".join(chunks)


def _closure_status(closure: dict) -> str:
    """Summarize the closure without ever promoting a degraded node to COMPLETE.

    MISSING, UNKNOWN and INVALID nodes are not verified local content.  They
    keep their own non-complete status so a restore can distinguish an absent
    asset from an unreadable/untrusted one and from an external reference.
    """
    if closure["film"]["status"] != _STATUS_PRESENT:
        return "MISSING_FILM"
    statuses = {str(node.get("status")) for node in closure.get("nodes") or []}
    if closure["missing"] or _STATUS_MISSING in statuses:
        return "MISSING_ASSETS"
    if _STATUS_INVALID in statuses:
        return "INVALID_ASSETS"
    if _STATUS_UNKNOWN in statuses:
        return "UNKNOWN_ASSETS"
    if closure["unresolved"]:
        return "UNRESOLVED_ASSETS"
    if closure["external"]:
        return "COMPLETE_WITH_EXTERNALS"
    return "COMPLETE"


def _safe_name(ref: str) -> str:
    return ref.replace("\\", "/").lstrip("/").replace("/", "__")

def _store(project_id: str):
    # Imported here, not at module scope: project_version_store imports this
    # module's helpers, so a top-level import would make the two modules
    # unimportable in either order.
    from video_director.project_version_store import ProjectVersionStore

    return ProjectVersionStore(project_id)


def __getattr__(name: str):
    """Lazily re-export the store class without a circular top-level import."""
    if name == "ProjectVersionStore":
        from video_director.project_version_store import ProjectVersionStore

        return ProjectVersionStore
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def save_project_version(project_id: str, *, label: str | None = None) -> dict:
    """Public entry: save under catalog -> project lock order."""
    pid = fd.validate_project_id(project_id)
    from video_director.asset_catalog import _catalog_lock
    with _catalog_lock(), project_lock(pid):
        return _store(pid).save(label=label, _catalog_lock_held=True)


def restore_project_version(project_id: str, version_id: str) -> dict:
    """Public entry: restore under catalog -> project lock order."""
    pid = fd.validate_project_id(project_id)
    from video_director.asset_catalog import _catalog_lock
    with _catalog_lock(), project_lock(pid):
        store = _store(pid)
        store.recover_interrupted()
        return store.restore(version_id, _catalog_lock_held=True)


def project_versions(project_id: str) -> list[dict]:
    """Public entry: list the version DAG."""
    return _store(project_id).versions()


def recover_interrupted_restore(project_id: str) -> dict:
    """Public entry: resume/roll back an interrupted restore transaction."""
    pid = fd.validate_project_id(project_id)
    from video_director.asset_catalog import _catalog_lock
    with _catalog_lock(), project_lock(pid):
        return _store(pid).recover_interrupted()
