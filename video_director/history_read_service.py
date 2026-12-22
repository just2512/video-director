"""Strictly read-only Project History access for Screening Revision A/B.

This module answers "what versions exist", "what does one version record" and
"give me the exact saved bytes of one reference" without ever mutating the
project.  It is deliberately separate from the save/restore engine:

* an uninitialized project returns ``UNINITIALIZED`` and nothing is created --
  no ``.video-director``, no ``history``, no Git database, no format migration;
* an initialized project is only *read*: existing directories, existing Git
  objects and existing manifests.  No mkdir, no ``git init``, no ref/index/
  config write, no lock file, no journal, no restore;
* a version must be pinned under ``refs/heads/version/<version_id>`` and its
  manifest is cross-checked against the commit tree before it is returned;
* a file is served from the content-addressed store recorded by that version's
  manifest, never from the live working tree, and only after a link/reparse,
  size and SHA-256 check.

There is no HTTP route, no Studio UI, no second timeline and no renderer here.

Read-only Git commands
----------------------
``list_refs`` (``for-each-ref``), ``read_ref`` (``rev-parse --verify``),
``log --no-walk``, ``commit_parents`` (``rev-list``), ``list_tree_files``
(``ls-tree``) and ``read_blob`` (``cat-file``) are pure readers: they never
write refs, the index, config or the object database, so they never take the
optional index lock that ``GIT_OPTIONAL_LOCKS`` guards.  The private database
is additionally configured with ``core.logAllRefUpdates=false`` and
``gc.auto=0``.  If ``history_git_store._git_env`` ever gains a read-only env
hook, the service should pass ``GIT_OPTIONAL_LOCKS=0`` there; that file is
owned by another task, so this module documents the invariant instead of
mutating ``os.environ`` process-wide.
"""
from __future__ import annotations

import hashlib
import json
import re
import stat
from pathlib import Path

from video_director import config
from video_director import film_document as fd
from video_director import history_git_store as git_store
from video_director import history_manifest as manifest_codec
from video_director import history_transaction as journal
from video_director.project_history import (
    FORMAT_NAME,
    FORMAT_VERSION,
    GIT_DIRNAME,
    HEAD_REF,
    HISTORY_DIRNAME,
    MEDIA_DIRNAME,
    OBJECTS_DIRNAME,
    VERSION_REF_PREFIX,
    HistoryError,
    _is_linked_entry,
    _project_root,
    _read_regular_text,
    _safe_directory,
    _sha256_bytes,
)
from video_director.project_version_store import ProjectVersionStore

_HISTORY_PARTS = tuple(HISTORY_DIRNAME.split("/"))
_COMMIT_ID = re.compile(r"[0-9a-f]{40}")
_READ_FAILURES = (HistoryError, git_store.GitStoreError, fd.FilmError)


HISTORY_READ_INVALID = "HISTORY_READ_INVALID"
HISTORY_READ_UNAVAILABLE = "HISTORY_READ_UNAVAILABLE"


