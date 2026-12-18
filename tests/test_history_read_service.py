"""Read-only Project History snapshot API for Screening Revision A/B.

These tests bind the read-only contract: an uninitialized query must not
create anything, an initialized query must not change a single project byte,
and a saved version must be served from its own pinned content-addressed
snapshot rather than the live working tree.  Corrupt, unpinned and unsafe
inputs fail closed.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from video_director import config
from video_director import film_document as fd
from video_director import history_git_store as git_store
from video_director import history_manifest as manifest_codec
from video_director import history_read_service as read_service
from video_director import history_transaction as journal
from video_director import project_history as history
from video_director import project_version_store as store_module

_FILM = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{{margin:0;width:100%;height:100%;overflow:hidden}}</style></head>
<body><section id="scene" data-label="scene">
<iframe id="scene-frame" src="scenes/a.html#t=0,1" at="0"
 style="left:0px;top:0px;width:160px;height:90px"></iframe>
</section>
<section id="clip-track" data-label="clip">
<video id="clip" src="media/clip.mp4#t=0,1" at="0"
 style="left:0px;top:0px;width:160px;height:90px"></video>
</section></body></html>"""

_SCENE = b"<html><head></head><body>scene-v1</body></html>"
_CLIP = b"clip-v1"
_LIVE_FILM = _FILM.replace(
    'data-label="scene"', 'data-label="scene-live"').encode("utf-8")


def _storage(tmp_path, monkeypatch) -> Path:
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    return storage


def _write(root: Path, rel: str, data: bytes) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _make_project(pid: str, storage: Path) -> Path:
    root = storage / pid
    root.mkdir(parents=True, exist_ok=True)
    _write(root, "film.html", _FILM.encode("utf-8"))
    _write(root, "scenes/a.html", _SCENE)
    _write(root, "media/clip.mp4", _CLIP)
    fd.parse_film((root / fd.FILM_NAME).read_text(encoding="utf-8"))
    return root


def _init_user_git(root: Path) -> Path:
    """A real personal Git repo the history engine must never touch."""
    subprocess.run(["git", "init", "--quiet", os.fspath(root)], check=True,
                   capture_output=True)
    sentinel = _write(root, ".git/claude-sentinel", b"do-not-touch\n")
    return sentinel


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fingerprint(root: Path) -> dict[str, tuple]:
    """Every file path, size and SHA-256 plus every directory path."""
    state: dict[str, tuple] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            state[rel] = ("link", os.readlink(path))
        elif path.is_dir():
            state[rel] = ("dir",)
        elif path.is_file():
            data = path.read_bytes()
            state[rel] = ("file", len(data), _sha(data))
        else:
            state[rel] = ("other",)
    return state


def _save(project_id: str = "p1", *, label: str | None = None) -> dict:
    return store_module.ProjectVersionStore(project_id).save(label=label)


def _git(project_id: str) -> tuple[Path, Path]:
    root = history._project_root(project_id)
    return root / ".video-director/history/git", root


def _assert_no_absolute_paths(message: BaseException | str, *paths: Path) -> None:
    """Read errors must expose project-relative refs and names only."""
    text = str(message)
    for path in paths:
        raw = str(path)
        assert raw not in text, text
        assert raw.replace("\\", "/") not in text, text
        assert raw.replace("\\", "\\\\") not in text, text


def _link_directory(link: Path, target: Path) -> bool:
    """Create a directory junction (Windows) or symlink; False when refused."""
    if os.name == "nt":
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", os.fspath(link), os.fspath(target)],
            check=False, capture_output=True)
        if created.returncode == 0:
            return True
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        return False


# ----------------------------------------------------- non-creating read paths


