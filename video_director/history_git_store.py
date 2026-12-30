"""Private Git object store for project version history (B2, §5.4).

The project's own version DAG lives in a private Git database under
``.video-director/history/git``; it is a completely separate database from any
personal ``.git`` of the project root or the repository being edited.  Every
Git invocation passes an explicit ``--git-dir`` and ``--work-tree`` so no user
configuration, hooks or parent-repository discovery can influence it, and no
command is ever run from inside the project's working tree.
"""
from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
import threading
from collections import OrderedDict
from pathlib import Path


class GitStoreError(RuntimeError):
    """A private history Git operation failed."""


_REPARSE_POINT_ATTRIBUTE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

_OBJECT_FANOUT_NAMES = frozenset(f"{value:02x}" for value in range(256))
_OBJECT_DIRECTORY_NAMES = _OBJECT_FANOUT_NAMES | {"info", "pack"}
_REF_DIRECTORY_NAMES = frozenset({"heads", "tags"})
_GIT_TOP_LEVEL_DIRECTORY_NAMES = frozenset(
    {"objects", "refs", "hooks", "info", "branches", "logs"})
_OBJECT_ID_PATTERN = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")

# Process-local validated-layout snapshots, keyed by normalized absolute
# git_dir path.  Each snapshot maps a directory's relative path tuple to its
# metadata signature; see _assert_layout_safe for the invalidation rules.
_LAYOUT_CACHE_LIMIT = 64
_LAYOUT_CACHE_LOCK = threading.Lock()
_LAYOUT_CACHE: OrderedDict[str, dict[tuple[str, ...], tuple[int, ...]]] = (
    OrderedDict())


def _is_link_or_reparse(metadata: os.stat_result) -> bool:
    return stat.S_ISLNK(metadata.st_mode) or bool(
        int(getattr(metadata, "st_file_attributes", 0) or 0)
        & _REPARSE_POINT_ATTRIBUTE)


def _require_ready_directory(git_dir: Path) -> os.stat_result:
    """Require an already-existing, real, non-reparse git directory.

    Every caller creates the directory through the validated history walk
    (``project_history._git_dir``) before initializing Git inside it.  Creating
    it here with ``parents=True`` would follow a pre-planted junction and build
    the private database outside the project, so a missing, linked or
    non-directory path fails closed instead.

    TOCTOU (not closed): ``lstat`` then the ``git init`` subprocess by path; a
    same-user swap between the check and the subprocess is not blocked.
    """
    try:
        metadata = git_dir.lstat()
    except OSError as exc:
        raise GitStoreError(
            f"history git directory is missing or unreadable: {git_dir}: "
            f"{exc}") from exc
    if _is_link_or_reparse(metadata):
        raise GitStoreError(
            f"history git directory is a link or reparse point: {git_dir}")
    if not stat.S_ISDIR(metadata.st_mode):
        raise GitStoreError(
            f"history git directory is not a directory: {git_dir}")
    return metadata


def _expected_child_directories(relative: tuple[str, ...]) -> frozenset[str]:
    """Names that Git requires to be real directories at this tree depth."""
    if not relative:
        return _GIT_TOP_LEVEL_DIRECTORY_NAMES
    if relative == ("objects",):
        return _OBJECT_DIRECTORY_NAMES
    if relative == ("refs",):
        return _REF_DIRECTORY_NAMES
    return frozenset()


def _directory_signature(metadata: os.stat_result) -> tuple[int, ...]:
    """Metadata identity of a validated directory for change detection.

    ``st_ctime_ns`` is the creation/change time and moves if the directory is
    replaced or its metadata is rewritten.  All recorded signatures come from
    ``lstat`` so comparison is exact on Windows (``DirEntry.stat`` may round
    timestamps from find data).
    """
    return (
        int(metadata.st_mode),
        int(getattr(metadata, "st_size", 0) or 0),
        int(getattr(metadata, "st_mtime_ns", 0) or 0),
        int(getattr(metadata, "st_ctime_ns", 0) or 0),
    )


