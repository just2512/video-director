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
import stat
import subprocess
import tempfile
from pathlib import Path


class GitStoreError(RuntimeError):
    """A private history Git operation failed."""


_REPARSE_POINT_ATTRIBUTE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

_OBJECT_FANOUT_NAMES = frozenset(f"{value:02x}" for value in range(256))
_OBJECT_DIRECTORY_NAMES = _OBJECT_FANOUT_NAMES | {"info", "pack"}
_REF_DIRECTORY_NAMES = frozenset({"heads", "tags"})
_GIT_TOP_LEVEL_DIRECTORY_NAMES = frozenset(
    {"objects", "refs", "hooks", "info", "branches", "logs"})


def _is_link_or_reparse(metadata: os.stat_result) -> bool:
    return stat.S_ISLNK(metadata.st_mode) or bool(
        int(getattr(metadata, "st_file_attributes", 0) or 0)
        & _REPARSE_POINT_ATTRIBUTE)


def _require_ready_directory(git_dir: Path) -> None:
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


def _validate_git_subtree(
        directory: Path,
        *,
        expected_directories: frozenset[str] = frozenset()) -> None:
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

    TOCTOU (not closed): a link planted after this scan and before the Git
    subprocess runs is not blocked.
    """
    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError:
        return
    except OSError as exc:
        raise GitStoreError(
            f"history git directory is unreadable: {directory}: {exc}") from exc
    for entry in entries:
        child = directory / entry.name
        try:
            metadata = child.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise GitStoreError(
                f"history git entry is unreadable: {child}: {exc}") from exc
        if _is_link_or_reparse(metadata):
            raise GitStoreError(
                f"history git entry is a link or reparse point: {child}")
        is_directory = stat.S_ISDIR(metadata.st_mode)
        if not is_directory and entry.name in expected_directories:
            raise GitStoreError(
                f"history git entry is not a directory: {child}")
        if is_directory:
            _validate_git_subtree(child)


def _assert_layout_safe(git_dir: Path) -> None:
    """Require the private Git write targets to be real directories.

    Git writes objects under ``<git>/objects`` and refs under ``<git>/refs`` by
    path, including nested fan-out/``info``/``pack`` and ref-namespace
    directories.  ``git init`` additionally copies its template into
    ``<git>/hooks``, ``<git>/info`` and ``<git>/description`` by path.  A
    pre-planted junction/symlink at any of those targets redirects writes
    outside the project while every check of ``git_dir`` itself still passes,
    so the whole existing tree is validated recursively before any subprocess
    runs.  Missing targets are allowed here: ``git init`` creates them and a
    later command fails on its own when the database is incomplete.
    """
    _require_ready_directory(git_dir)
    _validate_git_subtree(
        git_dir, expected_directories=_GIT_TOP_LEVEL_DIRECTORY_NAMES)
    for name in ("objects", "refs"):
        child = git_dir / name
        try:
            metadata = child.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise GitStoreError(
                f"history git {name} directory is missing or unreadable: "
                f"{child}: {exc}") from exc
        if _is_link_or_reparse(metadata):
            raise GitStoreError(
                f"history git {name} directory is a link or reparse point: "
                f"{child}")
        if not stat.S_ISDIR(metadata.st_mode):
            raise GitStoreError(
                f"history git {name} is not a directory: {child}")
        expected = (_OBJECT_DIRECTORY_NAMES if name == "objects"
                    else _REF_DIRECTORY_NAMES)
        _validate_git_subtree(child, expected_directories=expected)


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


def build_tree(git_dir: Path, work_tree: Path, entries: dict[str, str]) -> str:
    """Build a tree from ``relative path -> blob id``; return the tree id.

    Uses ``update-index`` (one invocation per path so nested paths are created
    exactly as recorded) against a *private, unique* index file, then a single
    ``write-tree``.  A fixed index path would make a failed build leak stale
    entries into the next build, so the index is created fresh per call and
    removed in ``finally`` even when a command fails.  The working tree is
    never touched.
    """
    _assert_layout_safe(git_dir)
    if not entries:
        return run_git(git_dir, work_tree, "hash-object", "-w", "-t", "tree",
                       stdin=b"").stdout.decode("utf-8").strip()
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
        for path, blob_id in sorted(entries.items()):
            result = subprocess.run(
                [*base, "update-index", "--add", "--cacheinfo",
                 f"100644,{blob_id},{path}"],
                capture_output=True, check=False, env=env, cwd=os.fspath(work_tree),
            )
            if result.returncode != 0:
                raise GitStoreError(
                    "private history git failed: update-index: "
                    + result.stderr.decode("utf-8", "replace").strip()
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