def test_absent_storage_root_is_never_created_and_error_is_path_free(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    assert not storage.exists()
    calls = (
        lambda: read_service.list_versions("p1"),
        lambda: read_service.read_manifest("p1", "0" * 40),
        lambda: read_service.read_version_file("p1", "0" * 40, "film.html"),
    )

    # Thread-local spy: every storage-root lookup made by this thread during a
    # read API must be the non-creating form. A foreign background thread in
    # the full suite cannot make this assertion flaky.
    seen: list[bool] = []
    main_thread = threading.get_ident()
    real_root = config.composer_storage_root

    def spy(*, create: bool = True):
        if threading.get_ident() == main_thread:
            seen.append(create)
        return real_root(create=create)

    monkeypatch.setattr(config, "composer_storage_root", spy)
    for call in calls:
        with pytest.raises(read_service.HistoryReadError) as info:
            call()
        assert info.value.code
        _assert_no_absolute_paths(info.value, storage, storage / "p1")
    assert seen and all(create is False for create in seen)

    # Filesystem assertion in a fresh process: no unrelated suite thread or
    # fixture can create the directory between the read call and the check.
    script = r"""
import os
import tempfile
from pathlib import Path
# Private probe path: the parent suite's other threads cannot create it.
storage = Path(tempfile.mkdtemp(prefix="vd-read-probe-")) / "storage"
os.environ["VIDEO_DIRECTOR_STORAGE_ROOT"] = str(storage)
from video_director import history_read_service as read_service
calls = (
    lambda: read_service.list_versions("p1"),
    lambda: read_service.read_manifest("p1", "0" * 40),
    lambda: read_service.read_version_file("p1", "0" * 40, "film.html"),
)
for call in calls:
    try:
        call()
    except read_service.HistoryReadError as exc:
        text = str(exc)
        if str(storage) in text or str(storage / "p1") in text:
            raise SystemExit(5)
    else:
        raise SystemExit(6)
raise SystemExit(0 if not storage.exists() else 7)
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False, capture_output=True, text=True, env=env,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_absent_project_root_is_not_created_and_error_is_path_free(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    storage.mkdir()
    with pytest.raises(read_service.HistoryReadError) as info:
        read_service.list_versions("p1")
    assert not (storage / "p1").exists()
    assert info.value.code
    _assert_no_absolute_paths(info.value, storage, storage / "p1")


def test_linked_history_directory_fails_closed_without_path_leak(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    outside = tmp_path / "outside-history"
    outside.mkdir()
    sentinel = outside / "keep.bin"
    sentinel.write_bytes(b"outside\n")
    link = root / ".video-director"
    if not _link_directory(link, outside):
        pytest.skip("no link/reparse creation is permitted in this environment")
    try:
        for call in (lambda: read_service.list_versions("p1"),
                     lambda: read_service.read_manifest("p1", "0" * 40)):
            with pytest.raises(read_service.HistoryReadError) as info:
                call()
            assert info.value.code
            _assert_no_absolute_paths(info.value, storage, root)
        # The linked target is untouched and no history tree was created.
        assert sorted(path.name for path in outside.iterdir()) == ["keep.bin"]
        assert sentinel.read_bytes() == b"outside\n"
        assert not (outside / "history").exists()
    finally:
        _remove_leaf(link)


# ----------------------------------------------------------------- uninitialized


def test_uninitialized_query_returns_uninitialized_and_creates_nothing(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    _init_user_git(root)
    before = _fingerprint(root)

    assert read_service.list_versions("p1") == {
        "status": "UNINITIALIZED", "versions": []}

    # No history metadata of any kind was created, and the project is byte-for-
    # byte identical (including the personal .git sentinel).
    assert not (root / ".video-director").exists()
    assert _fingerprint(root) == before


def test_read_manifest_before_initialization_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    with pytest.raises(read_service.HistoryReadError) as info:
        read_service.read_manifest("p1", "0" * 40)
    assert info.value.code == read_service.HISTORY_READ_UNAVAILABLE
    _assert_no_absolute_paths(info.value, storage, root)
    assert not (root / ".video-director").exists()


# --------------------------------------------------------------------- initialized


def test_list_manifest_and_exact_saved_bytes(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    sentinel = _init_user_git(root)
    saved_clip = _CLIP
    saved_film = (root / "film.html").read_bytes()

    saved = _save(label="v1")
    version_id = saved["version_id"]

    listed = read_service.list_versions("p1")
    assert listed["status"] == "READY"
    row = next(item for item in listed["versions"]
               if item["version_id"] == version_id)
    assert row["is_head"] is True
    assert row["label"] == "v1"
    assert row["film_revision"] == saved["film_revision"]
    assert row["entry_count"] == len(saved["entries"])
    assert row["total_bytes"] == saved["total_bytes"]
    assert row["closure_status"] == "COMPLETE"
    assert set(row["parents"]) == set(saved["parents"])

    manifest = read_service.read_manifest("p1", version_id)
    assert manifest["version_id"] == version_id
    assert {entry["ref"] for entry in manifest["entries"]} == {
        entry["ref"] for entry in saved["entries"]}

    film_file = read_service.read_version_file("p1", version_id, "film.html")
    assert film_file["data"] == saved_film
    assert film_file["sha256"] == _sha(saved_film)
    assert film_file["size_bytes"] == len(saved_film)
    assert film_file["kind"] in ("object", "media")

    clip_file = read_service.read_version_file("p1", version_id, "media/clip.mp4")
    assert clip_file["data"] == saved_clip

    # The live working file moves on: the saved version must not follow it.
    (root / "film.html").write_bytes(b"<html>live-edit</html>")
    again = read_service.read_version_file("p1", version_id, "film.html")
    assert again["data"] == saved_film
    assert (root / "film.html").read_bytes() == b"<html>live-edit</html>"

    # The initialized read path changed nothing, including the user .git.
    before = _fingerprint(root)
    read_service.list_versions("p1")
    read_service.read_manifest("p1", version_id)
    read_service.read_version_file("p1", version_id, "film.html")
    assert _fingerprint(root) == before
    assert sentinel.read_bytes() == b"do-not-touch\n"


def test_initialized_query_fingerprint_unchanged(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    _init_user_git(root)
    saved = _save()
    before = _fingerprint(root)

    listed = read_service.list_versions("p1")
    assert listed["status"] == "READY"
    for row in listed["versions"]:
        read_service.read_manifest("p1", row["version_id"])
    read_service.read_version_file("p1", saved["version_id"], "scenes/a.html")

    assert _fingerprint(root) == before
    assert not any(path.name.startswith(".video-director.ts") for path in root.iterdir())


def test_uninitialized_query_then_normal_save_still_works(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    assert read_service.list_versions("p1")["status"] == "UNINITIALIZED"
    saved = _save()
    listed = read_service.list_versions("p1")
    assert listed["status"] == "READY"
    assert [row["version_id"] for row in listed["versions"]] == [saved["version_id"]]


# ------------------------------------------------------------------- fail closed


def test_unknown_and_invalid_version_ids_fail_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    _save()
    for bad in ("0" * 40, "abc", "", None, "../../etc/passwd"):
        with pytest.raises(read_service.HistoryReadError):
            read_service.read_manifest("p1", bad)


def test_unpinned_version_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    saved = _save()
    git_dir, work_tree = _git("p1")
    git_store.run_git(
        git_dir, work_tree, "update-ref", "-d",
        f"{history.VERSION_REF_PREFIX}/{saved['version_id']}")

    with pytest.raises(read_service.HistoryReadError):
        read_service.read_manifest("p1", saved["version_id"])


def test_manifest_tree_mismatch_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    _save()
    git_dir, work_tree = _git("p1")
    data = b"film-bytes"
    blob = git_store.write_blob(
        git_dir, work_tree,
        history._pointer_bytes("object", _sha(data), len(data)))
    # The tree holds film.html, the message claims a different ref.
    tree = git_store.build_tree(git_dir, work_tree, {"film.html": blob})
    message = manifest_codec._message_from_manifest({
        "parents": [],
        "entries": [{"ref": "scenes/other.html", "kind": "object",
                     "sha256": _sha(data), "size_bytes": len(data),
                     "cas": _sha(data)}],
    })
    commit_id = git_store.commit_tree(
        git_dir, work_tree, tree, message=message, parents=[])
    git_store.update_ref(
        git_dir, work_tree, f"{history.VERSION_REF_PREFIX}/{commit_id}", commit_id)

    with pytest.raises(read_service.HistoryReadError):
        read_service.read_manifest("p1", commit_id)


def test_unreadable_manifest_message_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    _save()
    git_dir, work_tree = _git("p1")
    blob = git_store.write_blob(git_dir, work_tree, b"placeholder")
    tree = git_store.build_tree(git_dir, work_tree, {"film.html": blob})
    commit_id = git_store.commit_tree(
        git_dir, work_tree, tree, message="VERSION not-json", parents=[])
    git_store.update_ref(
        git_dir, work_tree, f"{history.VERSION_REF_PREFIX}/{commit_id}", commit_id)

    with pytest.raises(read_service.HistoryReadError):
        read_service.read_manifest("p1", commit_id)


@pytest.mark.parametrize("entries", [
    None,
    "not-a-list",
    {"ref": "film.html"},
    [None],
    [{"kind": "object"}],
])
def test_malformed_manifest_entries_fail_as_typed_error(
        tmp_path, monkeypatch, entries):
    """entries: null/dict/items without ref must not escape as TypeError."""
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    _save()
    git_dir, work_tree = _git("p1")
    blob = git_store.write_blob(git_dir, work_tree, b"placeholder")
    tree = git_store.build_tree(git_dir, work_tree, {"film.html": blob})
    message = manifest_codec._message_from_manifest({
        "parents": [],
        "entries": entries,
    })
    commit_id = git_store.commit_tree(
        git_dir, work_tree, tree, message=message, parents=[])
    git_store.update_ref(
        git_dir, work_tree, f"{history.VERSION_REF_PREFIX}/{commit_id}", commit_id)

    with pytest.raises(read_service.HistoryReadError):
        read_service.read_manifest("p1", commit_id)


# ---------------------------------------------------------------- unsafe refs


@pytest.mark.parametrize("ref", [
    "",
    "/etc/passwd",
    "//server/share/film.html",
    "C:/project/film.html",
    "C:\\project\\film.html",
    "file:///film.html",
    "../film.html",
    "scenes/../film.html",
    "scenes//a.html",
    "scenes\\a.html",
    "film.html ",
    "film.html:stream",
    ".video-director/history/format.json",
    "scenes/other.html",
])
def test_invalid_or_unrecorded_ref_fails_closed(tmp_path, monkeypatch, ref):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    saved = _save()
    with pytest.raises(read_service.HistoryReadError):
        read_service.read_version_file("p1", saved["version_id"], ref)


# ------------------------------------------------------------- corrupt objects


def _film_entry(version_id: str) -> dict:
    manifest = read_service.read_manifest("p1", version_id)
    return next(entry for entry in manifest["entries"]
                if entry["ref"] == "film.html")


def test_missing_object_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    saved = _save()
    entry = _film_entry(saved["version_id"])
    history._object_path("p1", entry["kind"], entry["cas"]).unlink()
    with pytest.raises(read_service.HistoryReadError) as info:
        read_service.read_version_file("p1", saved["version_id"], "film.html")
    assert info.value.code == read_service.HISTORY_READ_UNAVAILABLE
    _assert_no_absolute_paths(info.value, storage, root)
    assert "film.html" in str(info.value)


def test_corrupted_object_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    saved = _save()
    entry = _film_entry(saved["version_id"])
    path = history._object_path("p1", entry["kind"], entry["cas"])
    original = path.read_bytes()
    # Same size, different bytes: only the SHA-256 check can catch this.
    path.write_bytes(bytes((byte ^ 0xFF) for byte in original))
    with pytest.raises(read_service.HistoryReadError):
        read_service.read_version_file("p1", saved["version_id"], "film.html")


def test_wrong_object_size_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    saved = _save()
    entry = _film_entry(saved["version_id"])
    history._object_path("p1", entry["kind"], entry["cas"]).write_bytes(b"x")
    with pytest.raises(read_service.HistoryReadError):
        read_service.read_version_file("p1", saved["version_id"], "film.html")


def test_linked_cas_leaf_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    saved = _save()
    entry = _film_entry(saved["version_id"])
    outside, original = _linked_cas_leaf(tmp_path, entry)
    try:
        with pytest.raises(read_service.HistoryReadError):
            read_service.read_version_file("p1", saved["version_id"], "film.html")
        assert outside.read_bytes() == original
    finally:
        _remove_leaf(history._object_path("p1", entry["kind"], entry["cas"]))


# --------------------------------------------------- format / head corruption


def test_corrupt_head_ref_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    _save()
    git_dir, _ = _git("p1")
    (git_dir / "refs/heads/main").write_text("not-a-commit\n", encoding="utf-8")
    with pytest.raises(read_service.HistoryReadError):
        read_service.list_versions("p1")


def test_corrupt_format_file_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    _save()
    (root / ".video-director/history/format.json").write_text(
        json.dumps({"format_version": 999}), encoding="utf-8")
    with pytest.raises(read_service.HistoryReadError):
        read_service.list_versions("p1")


# --------------------------------------------------- partial / corrupt stores


def test_preexisting_history_dir_without_git_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    history_root = root / ".video-director/history"
    history_root.mkdir(parents=True)
    (history_root / "format.json").write_text(
        json.dumps({"format_version": 2}), encoding="utf-8")
    before = _fingerprint(root)

    with pytest.raises(read_service.HistoryReadError):
        read_service.list_versions("p1")
    with pytest.raises(read_service.HistoryReadError):
        read_service.read_manifest("p1", "0" * 40)
    assert _fingerprint(root) == before


def test_preexisting_history_git_without_head_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    git_dir = root / ".video-director/history/git"
    git_dir.mkdir(parents=True)
    (root / ".video-director/history/format.json").write_text(
        json.dumps({"format_version": 2}), encoding="utf-8")
    before = _fingerprint(root)

    with pytest.raises(read_service.HistoryReadError):
        read_service.list_versions("p1")
    with pytest.raises(read_service.HistoryReadError):
        read_service.read_version_file("p1", "0" * 40, "film.html")
    assert _fingerprint(root) == before


def test_initialized_store_without_format_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    _save()
    format_path = root / ".video-director/history/format.json"
    format_path.unlink()
    before = _fingerprint(root)

    with pytest.raises(read_service.HistoryReadError):
        read_service.list_versions("p1")
    assert _fingerprint(root) == before


# ------------------------------------------------- restore / verify CAS leaves


def _remove_leaf(path: Path) -> None:
    """Remove a symlink or (Windows) directory junction without touching target."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        try:
            os.rmdir(path)
        except OSError:
            subprocess.run(["cmd", "/c", "rmdir", os.fspath(path)],
                           check=False, capture_output=True)


def _linked_cas_leaf(tmp_path, entry: dict) -> tuple[Path, bytes]:
    """Replace one CAS object with a link whose bytes would still verify.

    Windows prefers a directory junction: it is a real reparse point and does
    not need symlink privilege.  Other platforms use a symlink.
    """
    object_path = history._object_path("p1", entry["kind"], entry["cas"])
    original = object_path.read_bytes()
    container = tmp_path / f"outside-{entry['cas'][:12]}"
    container.mkdir(exist_ok=True)
    sentinel = container / "sentinel.bin"
    sentinel.write_bytes(original)
    object_path.unlink()
    if os.name == "nt":
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", os.fspath(object_path),
             os.fspath(container)],
            check=False, capture_output=True)
        if created.returncode == 0:
            return sentinel, original
    try:
        os.symlink(sentinel, object_path)
    except (OSError, NotImplementedError):
        pytest.skip("no link/reparse creation is permitted in this environment")
    return sentinel, original