def _validate_git_subtree(
        directory: Path,
        *,
        relative: tuple[str, ...] = (),
        snapshot: dict[tuple[str, ...], tuple[int, ...]],
        metadata: os.stat_result | None = None,
        previous: dict[tuple[str, ...], tuple[int, ...]] | None = None) -> None:
    """Recursively reject links or reparse points below an existing directory.

    Git writes by path into deeper targets than ``objects`` and ``refs``:
    two-hex object fan-out directories, ``objects/info``, ``objects/pack`` and
    nested ref namespaces such as ``refs/heads``.  A pre-planted link at any of
    those paths would redirect the write outside the project while the
    top-level check still passes, so every existing entry is inspected and a
    link anywhere in the tree fails closed.  Missing entries are allowed:
    ``git init`` creates them and a later write creates a fan-out directory.

    Non-directory entries are allowed at the leaves (loose objects and ref
    files), but names that Git requires to be directories (``objects/info``,
    ``objects/pack``, ``objects/<2-hex>``, ``refs/heads``, ``refs/tags``) must
    be real directories when present.

    Each validated real directory's metadata signature is recorded in
    ``snapshot`` so a later call can revalidate without rescanning unchanged
    directories (see ``_refresh_layout_snapshot``).  When ``previous`` is
    supplied, a child directory whose signature still matches the previous
    snapshot is carried over without recursing into it.

    TOCTOU (not closed): a link planted after this scan and before the Git
    subprocess runs is not blocked.
    """
    if metadata is None:
        try:
            metadata = directory.lstat()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise GitStoreError(
                f"history git directory is unreadable: {directory}: {exc}") from exc
    if _is_link_or_reparse(metadata):
        raise GitStoreError(
            f"history git entry is a link or reparse point: {directory}")
    if not stat.S_ISDIR(metadata.st_mode):
        raise GitStoreError(
            f"history git entry is not a directory: {directory}")
    snapshot[relative] = _directory_signature(metadata)
    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError:
        return
    except OSError as exc:
        raise GitStoreError(
            f"history git directory is unreadable: {directory}: {exc}") from exc
    expected_directories = _expected_child_directories(relative)
    for entry in entries:
        child = directory / entry.name
        try:
            child_metadata = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise GitStoreError(
                f"history git entry is unreadable: {child}: {exc}") from exc
        if _is_link_or_reparse(child_metadata):
            raise GitStoreError(
                f"history git entry is a link or reparse point: {child}")
        is_directory = stat.S_ISDIR(child_metadata.st_mode)
        if not is_directory and entry.name in expected_directories:
            raise GitStoreError(
                f"history git entry is not a directory: {child}")
        if is_directory:
            child_relative = relative + (entry.name,)
            # ``DirEntry.stat`` shares Windows find-data fields (mode and
            # reparse attributes) but may round directory timestamps, so the
            # canonical directory signature always comes from ``lstat``.
            try:
                directory_metadata = child.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise GitStoreError(
                    f"history git entry is unreadable: {child}: {exc}") from exc
            if _is_link_or_reparse(directory_metadata):
                raise GitStoreError(
                    f"history git entry is a link or reparse point: {child}")
            if not stat.S_ISDIR(directory_metadata.st_mode):
                raise GitStoreError(
                    f"history git entry is not a directory: {child}")
            child_signature = _directory_signature(directory_metadata)
            if (previous is not None
                    and previous.get(child_relative) == child_signature):
                snapshot[child_relative] = child_signature
                continue
            _validate_git_subtree(
                child, relative=child_relative, snapshot=snapshot,
                metadata=directory_metadata, previous=previous)


def _refresh_layout_snapshot(
        git_dir: Path,
        previous: dict[tuple[str, ...], tuple[int, ...]],
        root_metadata: os.stat_result,
) -> dict[tuple[str, ...], tuple[int, ...]] | None:
    """Revalidate a cached layout snapshot without rescanning unchanged dirs.

    Every recorded directory is ``lstat``-ed and compared with its recorded
    metadata signature.  A directory whose metadata changed is rescanned entry
    by entry and every new or changed child directory is validated recursively
    with the same rules as a full scan.  A recorded directory that vanished
    returns ``None`` so the caller falls back to a full scan.

    Invalidation assumes the filesystem updates a directory's own metadata
    (mtime/mode/inode/size) whenever its direct entries are added, removed or
    replaced, which NTFS and POSIX filesystems do for ordinary creates,
    renames and deletes.  A same-user actor who mutates a subtree without
    changing any validated directory's metadata (for example an in-place
    reparse attribute change on a leaf file, or a filesystem with coarse
    timestamps) is not detected until the next full rescan; that is the same
    same-user trust boundary as the documented TOCTOU window.
    """
    refreshed: dict[tuple[str, ...], tuple[int, ...]] = {}
    for relative in sorted(previous, key=lambda item: (len(item), item)):
        if relative in refreshed:
            continue
        directory = git_dir.joinpath(*relative) if relative else git_dir
        if relative:
            try:
                metadata = directory.lstat()
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise GitStoreError(
                    f"history git directory is unreadable: {directory}: {exc}") from exc
            if _is_link_or_reparse(metadata):
                raise GitStoreError(
                    f"history git entry is a link or reparse point: {directory}")
            if not stat.S_ISDIR(metadata.st_mode):
                raise GitStoreError(
                    f"history git entry is not a directory: {directory}")
        else:
            metadata = root_metadata
        if _directory_signature(metadata) == previous[relative]:
            refreshed[relative] = previous[relative]
            continue
        _validate_git_subtree(
            directory, relative=relative, snapshot=refreshed,
            metadata=metadata, previous=previous)
    return refreshed