class HistoryReadError(HistoryError):
    """A read-only history query could not be answered safely.

    ``code`` is a stable machine-readable classification for callers:
    ``HISTORY_READ_INVALID`` for a malformed/unsafe store or request,
    ``HISTORY_READ_UNAVAILABLE`` for a store that is absent or unreadable.
    """

    code = HISTORY_READ_INVALID

    def __init__(self, message: str = "", *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


def _redact_paths(text: str, project_id: str) -> str:
    """Remove absolute storage/project paths from a diagnostic message.

    Read errors are rebuilt at this module's boundary.  The only persistent
    references callers may see are project-relative refs and bare file names;
    the absolute location stays in the exception cause for local diagnosis.
    Windows ``OSError`` text repr-escapes backslashes, so each path is replaced
    in raw, escaped and forward-slash forms.
    """
    try:
        storage = config.composer_storage_root(create=False).resolve()
    except OSError:
        storage = None
    if storage is not None:
        for absolute, placeholder in (
                (storage / project_id, "<project>"),
                (storage, "<storage>")):
            raw = str(absolute)
            variants = {
                raw,
                raw.replace("\\", "\\\\"),
                raw.replace("\\", "/"),
                raw.replace("\\\\", "/"),
            }
            for variant in sorted(variants, key=len, reverse=True):
                if variant:
                    text = text.replace(variant, placeholder)
    # Defense in depth: no drive-letter path may survive any other source.
    return re.sub(r"[A-Za-z]:[\\/]+[^\s'\"]*", "<path>", text)


def _read_error(project_id: str, exc: BaseException) -> HistoryReadError:
    """Rebuild a read failure from path-free text, preserving its code."""
    message = _redact_paths(str(exc), project_id) or "history read failed"
    code = getattr(exc, "code", None) or HISTORY_READ_INVALID
    return HistoryReadError(message, code=code)


# --------------------------------------------------------------- initialization


def _safe_dir(project_id: str, *parts: str) -> Path | None:
    """Existing directory below the project root; None when absent.

    ``create=False`` is what makes this read-only: a missing component returns
    None instead of creating it, and a link/reparse point on the way fails
    closed.
    """
    try:
        return _safe_directory(project_id, *parts, create=False)
    except HistoryError as exc:
        raise HistoryReadError(str(exc)) from exc


def _initialized_git_dir(project_id: str) -> Path:
    """The private Git directory of an existing History store.

    ``UNINITIALIZED`` is reserved for a project whose History *root* does not
    exist at all.  Once ``.video-director/history`` exists, a missing or
    unreadable ``git/HEAD`` is a partial/corrupt store: it must fail closed,
    not masquerade as "no history yet".
    """
    git_dir = _safe_dir(project_id, *_HISTORY_PARTS, GIT_DIRNAME)
    if git_dir is None:
        raise HistoryReadError(
            "history store exists but its Git database is missing (partial history)",
            code=HISTORY_READ_UNAVAILABLE)
    try:
        metadata = (git_dir / "HEAD").lstat()
    except FileNotFoundError:
        raise HistoryReadError(
            "history Git database has no HEAD (partial history)",
            code=HISTORY_READ_UNAVAILABLE) from None
    except OSError as exc:
        raise HistoryReadError(
            f"history git database is unreadable: {exc}",
            code=HISTORY_READ_UNAVAILABLE) from exc
    if _is_linked_entry(metadata) or not stat.S_ISREG(metadata.st_mode):
        raise HistoryReadError("history git HEAD is a link or not a regular file")
    return git_dir


def _require_initialized(project_id: str) -> tuple[Path, Path]:
    if _safe_dir(project_id, *_HISTORY_PARTS) is None:
        raise HistoryReadError(
            "history is not initialized", code=HISTORY_READ_UNAVAILABLE)
    return (_initialized_git_dir(project_id),
            _project_root(project_id, create=False))


def _validate_format(project_id: str) -> None:
    """Read and validate the store format without migrating it."""
    root = _safe_dir(project_id, *_HISTORY_PARTS)
    if root is None:
        raise HistoryReadError(
            "history is not initialized", code=HISTORY_READ_UNAVAILABLE)
    try:
        raw = _read_regular_text(root / FORMAT_NAME, missing_ok=True)
    except HistoryError as exc:
        raise HistoryReadError(str(exc)) from exc
    if raw is None:
        raise HistoryReadError(
            "history format file is missing", code=HISTORY_READ_UNAVAILABLE)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HistoryReadError(f"history format file corrupt: {exc}") from exc
    if not isinstance(data, dict) or data.get("format_version") != FORMAT_VERSION:
        raise HistoryReadError(
            f"history format is not the current v{FORMAT_VERSION} layout")


# ---------------------------------------------------------------------- refs


def _read_head(git_dir: Path, work_tree: Path) -> str | None:
    """Read ``refs/heads/main`` without creating anything.

    Mirrors ``manifest_codec.read_head_ref`` but takes the already-validated
    Git directory, so no create-capable helper runs on the read path.  A loose
    ref is preferred; ``packed-refs`` is honoured because ``git update-ref``
    may pack it.  A present but unresolvable ref is corruption, not "no
    history".
    """
    loose = git_dir.joinpath(*HEAD_REF.split("/"))
    try:
        raw = _read_regular_text(loose, missing_ok=True)
    except HistoryError as exc:
        raise HistoryReadError(str(exc)) from exc
    present = raw is not None
    if not present:
        try:
            packed = _read_regular_text(
                git_dir / "packed-refs", missing_ok=True, errors="replace")
        except HistoryError as exc:
            raise HistoryReadError(str(exc)) from exc
        present = bool(packed) and any(
            len(line.split()) == 2 and line.split()[1] == HEAD_REF
            for line in packed.splitlines())
    if not present:
        return None
    if raw is not None and not raw.strip():
        raise HistoryReadError("history head ref is empty")
    commit = git_store.read_ref(git_dir, work_tree, HEAD_REF)
    if commit is None:
        raise HistoryReadError(
            "history head ref is unreadable or dangling; refusing to invent empty history")
    return commit


def _require_pinned(git_dir: Path, work_tree: Path, version_id: str) -> None:
    """A version is readable only through its own pin, pointing at itself."""
    ref = f"{VERSION_REF_PREFIX}/{version_id}"
    pinned = git_store.read_ref(git_dir, work_tree, ref)
    if pinned != version_id:
        raise HistoryReadError(f"version is not pinned: {version_id}")


def _validate_version_id(version_id: object) -> str:
    if not isinstance(version_id, str) or not _COMMIT_ID.fullmatch(version_id):
        raise HistoryReadError(f"invalid version id: {version_id!r}")
    return version_id


# --------------------------------------------------------------------- list


def _read_version_rows(git_dir: Path, work_tree: Path,
                       version_ids: list[str], head: str | None) -> list[dict]:
    """One Git read for every pinned version: hash, parents and manifest.

    The commit message is the authoritative manifest (see
    ``history_manifest._message_from_manifest``), so listing needs no per-entry
    tree walk.  Full tree/manifest agreement is enforced by ``read_manifest``
    when a caller actually opens a version.
    """
    result = git_store.run_git(
        git_dir, work_tree,
        "log", "--no-walk=unsorted", "--format=%H %P%x1f%B%x1e", *version_ids,
        check=False,
    )
    if result.returncode != 0:
        raise HistoryReadError("history version log is unreadable")
    rows: list[dict] = []
    for record in result.stdout.decode("utf-8", "replace").split("\x1e"):
        record = record.strip("\n")
        if not record:
            continue
        header, _, message = record.partition("\x1f")
        fields = header.split()
        if not fields or not _COMMIT_ID.fullmatch(fields[0]):
            continue
        version_id = fields[0]
        manifest = manifest_codec._manifest_from_message(message.strip())
        entries = manifest.get("entries") if isinstance(manifest, dict) else None
        rows.append({
            "version_id": version_id,
            "parents": fields[1:],
            "label": manifest.get("label") if isinstance(manifest, dict) else None,
            "film_revision": (
                manifest.get("film_revision") if isinstance(manifest, dict) else None),
            "entry_count": len(entries) if isinstance(entries, list) else 0,
            "total_bytes": (
                manifest.get("total_bytes") if isinstance(manifest, dict) else None),
            "closure_status": (
                manifest.get("closure_status") if isinstance(manifest, dict) else None),
            "is_head": version_id == head,
        })
    return rows


def _list_versions(project_id: str) -> dict:
    if _safe_dir(project_id, *_HISTORY_PARTS) is None:
        return {"status": "UNINITIALIZED", "versions": []}
    git_dir = _initialized_git_dir(project_id)
    _validate_format(project_id)
    work_tree = _project_root(project_id, create=False)
    refs = git_store.list_refs(git_dir, work_tree)
    version_refs = {
        ref: commit_id for ref, commit_id in refs.items()
        if ref.startswith(f"{VERSION_REF_PREFIX}/")
    }
    for ref, commit_id in version_refs.items():
        if (not isinstance(commit_id, str)
                or not _COMMIT_ID.fullmatch(commit_id)
                or ref != f"{VERSION_REF_PREFIX}/{commit_id}"):
            raise HistoryReadError(
                "history contains an invalid or unpinned version reference")
    pinned = sorted(version_refs.values())
    head = _read_head(git_dir, work_tree)
    if head is not None and head not in pinned:
        raise HistoryReadError("history head is not pinned as a version")
    versions = _read_version_rows(git_dir, work_tree, pinned, head) if pinned else []
    versions.sort(key=lambda row: row["version_id"], reverse=True)
    return {"status": "READY", "versions": versions}


def list_versions(project_id: str) -> dict:
    """List saved versions, or ``UNINITIALIZED`` without touching the project."""
    project_id = fd.validate_project_id(project_id)
    try:
        return _list_versions(project_id)
    except _READ_FAILURES as exc:
        raise _read_error(project_id, exc) from exc


# ------------------------------------------------------------------- manifest


def _read_manifest(project_id: str, version_id: object) -> dict:
    git_dir, work_tree = _require_initialized(project_id)
    _validate_format(project_id)
    version = _validate_version_id(version_id)
    _require_pinned(git_dir, work_tree, version)
    return ProjectVersionStore(project_id).load_existing(version)


def read_manifest(project_id: str, version_id: str) -> dict:
    """Return one version's validated manifest and entry list.

    ``project_version_store.load_existing`` cross-checks that the commit's tree
    and every CAS pointer agree with the recorded manifest, so an unpinned,
    unknown, rewritten or partially corrupt version fails closed.
    """
    project_id = fd.validate_project_id(project_id)
    try:
        return _read_manifest(project_id, version_id)
    except _READ_FAILURES as exc:
        raise _read_error(project_id, exc) from exc


# ----------------------------------------------------------------------- file


def _cas_directory(project_id: str, kind: str) -> Path | None:
    if kind == "media":
        return _safe_dir(
            project_id, *_HISTORY_PARTS, OBJECTS_DIRNAME, MEDIA_DIRNAME)
    if kind == "object":
        return _safe_dir(project_id, *_HISTORY_PARTS, OBJECTS_DIRNAME)
    raise HistoryReadError(f"invalid history object kind: {kind!r}")


def _read_version_file(project_id: str, manifest: dict, ref: object) -> dict:
    try:
        wanted = journal.validate_ref(ref)
    except journal.TransactionError as exc:
        raise HistoryReadError(
            f"history reference is not a safe project-relative path: {ref!r}") from exc
    entry = next(
        (item for item in manifest.get("entries") or []
         if item.get("ref") == wanted),
        None)
    if entry is None:
        raise HistoryReadError(
            f"reference is not recorded in this version: {wanted}")
    # The store's own invariant: an object file is named by its content digest.
    # A manifest that aliases one digest to another is not trusted.
    if entry.get("cas") != entry.get("sha256"):
        raise HistoryReadError(
            f"history manifest aliases its CAS digest: {wanted}")
    directory = _cas_directory(project_id, entry["kind"])
    if directory is None:
        raise HistoryReadError(
            f"history object is missing: {wanted}",
            code=HISTORY_READ_UNAVAILABLE)
    path = directory / entry["cas"]
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        raise HistoryReadError(
            f"history object is missing: {wanted}",
            code=HISTORY_READ_UNAVAILABLE) from None
    except OSError as exc:
        raise HistoryReadError(
            f"history object is unreadable: {wanted}: {exc}",
            code=HISTORY_READ_UNAVAILABLE) from exc
    if _is_linked_entry(metadata) or not stat.S_ISREG(metadata.st_mode):
        raise HistoryReadError(
            f"history object is a link or not a regular file: {wanted}")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise HistoryReadError(
            f"history object is unreadable: {wanted}: {exc}",
            code=HISTORY_READ_UNAVAILABLE) from exc
    if len(data) != entry["size_bytes"]:
        raise HistoryReadError(f"history object size mismatch: {wanted}")
    if _sha256_bytes(data) != entry["sha256"]:
        raise HistoryReadError(f"history object digest mismatch: {wanted}")
    return {
        "ref": wanted,
        "sha256": entry["sha256"],
        "size_bytes": len(data),
        "kind": entry["kind"],
        "data": data,
    }


def read_version_file(project_id: str, version_id: str, ref: str) -> dict:
    """Return the exact bytes a version recorded for one project-relative ref.

    The bytes always come from the version's content-addressed object, never
    from the live project file.  The ref must be recorded in that version's
    manifest and must pass the journal's path validation (no absolute/drive/
    UNC/URI/backslash/``..``/empty/`.` segments).
    """
    project_id = fd.validate_project_id(project_id)
    try:
        manifest = _read_manifest(project_id, version_id)
        return _read_version_file(project_id, manifest, ref)
    except _READ_FAILURES as exc:
        raise _read_error(project_id, exc) from exc


def verify_manifest_objects(
    project_id: str, manifest: dict, *, verified: set | None = None,
) -> None:
    """Verify every CAS object named by one validated manifest, read-only.

    A manifest/tree/pointer can be internally consistent while the CAS leaf is
    missing, a link, truncated or corrupted.  Delete-protection and other
    safety scans must treat such a partial history as UNKNOWN instead of
    trusting the manifest alone.  ``verified`` caches ``(kind, cas, sha, size)``
    tuples already checked in the current scan.
    """
    pid = fd.validate_project_id(project_id)
    entries = manifest.get("entries") if isinstance(manifest, dict) else None
    if not isinstance(entries, list):
        raise HistoryReadError("history manifest has no entry list")
    for entry in entries:
        if not isinstance(entry, dict):
            raise HistoryReadError("history manifest entry is not an object")
        ref = entry.get("ref")
        kind = entry.get("kind")
        cas = entry.get("cas")
        sha = entry.get("sha256")
        size = entry.get("size_bytes")
        if entry.get("cas") != sha:
            raise HistoryReadError(f"history manifest aliases its CAS digest: {ref}")
        if kind not in ("object", "media"):
            raise HistoryReadError(f"history manifest entry has an invalid kind: {ref}")
        if (not isinstance(cas, str) or not re.fullmatch(r"[0-9a-f]{64}", cas)
                or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha)
                or not isinstance(size, int) or isinstance(size, bool) or size < 0):
            raise HistoryReadError(f"history manifest entry has an invalid digest: {ref}")
        key = (kind, cas, sha, size)
        if verified is not None and key in verified:
            continue
        directory = _cas_directory(pid, kind)
        if directory is None:
            raise HistoryReadError(
                f"history object is missing: {ref}", code=HISTORY_READ_UNAVAILABLE)
        path = directory / cas
        try:
            metadata = path.lstat()
        except FileNotFoundError as exc:
            raise HistoryReadError(
                f"history object is missing: {ref}", code=HISTORY_READ_UNAVAILABLE
            ) from exc
        except OSError as exc:
            raise HistoryReadError(
                f"history object is unreadable: {ref}: {exc}",
                code=HISTORY_READ_UNAVAILABLE) from exc
        if _is_linked_entry(metadata) or not stat.S_ISREG(metadata.st_mode):
            raise HistoryReadError(
                f"history object is a link or not a regular file: {ref}")
        if metadata.st_size != size:
            raise HistoryReadError(f"history object size mismatch: {ref}")
        digest = hashlib.sha256()
        total = 0
        try:
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
                    total += len(chunk)
        except OSError as exc:
            raise HistoryReadError(
                f"history object is unreadable: {ref}: {exc}",
                code=HISTORY_READ_UNAVAILABLE) from exc
        if total != size or digest.hexdigest() != sha:
            raise HistoryReadError(f"history object digest mismatch: {ref}")
        if verified is not None:
            verified.add(key)