def test_restore_rejects_linked_cas_leaf_and_preserves_outside(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    store = store_module.ProjectVersionStore("p1")
    first = store.save(label="v1")
    (root / "film.html").write_bytes(_LIVE_FILM)
    store.save(label="v2")
    entry = _film_entry(first["version_id"])

    outside, original = _linked_cas_leaf(tmp_path, entry)
    try:
        with pytest.raises(history.HistoryError):
            store.restore(first["version_id"])
        # Rejected during preflight: no project byte changed, no outside read.
        assert (root / "film.html").read_bytes() == _LIVE_FILM
        assert outside.read_bytes() == original
        assert not list(
            (root / ".video-director/history/transactions").glob("*.json"))
    finally:
        _remove_leaf(history._object_path("p1", entry["kind"], entry["cas"]))


def test_verify_rejects_linked_cas_leaf(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    store = store_module.ProjectVersionStore("p1")
    saved = store.save()
    entry = _film_entry(saved["version_id"])

    outside, original = _linked_cas_leaf(tmp_path, entry)
    try:
        report = store.verify()
        assert any(problem["problem"] == "OBJECT_MISSING"
                   for problem in report["problems"])
        assert outside.read_bytes() == original
    finally:
        _remove_leaf(history._object_path("p1", entry["kind"], entry["cas"]))


def test_recover_rejects_linked_journal_cas_leaf(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    store = store_module.ProjectVersionStore("p1")
    saved = store.save()
    manifest = store.load(saved["version_id"])

    # The project file is deliberately different from the version being
    # re-applied, so a read-through-link write is observable.
    pre_restore = b"<html>pre-restore</html>"
    (root / "film.html").write_bytes(pre_restore)

    transaction_id = journal.new_transaction_id("restore")
    operations = []
    for entry in manifest["entries"]:
        destination = store._restore_destination(entry["ref"])
        before = destination.read_bytes()
        operations.append({
            "ref": entry["ref"],
            "kind": entry["kind"],
            "cas": entry["cas"],
            "after_sha": entry["sha256"],
            "before_sha": _sha(before),
            "before_exists": True,
            "before_backup": manifest_codec._backup_before_bytes(
                "p1", transaction_id, entry["ref"], before),
        })
    journal.begin("p1", transaction_id, version_id=saved["version_id"],
                  operations=operations)

    film_entry = next(entry for entry in manifest["entries"]
                      if entry["ref"] == "film.html")
    outside, original = _linked_cas_leaf(tmp_path, film_entry)
    try:
        report = store.recover_interrupted()
        assert [item["result"] for item in report["recovered"]] == ["ROLLED_BACK"]
        assert (root / "film.html").read_bytes() == pre_restore
        assert outside.read_bytes() == original
        assert not journal.list_pending("p1")
    finally:
        _remove_leaf(history._object_path("p1", film_entry["kind"],
                                          film_entry["cas"]))


def test_restore_journal_shape_unchanged_and_recovery_works(
        tmp_path, monkeypatch):
    """The restore journal keeps its original keys: SHA-256, never a length."""
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    store = store_module.ProjectVersionStore("p1")
    saved = store.save()
    saved_film = (root / "film.html").read_bytes()
    (root / "film.html").write_bytes(_LIVE_FILM)

    seen: dict = {}
    original_begin = journal.begin

    def capture(project_id, transaction_id, *, version_id, operations):
        path = original_begin(project_id, transaction_id,
                              version_id=version_id, operations=operations)
        seen["raw"] = json.loads(
            (root / ".video-director/history/transactions"
             / f"{transaction_id}.json").read_text(encoding="utf-8"))
        return path

    monkeypatch.setattr(journal, "begin", capture)
    report = store.restore(saved["version_id"])

    assert report["restore_status"] == "COMPLETE"
    assert (root / "film.html").read_bytes() == saved_film
    assert seen["raw"]["operations"]
    for operation in seen["raw"]["operations"]:
        assert "size_bytes" not in operation
        assert set(operation) == {
            "ref", "kind", "cas", "after_sha",
            "before_sha", "before_exists", "before_backup",
        }
    # A completed restore leaves no pending journal to recover.
    assert store.recover_interrupted()["recovered"] == []