def _assert_layout_safe(git_dir: Path) -> None:
    """Require the private Git write targets to be real directories.

    Git writes objects under ``<git>/objects`` and refs under ``<git>/refs`` by
    path, including nested fan-out/``info``/``pack`` and ref-namespace
    directories.  ``git init`` additionally copies its template into
    ``<git>/hooks``, ``<git>/info`` and ``<git>/description`` by path.  A
    pre-planted junction/symlink at any of those targets redirects writes
    outside the project while every check of ``git_dir`` itself still passes,
    so the whole existing tree is validated before any subprocess runs.
    Missing targets are allowed here: ``git init`` creates them and a later
    command fails on its own when the database is incomplete.

    Validation results are cached per process as a directory-metadata snapshot
    and revalidated on every call: unchanged directories are only ``lstat``-ed,
    changed directories (and any new child subtree) are rescanned, and any
    violation raises and drops the cached snapshot.  This avoids rescanning
    every loose object on each Git command while still rejecting a junction
    planted after an earlier successful command.  See
    ``_refresh_layout_snapshot`` for the invalidation assumptions.
    """
    root_metadata = _require_ready_directory(git_dir)
    key = os.path.normcase(os.path.abspath(os.fspath(git_dir)))
    with _LAYOUT_CACHE_LOCK:
        cached = _LAYOUT_CACHE.get(key)
        if cached is not None:
            try:
                refreshed = _refresh_layout_snapshot(
                    git_dir, cached, root_metadata)
            except Exception:
                _LAYOUT_CACHE.pop(key, None)
                raise
            if refreshed is not None:
                _LAYOUT_CACHE[key] = refreshed
                _LAYOUT_CACHE.move_to_end(key)
                return
            _LAYOUT_CACHE.pop(key, None)
        snapshot: dict[tuple[str, ...], tuple[int, ...]] = {}
        try:
            _validate_git_subtree(
                git_dir, snapshot=snapshot, metadata=root_metadata)
        except Exception:
            _LAYOUT_CACHE.pop(key, None)
            raise
        _LAYOUT_CACHE[key] = snapshot
        _LAYOUT_CACHE.move_to_end(key)
        while len(_LAYOUT_CACHE) > _LAYOUT_CACHE_LIMIT:
            _LAYOUT_CACHE.popitem(last=False)


def _git_env() -> dict[str, str]:
    """Isolate the private store from user/system Git configuration."""
    env = dict(os.environ)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["HOME"] = env.get("VIDEO_DIRECTOR_HISTORY_HOME", env.get("HOME", ""))
    env["GIT_CONFIG_GLOBAL"] = env.get(
        "VIDEO_DIRECTOR_HISTORY_GITCONFIG", os.devnull
    )
    # Disable anything that could rewrite user state or invoke hooks.
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        env.pop(key, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "true"
    return env


def run_git(git_dir: Path, work_tree: Path, *args: str, check: bool = True,
            stdin: bytes | None = None) -> subprocess.CompletedProcess:
    """Run one Git command against the private history database.

    ``--git-dir`` / ``--work-tree`` must precede the subcommand, so they are
    emitted before ``args``.  The subprocess runs with the working directory set
    to ``work_tree`` but a fully isolated environment: no user/global config,
    no hooks, no GIT_* leakage from the caller.
    """
    _assert_layout_safe(git_dir)
    command = [
        "git",
        "--git-dir", os.fspath(git_dir),
        "--work-tree", os.fspath(work_tree),
        *args,
    ]
    result = subprocess.run(
        command,
        check=False,
        input=stdin,
        capture_output=True,
        env=_git_env(),
        cwd=os.fspath(work_tree),
    )
    if check and result.returncode != 0:
        raise GitStoreError(
            f"private history git failed: {' '.join(args)}: "
            + result.stderr.decode("utf-8", "replace").strip()
        )
    return result


def init_repository(git_dir: Path, work_tree: Path) -> None:
    _assert_layout_safe(git_dir)
    # ``git init --bare`` rejects --work-tree, so this one invocation is special.
    env = _git_env()
    for name in ("GIT_DIR", "GIT_WORK_TREE"):
        env.pop(name, None)
    subprocess.run(
        ["git", "init", "--bare", "--quiet", os.fspath(git_dir)],
        capture_output=True, env=env, cwd=os.fspath(work_tree), check=True,
    )
    run_git(git_dir, work_tree, "config", "core.bare", "true")
    # Never let the store write reflogs or touch a template directory.
    run_git(git_dir, work_tree, "config", "core.logAllRefUpdates", "false")
    run_git(git_dir, work_tree, "config", "gc.auto", "0")
    run_git(git_dir, work_tree, "config", "receive.denyCurrentBranch", "updateInstead")


def hash_blob(git_dir: Path, work_tree: Path, data: bytes) -> str:
    result = run_git(git_dir, work_tree, "hash-object", "-w", "--stdin", stdin=data)
    return result.stdout.decode("utf-8").strip()


def write_blob(git_dir: Path, work_tree: Path, data: bytes) -> str:
    """Persist bytes as a Git blob and return its object id."""
    return hash_blob(git_dir, work_tree, data)


def _index_matches_entries(output: bytes, entries: dict[str, str]) -> bool:
    """Return True when ``git ls-files -z --stage`` matches ``entries`` exactly."""
    records = output.split(b"\0")
    if records and records[-1] == b"":
        records.pop()
    if len(records) != len(entries):
        return False
    seen: dict[bytes, bytes] = {}
    for record in records:
        meta, separator, path = record.partition(b"\t")
        if not separator:
            return False
        fields = meta.split()
        if (len(fields) != 3 or fields[0] != b"100644"
                or fields[2] != b"0"):
            return False
        seen[path] = fields[1]
    expected = {
        os.fsencode(path): blob_id.encode("ascii")
        for path, blob_id in entries.items()
    }
    return seen == expected


def build_tree(git_dir: Path, work_tree: Path, entries: dict[str, str]) -> str:
    """Build a tree from ``relative path -> blob id``; return the tree id.

    All entries are fed to one ``update-index -z --index-info`` invocation
    against a *private, unique* index file (one subprocess for the whole tree
    instead of one ``update-index`` process per path), then the resulting index
    is verified against the requested entries and written with a single
    ``write-tree``.  ``--index-info`` silently ignores invalid paths or
    conflicting file/directory entries, so the verification step makes any
    rejection fail closed instead of returning a tree that is missing entries.
    A fixed index path would make a failed build leak stale entries into the
    next build, so the index is created fresh per call and removed in
    ``finally`` even when a command fails.  The working tree is never touched.
    """
    _assert_layout_safe(git_dir)
    if not entries:
        return run_git(git_dir, work_tree, "hash-object", "-w", "-t", "tree",
                       stdin=b"").stdout.decode("utf-8").strip()
    index_info = bytearray()
    for path, blob_id in sorted(entries.items()):
        if not isinstance(blob_id, str) or not _OBJECT_ID_PATTERN.fullmatch(blob_id):
            raise GitStoreError(
                f"private history git failed: update-index: invalid blob id "
                f"for path {path!r}: {blob_id!r}"
            )
        index_info += b"100644 " + blob_id.encode("ascii") + b"\t"
        index_info += os.fsencode(path) + b"\0"
    handle, index_name = tempfile.mkstemp(prefix=".build-", suffix=".index",
                                          dir=os.fspath(git_dir))
    os.close(handle)
    index_path = Path(index_name)
    # A zero-byte file is not a valid Git index; git rejects it with "index
    # file smaller than expected".  Remove it so update-index creates a fresh,
    # genuinely empty index at this unique path.
    index_path.unlink()
    try:
        env = dict(_git_env())
        env["GIT_INDEX_FILE"] = index_name
        base = ["git", "--git-dir", os.fspath(git_dir),
                "--work-tree", os.fspath(work_tree)]
        populated = subprocess.run(
            [*base, "update-index", "-z", "--index-info"],
            input=bytes(index_info),
            capture_output=True, check=False, env=env, cwd=os.fspath(work_tree),
        )
        if populated.returncode != 0:
            raise GitStoreError(
                "private history git failed: update-index: "
                + populated.stderr.decode("utf-8", "replace").strip()
            )
        listed = subprocess.run(
            [*base, "ls-files", "-z", "--stage"],
            capture_output=True, check=False, env=env, cwd=os.fspath(work_tree),
        )
        if listed.returncode != 0:
            raise GitStoreError(
                "private history git failed: update-index: "
                + listed.stderr.decode("utf-8", "replace").strip()
            )
        if not _index_matches_entries(listed.stdout, entries):
            detail = populated.stderr.decode("utf-8", "replace").strip()
            raise GitStoreError(
                "private history git failed: update-index: "
                + (detail or "the index did not match the requested entries; "
                   "refusing to build a partial tree")
            )
        written = subprocess.run(
            [*base, "write-tree"],
            capture_output=True, check=False, env=env, cwd=os.fspath(work_tree),
        )
        if written.returncode != 0:
            raise GitStoreError(
                "private history git failed: write-tree: "
                + written.stderr.decode("utf-8", "replace").strip()
            )
        return written.stdout.decode("utf-8").strip()
    finally:
        try:
            index_path.unlink()
        except FileNotFoundError:
            pass


def commit_tree(
    git_dir: Path,
    work_tree: Path,
    tree_id: str,
    *,
    message: str,
    parents: list[str] | None = None,
) -> str:
    """Create a commit object on the given tree and parents.

    Author/committer are fixed values so the private database never needs (and
    never reads) the user's Git identity.
    """
    _assert_layout_safe(git_dir)
    env = dict(_git_env())
    env["GIT_AUTHOR_NAME"] = "video-director"
    env["GIT_AUTHOR_EMAIL"] = "history@local"
    env["GIT_COMMITTER_NAME"] = "video-director"
    env["GIT_COMMITTER_EMAIL"] = "history@local"
    args = ["commit-tree", tree_id]
    for parent in parents or []:
        args += ["-p", parent]
    args += ["-m", message]
    result = subprocess.run(
        ["git", "--git-dir", os.fspath(git_dir), "--work-tree", os.fspath(work_tree), *args],
        capture_output=True, check=False, env=env, cwd=os.fspath(work_tree),
    )
    if result.returncode != 0:
        raise GitStoreError(
            "private history git failed: commit-tree: "
            + result.stderr.decode("utf-8", "replace").strip()
        )
    return result.stdout.decode("utf-8").strip()


def update_ref(git_dir: Path, work_tree: Path, ref: str, commit_id: str) -> None:
    run_git(git_dir, work_tree, "update-ref", ref, commit_id)


def read_ref(git_dir: Path, work_tree: Path, ref: str) -> str | None:
    """Return a ref's commit id, or None when it is absent or broken.

    A dangling/broken ref must not raise: callers distinguish "no history" from
    "corrupt history" themselves, and ``git rev-parse --verify`` reports a
    broken ref through exit status plus stderr text.
    """
    result = run_git(git_dir, work_tree, "rev-parse", "--verify", "--quiet", ref,
                     check=False)
    if result.returncode != 0:
        return None
    value = result.stdout.decode("utf-8").strip()
    return value or None


def list_refs(git_dir: Path, work_tree: Path) -> dict[str, str]:
    result = run_git(git_dir, work_tree, "for-each-ref", "--format=%(refname) %(objectname)")
    refs: dict[str, str] = {}
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) == 2:
            refs[parts[0]] = parts[1]
    return refs


def commit_parents(git_dir: Path, work_tree: Path, commit_id: str) -> list[str]:
    result = run_git(
        git_dir, work_tree, "rev-list", "--parents", "-n", "1", commit_id
    )
    parts = result.stdout.decode("utf-8").split()
    return parts[1:] if len(parts) > 1 else []


def commit_message(git_dir: Path, work_tree: Path, commit_id: str) -> str:
    result = run_git(git_dir, work_tree, "log", "-1", "--format=%B", commit_id)
    return result.stdout.decode("utf-8", "replace").strip()


def fsck(git_dir: Path, work_tree: Path) -> list[str]:
    result = run_git(git_dir, work_tree, "fsck", "--no-progress", check=False)
    problems = [
        line for line in result.stderr.decode("utf-8", "replace").splitlines()
        if line.strip()
    ]
    return problems


def list_tree_files(git_dir: Path, work_tree: Path, tree_id: str) -> dict[str, str]:
    """Return ``relative path -> blob id`` for a tree id."""
    result = run_git(git_dir, work_tree, "ls-tree", "-r", "-z", tree_id, check=False)
    if result.returncode != 0:
        return {}
    entries: dict[str, str] = {}
    for record in result.stdout.split(b"\0"):
        if not record:
            continue
        meta, _, path = record.partition(b"\t")
        fields = meta.decode("utf-8", "replace").split()
        if len(fields) >= 3 and fields[1] == "blob":
            entries[path.decode("utf-8", "replace")] = fields[2]
    return entries


def read_blob(git_dir: Path, work_tree: Path, blob_id: str) -> bytes:
    return run_git(git_dir, work_tree, "cat-file", "blob", blob_id).stdout