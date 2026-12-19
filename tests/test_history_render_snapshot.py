"""Historical render-dependency snapshot materializer.

Every byte must come from the saved version's own content-addressed store, the
closure must be walked with the runtime URL semantics, and every unsafe or
unreadable dependency must fail closed.  These tests use temp projects and temp
History fixtures only; no network, no user data.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import unquote

import pytest

from video_director import film_document as fd
from video_director import film_render
from video_director import film_resource_snapshot as resource_snapshot
from video_director import history_git_store as git_store
from video_director import history_manifest as manifest_codec
from video_director import history_read_service as read_service
from video_director import history_render_snapshot as snapshot_module
from video_director import project_history as history
from video_director import project_version_store as store_module

_FILM = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style></head>
<body>
<section id="scene" data-label="scene"><iframe id="scene-frame"
 src="scenes/a.html#t=0,1" at="0"
 style="left:0px;top:0px;width:160px;height:90px"></iframe></section>
<section id="clip-track" data-label="clip"><video id="clip"
 src="media/clip.mp4#t=0,1" at="0"
 style="left:0px;top:0px;width:160px;height:90px"></video></section>
<section id="audio-track" data-label="audio"><audio id="voice"
 src="audio/voice.wav#t=0,1" at="0"></audio></section>
</body></html>"""

_SCENE = b"""<!doctype html>
<html><head>
<link rel="stylesheet" href="../css/main.css">
<style>
@font-face{font-family:x;src:url("../fonts/body.woff2")}
.bg{background:url('../img/bg.png')}
</style></head>
<body style="background:url('../img/inline.png')">
<a href="missing-page.html">navigation is not a dependency</a>
<script src="../js/main.js"></script>
<script>var src = "../missing-script.png";</script>
<img id="photo" src="../img/photo.jpg" data-src="../a/icon.png">
<img id="same-name" src="../b/icon.png">
<img id="dedup" src="../img/photo.jpg">
<img id="srcset" srcset="../img/photo.jpg 1x, ../img/bg.png 2x">
<div id="image-set" style="background-image:image-set('../img/bg2.png' 1x)"></div>
<img id="space-name" src="../img/my%20photo.png">
<img id="remote" src="https://cdn.example.com/x.png">
<img id="inline-data" src="data:image/png;base64,AAAA">
</body></html>"""

_CSS = b"""@import url("nested/theme.css");
body{background:url("../img/bg2.png")}
@font-face{font-family:y;src:url('../fonts/body.woff2')}
"""

_NESTED_CSS = b"h1{background:url('../../img/deep.png')}\n"

_FILES = {
    "scenes/a.html": _SCENE,
    "css/main.css": _CSS,
    "css/nested/theme.css": _NESTED_CSS,
    "img/bg.png": b"bg-bytes",
    "img/bg2.png": b"bg2-bytes",
    "img/deep.png": b"deep-bytes",
    "img/inline.png": b"inline-bytes",
    "img/photo.jpg": b"photo-bytes",
    "img/my photo.png": b"space-bytes",
    "a/icon.png": b"icon-a",
    "b/icon.png": b"icon-b",
    "fonts/body.woff2": b"woff2-bytes",
    "js/main.js": b'import "./dep.js";\nexport const ready = true;\n',
    "js/dep.js": b"export const value = 1;\n",
    "media/clip.mp4": b"clip-bytes",
    "audio/voice.wav": b"wave-bytes",
}

_SEEDS = ["scenes/a.html#t=0,1", "media/clip.mp4#t=0,1", "audio/voice.wav#t=0,1"]

_EXPECTED_LOCAL = {
    "film.html",
    "scenes/a.html",
    "css/main.css",
    "css/nested/theme.css",
    "img/bg.png",
    "img/bg2.png",
    "img/deep.png",
    "img/inline.png",
    "img/photo.jpg",
    "img/my photo.png",
    "a/icon.png",
    "b/icon.png",
    "fonts/body.woff2",
    "js/main.js",
    "js/dep.js",
    "media/clip.mp4",
    "audio/voice.wav",
}


# ------------------------------------------------------------------- fixtures


def _storage(tmp_path, monkeypatch) -> Path:
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    return storage


def _write(root: Path, rel: str, data: bytes) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _make_project(pid: str, storage: Path, *, files=None,
                  film: str | None = None) -> Path:
    root = storage / pid
    root.mkdir(parents=True, exist_ok=True)
    _write(root, "film.html", (film or _FILM).encode("utf-8"))
    for rel, data in (_FILES if files is None else files).items():
        _write(root, rel, data)
    fd.parse_film((root / "film.html").read_text(encoding="utf-8"))
    return root


def _save(pid: str = "p1") -> dict:
    return store_module.ProjectVersionStore(pid).save()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fingerprint(root: Path) -> dict[str, tuple]:
    state: dict[str, tuple] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            state[rel] = ("link",)
        elif path.is_dir():
            state[rel] = ("dir",)
        elif path.is_file():
            data = path.read_bytes()
            state[rel] = ("file", len(data), _sha(data))
        else:
            state[rel] = ("other",)
    return state


def _entry(pid: str, version_id: str, ref: str) -> dict:
    manifest = read_service.read_manifest(pid, version_id)
    return next(entry for entry in manifest["entries"] if entry["ref"] == ref)


def _cas_path(pid: str, entry: dict) -> Path:
    root = history._project_root(pid)
    base = root / ".video-director/history/objects"
    if entry["kind"] == "media":
        base = base / "media"
    return base / entry["cas"]


def _run_root(tmp_path: Path) -> Path:
    root = tmp_path / "run-temp"
    root.mkdir()
    return root


def _leftovers(temp_root: Path) -> list[Path]:
    return sorted(path for path in temp_root.iterdir()
                  if path.name.startswith("history-render-snapshot-"))


def _assert_surface_path_free(error, *paths: str, extra: str = "") -> None:
    """The public exception and captured logs must not carry a raw path."""
    surfaces = (str(error), repr(error), str(error.ref or ""), extra)
    for text in surfaces:
        for path in paths:
            assert str(path) not in text


def _forge_version(project, *, film_revision: str | None = None,
                   film_sha256: str | None = None) -> str:
    """Re-pin the same tree with a forged film provenance in the manifest."""
    version_id = project["version_id"]
    root = history._project_root("p1")
    git_dir = root / ".video-director/history/git"
    manifest = read_service.read_manifest("p1", version_id)
    tree_id = manifest_codec._require_tree(git_dir, root, version_id)
    payload = {
        "parent": None,
        "parents": [],
        "film_revision": (manifest["film_revision"]
                          if film_revision is None else film_revision),
        "film_sha256": (manifest.get("film_sha256")
                        if film_sha256 is None else film_sha256),
        "label": None,
        "created_ns": 0,
        "entries": [
            {key: entry[key]
             for key in ("ref", "kind", "sha256", "size_bytes", "cas")}
            for entry in manifest["entries"]
        ],
        "total_bytes": manifest.get("total_bytes"),
        "closure_status": manifest.get("closure_status"),
    }
    message = manifest_codec._message_from_manifest(payload)
    forged = git_store.commit_tree(
        git_dir, root, tree_id, message=message, parents=[])
    git_store.update_ref(
        git_dir, root, f"{history.VERSION_REF_PREFIX}/{forged}", forged)
    return forged


def _forge_version_without_film(project) -> str:
    """Re-pin the version with film.html removed from tree and manifest.

    ``read_manifest`` accepts this forged version (tree and manifest still
    agree); only the snapshot's own render-root guard can reject it.
    """
    version_id = project["version_id"]
    root = history._project_root("p1")
    git_dir = root / ".video-director/history/git"
    manifest = read_service.read_manifest("p1", version_id)
    tree_id = manifest_codec._require_tree(git_dir, root, version_id)
    listing = subprocess.run(
        ["git", "--git-dir", os.fspath(git_dir), "ls-tree", tree_id],
        capture_output=True, check=True,
    ).stdout.decode("utf-8").splitlines()
    kept = [line for line in listing if not line.endswith("\tfilm.html")]
    assert len(kept) == len(listing) - 1
    # Binary stdin: text-mode newline translation would turn ``\n`` into
    # ``\r\n`` and git mktree keeps the CR as part of the entry name.
    tree_without_film = subprocess.run(
        ["git", "--git-dir", os.fspath(git_dir), "mktree"],
        input=("\n".join(kept) + "\n").encode("utf-8"),
        capture_output=True, check=True,
    ).stdout.decode("utf-8").strip()
    payload = {
        "parent": None,
        "parents": [],
        "film_revision": manifest["film_revision"],
        "film_sha256": manifest.get("film_sha256"),
        "label": None,
        "created_ns": 0,
        "entries": [
            {key: entry[key]
             for key in ("ref", "kind", "sha256", "size_bytes", "cas")}
            for entry in manifest["entries"]
            if entry["ref"] != "film.html"
        ],
        "total_bytes": manifest.get("total_bytes"),
        "closure_status": manifest.get("closure_status"),
    }
    message = manifest_codec._message_from_manifest(payload)
    forged = git_store.commit_tree(
        git_dir, root, tree_without_film, message=message, parents=[])
    git_store.update_ref(
        git_dir, root, f"{history.VERSION_REF_PREFIX}/{forged}", forged)
    return forged


@pytest.fixture()
def project(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    saved = _save("p1")
    return {"root": root, "storage": storage, "saved": saved,
            "version_id": saved["version_id"], "run_root": _run_root(tmp_path)}


# ------------------------------------------------------------ closure success


def test_materializes_historical_closure_with_exact_bytes(project):
    version_id = project["version_id"]
    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", version_id, _SEEDS, project["run_root"])

    try:
        assert snapshot.root is not None
        report = snapshot.report()
        assert report["version_id"] == version_id
        assert report["resource_count"] == len(_EXPECTED_LOCAL)
        assert {item["src"] for item in report["resources"]} == _EXPECTED_LOCAL
        # The full saved manifest is materialized, not just discoverable refs.
        manifest_refs = {
            entry["ref"] for entry in
            read_service.read_manifest("p1", version_id)["entries"]}
        assert {item["src"] for item in report["resources"]} == manifest_refs
        expected_bytes = sum(
            entry["size_bytes"]
            for entry in read_service.read_manifest("p1", version_id)["entries"])
        assert report["bytes"] == expected_bytes
        assert snapshot.path_for("js/dep.js").read_bytes() == _FILES["js/dep.js"]

        # Same basename in different directories never collides.
        assert snapshot.path_for("a/icon.png").read_bytes() == b"icon-a"
        assert snapshot.path_for("b/icon.png").read_bytes() == b"icon-b"
        # The renderer's #t= fragment is normalized away.
        assert snapshot.path_for("scenes/a.html#t=0,1") == snapshot.path_for("scenes/a.html")
        assert snapshot.path_for("missing/none.png") is None
        # Renderer/handler ref spellings all fold to the same materialized key.
        photo = snapshot.path_for("img/photo.jpg")
        assert snapshot.path_for("img/photo.jpg?v=2#t=0,1") == photo
        assert snapshot.path_for("img%2Fphoto.jpg") == photo
        assert snapshot.path_for("/img/photo.jpg") == photo
        assert snapshot.path_for("./img/photo.jpg") == photo
        assert snapshot.path_for("scenes/../img/photo.jpg") == photo
        assert snapshot.path_for("img/my%20photo.png") == snapshot.path_for(
            "img/my photo.png")
        # A literal '#' inside a file name is a fragment to the renderer too.
        assert snapshot.path_for("img/photo.jpg#t=0,1") == photo

        # QC/report shape mirrors SceneResourceSnapshot.report().
        for alias in ("bytes", "bytes_copied"):
            assert report[alias] == expected_bytes
        assert isinstance(report["copy_elapsed_ms"], float)
        assert isinstance(report["snapshot_elapsed_ms"], float)
        assert json.loads(json.dumps(report, allow_nan=False)) == report

        for item in report["resources"]:
            ref = item["src"]
            historical = read_service.read_version_file("p1", version_id, ref)
            materialized = snapshot.path_for(ref).read_bytes()
            assert materialized == historical["data"]
            assert len(materialized) == item["size_bytes"]
            assert _sha(materialized) == item["sha256"]
        snapshot.validate_sources()

        assert report["external"]
        external_refs = {item["ref"] for item in report["external"]}
        assert "https://cdn.example.com/x.png" in external_refs
        assert "data:image/png;base64,AAAA" in external_refs
        # No absolute user project path leaks into the report.
        assert str(project["root"]) not in json.dumps(report)
    finally:
        snapshot.cleanup()


def test_live_workspace_changes_do_not_change_historical_bytes(project):
    version_id = project["version_id"]
    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", version_id, ["scenes/a.html"], project["run_root"])
    try:
        (project["root"] / "scenes/a.html").write_bytes(b"<html>live-edit</html>")
        (project["root"] / "img/photo.jpg").unlink()
        assert snapshot.path_for("scenes/a.html").read_bytes() == _SCENE
        assert snapshot.path_for("img/photo.jpg").read_bytes() == b"photo-bytes"
        snapshot.validate_sources()
    finally:
        snapshot.cleanup()


def test_project_directory_is_byte_for_byte_unchanged(project):
    before = _fingerprint(project["root"])
    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], _SEEDS, project["run_root"])
    snapshot.validate_sources()
    snapshot.report()
    snapshot.cleanup()
    assert _fingerprint(project["root"]) == before


# ---------------------------------------------------------------- fail closed


def test_unrecorded_initial_source_fails_closed(project):
    _write(project["root"], "live-only.png", b"new-live-bytes")
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], ["live-only.png"], project["run_root"])
    assert info.value.code == "UNRECORDED_REFERENCE"
    assert _leftovers(project["run_root"]) == []


def test_missing_dependency_at_save_time_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    scene = _SCENE.replace(b'img/photo.jpg', b'img/absent.png', 1)
    files = dict(_FILES)
    files["scenes/a.html"] = scene
    files.pop("img/photo.jpg")
    _make_project("p1", storage, files=files)
    saved = _save("p1")
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", saved["version_id"], ["scenes/a.html"], _run_root(tmp_path))
    assert info.value.code == "UNRECORDED_REFERENCE"


def test_missing_cas_object_fails_closed(project):
    entry = _entry("p1", project["version_id"], "img/photo.jpg")
    _cas_path("p1", entry).unlink()
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS, project["run_root"])
    assert info.value.code == "MISSING_OBJECT"
    assert _leftovers(project["run_root"]) == []


def test_wrong_sha_fails_closed(project):
    entry = _entry("p1", project["version_id"], "img/photo.jpg")
    path = _cas_path("p1", entry)
    path.write_bytes(b"photo-BYTES")  # same length, different content
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS, project["run_root"])
    assert info.value.code == "CORRUPT_OBJECT"


def test_wrong_size_fails_closed(project):
    entry = _entry("p1", project["version_id"], "img/photo.jpg")
    _cas_path("p1", entry).write_bytes(b"short")
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS, project["run_root"])
    assert info.value.code == "CORRUPT_OBJECT"


def _can_symlink(tmp_path: Path) -> bool:
    target = tmp_path / "symlink-probe-target"
    target.mkdir()
    link = tmp_path / "symlink-probe-link"
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        return False
    try:
        os.unlink(link)
    except OSError:
        # Windows directory junctions may require rmdir; POSIX symlinks never do.
        os.rmdir(link)
    return True


def test_symlinked_cas_object_fails_closed(project, tmp_path):
    entry = _entry("p1", project["version_id"], "img/photo.jpg")
    path = _cas_path("p1", entry)
    real_target = tmp_path / "real-object"
    real_target.write_bytes(b"photo-bytes")
    path.unlink()
    try:
        os.symlink(real_target, path)
    except (OSError, NotImplementedError):
        pytest.skip("symlink privilege unavailable on this host")
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS, project["run_root"])
    assert info.value.code == "UNSAFE_LINK"


def test_junction_cas_object_fails_closed(project, tmp_path):
    if os.name != "nt":
        pytest.skip("Windows junction evidence only")
    entry = _entry("p1", project["version_id"], "img/photo.jpg")
    path = _cas_path("p1", entry)
    target = tmp_path / "junction-target"
    target.mkdir()
    path.unlink()
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", os.fspath(path), os.fspath(target)],
        capture_output=True, text=True, check=False)
    if result.returncode != 0:
        pytest.skip(f"junction privilege unavailable: {result.stderr.strip()}")
    try:
        with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
            snapshot_module.build_history_render_snapshot(
                "p1", project["version_id"], _SEEDS, project["run_root"])
        assert info.value.code == "UNSAFE_LINK"
    finally:
        try:
            os.rmdir(path)
        except OSError:
            pass


@pytest.mark.parametrize("reference,code", [
    ("../../outside.png", "UNSAFE_REFERENCE"),
    ("/../../etc/passwd", "UNSAFE_REFERENCE"),
    ("C:/Windows/win.ini", "UNSAFE_REFERENCE"),
    ("//server/share/x.png", "UNSAFE_REFERENCE"),
    ("\\\\server\\share\\x.png", "UNSAFE_REFERENCE"),
    ("img\\photo.jpg", "UNSAFE_REFERENCE"),
    ("file:///etc/passwd", "UNSAFE_REFERENCE"),
    ("/etc/passwd", "UNRECORDED_REFERENCE"),
])
def test_unsafe_dependency_fails_closed(tmp_path, monkeypatch, reference, code):
    storage = _storage(tmp_path, monkeypatch)
    files = dict(_FILES)
    files["scenes/a.html"] = _SCENE.replace(
        b"</body>", f'<img src="{reference}"></body>'.encode())
    _make_project("p1", storage, files=files)
    saved = _save("p1")
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", saved["version_id"], ["scenes/a.html"], _run_root(tmp_path))
    assert info.value.code == code


def _assert_reference_not_echoed(error, reference: str) -> None:
    surfaces = (str(error), repr(error), str(error.ref or ""),
                str(error.discovered_from or ""))
    for text in surfaces:
        assert reference not in text
        assert unquote(reference) not in text


@pytest.mark.parametrize("reference", [
    # Absolute POSIX, Windows drive, UNC, backslash, file URL local forms.
    "/etc/passwd",
    "C:/Windows/win.ini",
    r"C:\Windows\win.ini",
    "//server/share/x.png",
    r"\\server\share\x.png",
    "file:///etc/passwd",
    # Percent-encoded forms: only unsafe after unquoting.
    "C%3A/Users/secret/file.png",
    "file%3A///etc/passwd",
    "%2F%2Fserver%2Fshare%2Fx.png",
    "img%5Cphoto.jpg",
])
def test_unsafe_initial_source_is_never_echoed(project, reference):
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], [reference], project["run_root"])
    error = info.value
    assert error.code in {"UNSAFE_REFERENCE", "UNRECORDED_REFERENCE"}
    _assert_reference_not_echoed(error, reference)
    assert str(project["root"]) not in str(error)
    assert str(project["root"]) not in repr(error)
    if error.code == "UNSAFE_REFERENCE":
        assert error.ref is None
    assert _leftovers(project["run_root"]) == []


@pytest.mark.parametrize("reference", [
    "C%3A/Users/secret/file.png",
    "file%3A///etc/passwd",
    "%2F%2Fserver%2Fshare%2Fx.png",
    "img%5Cphoto.jpg",
])
def test_percent_encoded_dependency_is_never_echoed(tmp_path, monkeypatch, reference):
    storage = _storage(tmp_path, monkeypatch)
    files = dict(_FILES)
    files["scenes/a.html"] = _SCENE.replace(
        b"</body>", f'<img src="{reference}"></body>'.encode())
    _make_project("p1", storage, files=files)
    saved = _save("p1")
    run_root = _run_root(tmp_path)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", saved["version_id"], ["scenes/a.html"], run_root)
    error = info.value
    assert error.code == "UNSAFE_REFERENCE"
    assert error.ref is None
    _assert_reference_not_echoed(error, reference)
    assert _leftovers(run_root) == []


@pytest.mark.parametrize("kind", ["html", "css"])
def test_invalid_utf8_fails_closed(tmp_path, monkeypatch, kind):
    storage = _storage(tmp_path, monkeypatch)
    files = dict(_FILES)
    if kind == "html":
        files["scenes/a.html"] = b"<html><body>\xff\xfe\x00</body></html>"
    else:
        files["css/main.css"] = b"body{background:url(\xff\xfe\x00)}"
    _make_project("p1", storage, files=files)
    saved = _save("p1")
    run_root = _run_root(tmp_path)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", saved["version_id"], ["scenes/a.html"], run_root)
    assert info.value.code == "INVALID_UTF8"
    assert _leftovers(run_root) == []


def test_dependency_cycle_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    files = dict(_FILES)
    files["scenes/a.html"] = (
        b'<html><body><iframe src="b.html"></iframe></body></html>')
    files["scenes/b.html"] = (
        b'<html><body><iframe src="a.html"></iframe></body></html>')
    _make_project("p1", storage, files=files)
    saved = _save("p1")
    run_root = _run_root(tmp_path)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", saved["version_id"], ["scenes/a.html"], run_root)
    assert info.value.code == "DEPENDENCY_CYCLE"
    assert _leftovers(run_root) == []


def test_css_import_cycle_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    files = dict(_FILES)
    files["scenes/a.html"] = (
        b'<html><head><link rel="stylesheet" href="../css/a.css"></head>'
        b"<body></body></html>")
    files["css/a.css"] = b'@import url("b.css");\n'
    files["css/b.css"] = b'@import url("a.css");\n'
    _make_project("p1", storage, files=files)
    saved = _save("p1")
    run_root = _run_root(tmp_path)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", saved["version_id"], ["scenes/a.html"], run_root)
    assert info.value.code == "DEPENDENCY_CYCLE"
    assert _leftovers(run_root) == []


# ------------------------------------------------------------------- cleanup


def test_cleanup_is_idempotent_and_isolated(project, tmp_path):
    first = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], ["scenes/a.html"], project["run_root"])
    second = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], ["media/clip.mp4"], project["run_root"])
    unrelated = project["run_root"] / "unrelated"
    unrelated.mkdir()
    first_root = first.root
    second_root = second.root
    first.cleanup()
    first.cleanup()
    assert first_root is not None and not first_root.exists()
    assert unrelated.is_dir()
    second.validate_sources()
    assert second_root is not None and second_root.is_dir()
    second.cleanup()
    assert not second_root.exists()
    assert unrelated.is_dir()


def test_build_exception_removes_partial_temp(project):
    entry = _entry("p1", project["version_id"], "img/photo.jpg")
    _cas_path("p1", entry).unlink()
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError):
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS, project["run_root"])
    assert _leftovers(project["run_root"]) == []


def test_mid_write_failure_removes_partial_temp(project, monkeypatch):
    calls = {"count": 0}
    real_write = snapshot_module._write_exclusive

    def failing_write(destination, data):
        calls["count"] += 1
        if calls["count"] == 2:
            with destination.open("xb") as stream:
                stream.write(data[:1])
                stream.flush()
            raise OSError("simulated disk full")
        real_write(destination, data)

    monkeypatch.setattr(snapshot_module, "_write_exclusive", failing_write)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS, project["run_root"])
    assert info.value.code == "WRITE_FAILED"
    assert _leftovers(project["run_root"]) == []


def test_context_manager_cleans_up(project):
    with snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS, project["run_root"]) as snapshot:
        root = snapshot.root
        assert root is not None and root.is_dir()
    assert root is not None and not root.exists()


def test_validate_sources_detects_materialized_tampering(project):
    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], ["media/clip.mp4"], project["run_root"])
    try:
        path = snapshot.path_for("media/clip.mp4")
        path.write_bytes(b"tampered!!")
        with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
            snapshot.validate_sources()
        assert info.value.code == "SNAPSHOT_CORRUPT"
    finally:
        snapshot.cleanup()


# ------------------------------------------------------------- temp root safety


def test_repo_internal_temp_root_is_rejected(project):
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS,
            snapshot_module._REPO_ROOT / "tests")
    assert info.value.code == "UNSAFE_TEMP_ROOT"


def test_symlinked_temp_root_is_rejected(project, tmp_path):
    if not _can_symlink(tmp_path):
        pytest.skip("symlink privilege unavailable on this host")
    # The project fixture already owns tmp_path/run-temp; use a distinct target.
    real = tmp_path / "run-temp-link-target"
    real.mkdir()
    link = tmp_path / "run-temp-link"
    os.symlink(real, link, target_is_directory=True)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS, link)
    assert info.value.code == "UNSAFE_TEMP_ROOT"


def test_junction_temp_root_is_rejected(project, tmp_path):
    if os.name != "nt":
        pytest.skip("Windows junction evidence only")
    real = tmp_path / "run-temp-junction-target"
    real.mkdir()
    link = tmp_path / "run-temp-junction"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", os.fspath(link), os.fspath(real)],
        capture_output=True, text=True, check=False)
    if result.returncode != 0:
        pytest.skip(f"junction privilege unavailable: {result.stderr.strip()}")
    try:
        with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
            snapshot_module.build_history_render_snapshot(
                "p1", project["version_id"], _SEEDS, link)
        assert info.value.code == "UNSAFE_TEMP_ROOT"
        assert _leftovers(real) == []
    finally:
        try:
            os.rmdir(link)
        except OSError:
            pass


def test_temp_directory_is_removed_when_root_verification_fails(project, monkeypatch):
    real_is_linked = snapshot_module._is_linked
    calls = {"count": 0}

    def linked_on_create_only(metadata):
        calls["count"] += 1
        # 1st call validates the supplied temp_root; the 2nd verifies the
        # freshly created snapshot directory. Cleanup must see the real check.
        return calls["count"] == 2 or real_is_linked(metadata)

    monkeypatch.setattr(snapshot_module, "_is_linked", linked_on_create_only)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS, project["run_root"])
    assert info.value.code == "UNSAFE_TEMP_ROOT"
    assert _leftovers(project["run_root"]) == []


def test_invalid_inputs_fail_closed(project):
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError):
        snapshot_module.build_history_render_snapshot(
            "p1", "not-a-sha", _SEEDS, project["run_root"])
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError):
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], b"scenes/a.html", project["run_root"])
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError):
        snapshot_module.build_history_render_snapshot(
            "../p1", project["version_id"], _SEEDS, project["run_root"])


def test_dependency_read_error_does_not_leak_absolute_path(project, monkeypatch):
    secret = r"C:\secret-storage\p1\.video-director\history\objects\ab\cd"

    def failing_read(project_id, manifest, ref):
        raise read_service.HistoryReadError(
            f"history object is unreadable: {ref}: PermissionError: {secret}")

    monkeypatch.setattr(snapshot_module.read_service, "_read_version_file",
                        failing_read)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], ["media/clip.mp4"], project["run_root"])
    assert secret not in str(info.value)
    assert str(project["root"]) not in str(info.value)
    assert info.value.code == "READ_FAILED"
    assert _leftovers(project["run_root"]) == []


def test_manifest_read_error_does_not_leak_absolute_path(project, monkeypatch):
    secret = r"C:\secret-storage\p1\.video-director\history\git"

    def failing_manifest(project_id, version_id):
        raise read_service.HistoryReadError(
            f"history manifest is unreadable: PermissionError: {secret}")

    monkeypatch.setattr(snapshot_module.read_service, "read_manifest",
                        failing_manifest)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS, project["run_root"])
    assert secret not in str(info.value)
    assert info.value.code == "VERSION_UNREADABLE"
    assert _leftovers(project["run_root"]) == []


def test_uninitialized_project_creates_no_history_and_no_temp(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    sentinel = root / ".git"
    sentinel.mkdir()
    (sentinel / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    before = _fingerprint(root)
    run_root = _run_root(tmp_path)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", "a" * 40, ["film.html"], run_root)
    assert info.value.code == "VERSION_UNREADABLE"
    assert not (root / ".video-director").exists()
    assert _fingerprint(root) == before
    assert _leftovers(run_root) == []


def test_run_temp_environment_restricts_temp_root(project, tmp_path, monkeypatch):
    monkeypatch.setenv("VIDEO_DIRECTOR_RUN_TEMP", str(project["run_root"]))
    outside = tmp_path / "outside-run-temp"
    outside.mkdir()
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS, outside)
    assert info.value.code == "UNSAFE_TEMP_ROOT"

    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], ["media/clip.mp4"], project["run_root"])
    try:
        snapshot.validate_sources()
    finally:
        snapshot.cleanup()


def test_one_manifest_load_materializes_every_entry(project, monkeypatch):
    real_manifest = read_service.read_manifest
    real_read = read_service._read_version_file
    counts = {"manifest": 0, "reads": 0}

    def counting_manifest(project_id, version_id):
        counts["manifest"] += 1
        return real_manifest(project_id, version_id)

    def counting_read(project_id, manifest, ref):
        counts["reads"] += 1
        return real_read(project_id, manifest, ref)

    monkeypatch.setattr(snapshot_module.read_service, "read_manifest",
                        counting_manifest)
    monkeypatch.setattr(snapshot_module.read_service, "_read_version_file",
                        counting_read)
    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], _SEEDS, project["run_root"])
    try:
        assert counts["manifest"] == 1
        assert counts["reads"] == snapshot.report()["resource_count"]
        assert counts["reads"] == len(_EXPECTED_LOCAL)
    finally:
        snapshot.cleanup()


def test_tag_aware_html_discovery_ignores_navigation_and_scripts():
    text = (
        '<a href="missing-nav.html">navigation</a>'
        '<script>var src = "../missing-script.png";</script>'
        '<img src="a.png" srcset="b.png 1x, c.png 2x">'
        '<div style="background-image:image-set(\'d.png\' 1x)"></div>'
        '<link rel="stylesheet" href="e.css">'
        '<video><source src="f.mp4"></video>'
    )
    discovered = set()
    for value in snapshot_module._page_references("scenes/a.html", text):
        reference = snapshot_module._apply_reference_policy(
            value, "scenes/a.html", "p1")
        if reference and reference[0] == "local":
            discovered.add(reference[1])
    assert discovered == {
        "scenes/a.png", "scenes/b.png", "scenes/c.png", "scenes/d.png",
        "scenes/e.css", "scenes/f.mp4"}


def test_srcset_and_image_set_targets_are_materialized_and_served(project):
    """Saved srcset/image-set candidates are real dependencies, not just text."""
    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], _SEEDS, project["run_root"])
    try:
        # <img srcset="../img/photo.jpg 1x, ../img/bg.png 2x">
        assert snapshot.path_for("img/photo.jpg").read_bytes() == b"photo-bytes"
        assert snapshot.path_for("img/bg.png").read_bytes() == b"bg-bytes"
        # style="background-image:image-set('../img/bg2.png' 1x)"
        assert snapshot.path_for("img/bg2.png").read_bytes() == b"bg2-bytes"
        snapshot.validate_sources()
    finally:
        snapshot.cleanup()


def test_navigation_and_script_text_are_not_dependencies(project):
    """<a href> and script source text are not render dependencies."""
    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], _SEEDS, project["run_root"])
    try:
        # The fixture references these only from <a href> and script text; the
        # version never recorded them, so a build that treated them as
        # dependencies would fail with UNRECORDED_REFERENCE.
        assert snapshot.path_for("missing-page.html") is None
        assert snapshot.path_for("missing-script.png") is None
        values = snapshot_module._page_references(
            "scenes/a.html", _SCENE.decode("utf-8"))
        assert all("missing-page" not in value for value in values)
        assert all("missing-script" not in value for value in values)
    finally:
        snapshot.cleanup()


def test_base_href_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    files = dict(_FILES)
    files["scenes/a.html"] = _SCENE.replace(
        b"</head>", b'<base href="./"></head>')
    _make_project("p1", storage, files=files)
    saved = _save("p1")
    run_root = _run_root(tmp_path)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", saved["version_id"], ["scenes/a.html"], run_root)
    assert info.value.code == "UNSUPPORTED_BASE"
    assert _leftovers(run_root) == []


def test_temp_root_inside_project_or_history_is_rejected(project):
    history_root = project["root"] / ".video-director" / "history"
    for bad in (project["root"], history_root, history_root / "git"):
        with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
            snapshot_module.build_history_render_snapshot(
                "p1", project["version_id"], _SEEDS, bad)
        assert info.value.code == "UNSAFE_TEMP_ROOT"


def test_missing_temp_root_does_not_leak_absolute_path(project, tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger=snapshot_module.__name__)
    missing = tmp_path / "absent-temp-root"
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS, missing)
    error = info.value
    assert error.code == "UNSAFE_TEMP_ROOT"
    assert isinstance(error.__cause__, OSError)
    _assert_surface_path_free(error, missing, project["run_root"], extra=caplog.text)


def test_temp_directory_create_failure_does_not_leak_absolute_path(
        project, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=snapshot_module.__name__)

    def failing_mkdtemp(*args, **kwargs):
        raise PermissionError(13, "Permission denied", str(project["run_root"]))

    monkeypatch.setattr(snapshot_module.tempfile, "mkdtemp", failing_mkdtemp)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS, project["run_root"])
    error = info.value
    assert error.code == "TEMP_CREATE_FAILED"
    assert isinstance(error.__cause__, OSError)
    _assert_surface_path_free(error, project["run_root"], extra=caplog.text)


def test_cleanup_failure_does_not_leak_absolute_path(project, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=snapshot_module.__name__)
    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], ["media/clip.mp4"], project["run_root"])
    root = snapshot.root
    assert root is not None

    def failing_rmtree(path, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(snapshot_module.shutil, "rmtree", failing_rmtree)
    try:
        with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
            snapshot.cleanup()
        error = info.value
        assert error.code == "CLEANUP_FAILED"
        assert isinstance(error.__cause__, OSError)
        _assert_surface_path_free(error, root, project["run_root"], extra=caplog.text)
    finally:
        monkeypatch.undo()
        snapshot.cleanup()


def test_write_failure_does_not_leak_absolute_path(project, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=snapshot_module.__name__)

    def failing_write(destination, data):
        raise PermissionError(13, "Permission denied", str(destination))

    monkeypatch.setattr(snapshot_module, "_write_exclusive", failing_write)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS, project["run_root"])
    error = info.value
    assert error.code == "WRITE_FAILED"
    assert "cannot write snapshot object" in str(error)
    assert isinstance(error.__cause__, OSError)
    _assert_surface_path_free(error, project["run_root"], extra=caplog.text)
    assert _leftovers(project["run_root"]) == []


def test_verify_failure_does_not_leak_absolute_path(project, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=snapshot_module.__name__)
    real_write = snapshot_module._write_exclusive
    calls = {"count": 0}

    def skip_first_write(destination, data):
        calls["count"] += 1
        if calls["count"] == 1:
            return  # leave the object missing so verification raises OSError
        real_write(destination, data)

    monkeypatch.setattr(snapshot_module, "_write_exclusive", skip_first_write)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS, project["run_root"])
    error = info.value
    assert error.code == "WRITE_FAILED"
    assert "cannot verify snapshot object" in str(error)
    assert isinstance(error.__cause__, OSError)
    _assert_surface_path_free(error, project["run_root"], extra=caplog.text)
    assert _leftovers(project["run_root"]) == []


def test_exit_cleanup_warning_does_not_leak_absolute_path(project, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=snapshot_module.__name__)
    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], ["media/clip.mp4"], project["run_root"])
    root = snapshot.root
    real_cleanup = snapshot.cleanup

    def failing_cleanup():
        raise snapshot_module.HistoryRenderSnapshotError(
            "CLEANUP_FAILED", "snapshot cleanup failed")

    monkeypatch.setattr(snapshot, "cleanup", failing_cleanup)
    try:
        with pytest.raises(ValueError, match="body failure"), snapshot:
            raise ValueError("body failure")
    finally:
        real_cleanup()
    assert "CLEANUP_FAILED" in caplog.text
    assert str(root) not in caplog.text
    assert str(project["run_root"]) not in caplog.text


def test_build_failure_cleanup_warning_does_not_leak_absolute_path(
        project, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=snapshot_module.__name__)
    entry = _entry("p1", project["version_id"], "img/photo.jpg")
    _cas_path("p1", entry).unlink()

    def failing_rmtree(path, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(snapshot_module.shutil, "rmtree", failing_rmtree)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], _SEEDS, project["run_root"])
    error = info.value
    assert error.code == "MISSING_OBJECT"
    assert "CLEANUP_FAILED" in caplog.text
    _assert_surface_path_free(error, project["run_root"], extra=caplog.text)


def test_exit_does_not_mask_body_exception(project, monkeypatch):
    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], ["media/clip.mp4"], project["run_root"])
    real_cleanup = snapshot.cleanup

    def failing_cleanup():
        raise snapshot_module.HistoryRenderSnapshotError(
            "CLEANUP_FAILED", "simulated cleanup failure")

    monkeypatch.setattr(snapshot, "cleanup", failing_cleanup)
    try:
        with pytest.raises(ValueError, match="body failure"), snapshot:
            raise ValueError("body failure")
    finally:
        real_cleanup()


# ------------------------------------------------------- renderer compatibility

def test_error_is_the_resource_snapshot_error_the_renderer_catches(project):
    assert issubclass(
        snapshot_module.HistoryRenderSnapshotError,
        resource_snapshot.ResourceSnapshotError)
    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], ["media/clip.mp4"], project["run_root"])
    try:
        snapshot.path_for("media/clip.mp4").write_bytes(b"tampered!!")
        with pytest.raises(resource_snapshot.ResourceSnapshotError):
            snapshot.validate_sources()
    finally:
        snapshot.cleanup()


def test_render_http_handler_serves_materialized_snapshot(project):
    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], ["film.html", *_SEEDS],
        project["run_root"])
    server = film_render._RenderHTTPServer(("127.0.0.1", 0), "p1", snapshot)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(
                f"{base}/media?project_id=p1&src=img%2Fphoto.jpg") as response:
            assert response.status == 200
            assert response.read() == b"photo-bytes"

        for html_ref, rewritten in (("scenes%2Fa.html", b"src=css%2Fmain.css"),
                                    ("film.html", b"src=scenes%2Fa.html")):
            with urllib.request.urlopen(
                    f"{base}/media?project_id=p1&src={html_ref}") as response:
                body = response.read()
                assert response.status == 200
                assert b"__videoDirectorSceneBridge" in body
                assert rewritten in body

        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(
                f"{base}/media?project_id=p1&src=live-only.png")
        assert error.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
        snapshot.cleanup()


# ---------------------------------------------------------- film.html provenance


def test_wrong_film_revision_fails_closed(project):
    forged = _forge_version(project, film_revision="0" * 16)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", forged, ["film.html"], project["run_root"])
    assert info.value.code == "FILM_PROVENANCE"


def test_wrong_film_sha256_fails_closed(project):
    forged = _forge_version(project, film_sha256="0" * 64)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", forged, ["film.html"], project["run_root"])
    assert info.value.code == "FILM_PROVENANCE"


def test_genuine_film_html_materializes_with_provenance(project):
    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], ["film.html"], project["run_root"])
    try:
        historical = read_service.read_version_file(
            "p1", project["version_id"], "film.html")
        assert snapshot.path_for("film.html").read_bytes() == historical["data"]
        snapshot.validate_sources()
    finally:
        snapshot.cleanup()


def test_film_html_is_auto_seeded_even_when_not_requested(project):
    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], ["media/clip.mp4"], project["run_root"])
    try:
        assert snapshot.path_for("film.html") is not None
    finally:
        snapshot.cleanup()

    forged = _forge_version(project, film_revision="0" * 16)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", forged, ["media/clip.mp4"], project["run_root"])
    assert info.value.code == "FILM_PROVENANCE"


def test_version_without_film_html_fails_closed(project):
    forged = _forge_version_without_film(project)
    # The read-only service accepts the forged version; the snapshot must not.
    accepted = read_service.read_manifest("p1", forged)
    assert "film.html" not in {entry["ref"] for entry in accepted["entries"]}
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", forged, ["media/clip.mp4"], project["run_root"])
    assert info.value.code == "CORRUPT_MANIFEST"
    assert _leftovers(project["run_root"]) == []


# ------------------------------------------------------- Batch III: read-only init + Asset ID CAS


def _install_asset_contract(monkeypatch, project, data: bytes,
                            *, asset_id: str = "lib-clip",
                            entry_overrides: dict | None = None):
    """Add one B2 asset_id manifest entry and a formal CAS-reader stub.

    B1/B2 are not merged into this branch yet, so the test injects the formal
    B2 contract at its public interfaces only: the manifest entry shape and
    ``ProjectVersionStore.read_asset_bytes(version_id, asset_id)``.
    """
    from video_director.project_version_store import ProjectVersionStore

    real_manifest = read_service.read_manifest
    version_id = project["version_id"]
    digest = _sha(data)
    ref = f"asset-id/{asset_id}"
    entry = {
        "ref": ref,
        "entry_type": "asset_id",
        "asset_id": asset_id,
        "asset_type": "video",
        "storage_scope": "asset_library",
        "kind": "object",
        "sha256": digest,
        "size_bytes": len(data),
        "cas": digest,
        "source": "closure",
    }
    if entry_overrides:
        entry.update(entry_overrides)

    def fake_manifest(project_id, requested_version):
        manifest = real_manifest(project_id, requested_version)
        if project_id == "p1" and requested_version == version_id:
            manifest = dict(manifest)
            manifest["entries"] = list(manifest.get("entries") or []) + [dict(entry)]
        return manifest

    monkeypatch.setattr(snapshot_module.read_service, "read_manifest", fake_manifest)
    calls: list[tuple[str, str, str]] = []

    def fake_read_asset_bytes(self, requested_version, requested_asset):
        calls.append((self.project_id, requested_version, requested_asset))
        return data

    monkeypatch.setattr(ProjectVersionStore, "read_asset_bytes",
                        fake_read_asset_bytes, raising=False)
    return entry, calls, ref


def test_constructor_missing_storage_root_creates_nothing(tmp_path):
    # Run in a fresh process so full-suite ambient fixture state cannot alter
    # the real environment-configured storage-root path or create it.
    storage = tmp_path / "probe" / "storage"
    run_root = tmp_path / "probe" / "run-temp"
    run_root.mkdir(parents=True)
    script = r"""
import os
from pathlib import Path
from video_director import history_render_snapshot as snapshot_module

storage = Path(os.environ["VIDEO_DIRECTOR_STORAGE_ROOT"])
run_root = Path(os.environ["VD_RUN_ROOT"])
if storage.exists():
    raise SystemExit(10)
try:
    snapshot_module.HistoryRenderSnapshot("p1", "a" * 40, run_root)
except snapshot_module.HistoryRenderSnapshotError as error:
    if error.code != "VERSION_UNREADABLE":
        raise SystemExit(11)
else:
    raise SystemExit(12)
if storage.exists() or (storage / "p1").exists():
    raise SystemExit(13)
try:
    snapshot_module.build_history_render_snapshot(
        "p1", "a" * 40, ["film.html"], run_root)
except snapshot_module.HistoryRenderSnapshotError as error:
    if error.code != "VERSION_UNREADABLE":
        raise SystemExit(14)
else:
    raise SystemExit(15)
if storage.exists() or (storage / "p1").exists():
    raise SystemExit(16)
leftovers = [path for path in run_root.iterdir()
             if path.name.startswith("history-render-snapshot-")]
if leftovers:
    raise SystemExit(17)
"""
    env = dict(os.environ)
    env["VIDEO_DIRECTOR_STORAGE_ROOT"] = str(storage)
    env["VD_RUN_ROOT"] = str(run_root)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(Path(__file__).resolve().parents[1]),
         env.get("PYTHONPATH", "")] if env.get("PYTHONPATH") else
        [str(Path(__file__).resolve().parents[1])])
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False, capture_output=True, text=True, env=env,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert not storage.exists()
    assert not (storage / "p1").exists()
    assert _leftovers(run_root) == []


def test_asset_id_entry_materializes_historical_bytes_not_current_library(
        project, monkeypatch):
    library_dir = project["storage"] / "assets" / "local"
    library_dir.mkdir(parents=True)
    library_file = library_dir / "lib-clip.mp4"
    library_file.write_bytes(b"historical-library-v1")
    data = b"historical-library-v1"
    _entry, calls, ref = _install_asset_contract(monkeypatch, project, data)

    # Replace the current Library file after the historical version exists;
    # the snapshot must use the version's CAS bytes, never the live file.
    library_file.write_bytes(b"current-library-v2")
    reads: list[str] = []
    real_read = read_service._read_version_file

    def tracking_read(project_id, manifest, requested_ref):
        reads.append(requested_ref)
        return real_read(project_id, manifest, requested_ref)

    monkeypatch.setattr(snapshot_module.read_service, "_read_version_file",
                        tracking_read)
    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], ["media/clip.mp4"], project["run_root"])
    try:
        assert calls == [("p1", project["version_id"], "lib-clip")]
        assert ref not in reads, "asset bytes must come from Asset CAS reader"
        materialized = snapshot.path_for(ref)
        assert materialized is not None
        assert materialized.read_bytes() == data
        assert snapshot.path_for("media/clip.mp4").read_bytes() == _FILES["media/clip.mp4"]
        report = snapshot.report()
        asset_item = next(item for item in report["resources"] if item["src"] == ref)
        assert asset_item["sha256"] == _sha(data)
        assert asset_item["size_bytes"] == len(data)
        snapshot.validate_sources()
        assert library_file.read_bytes() == b"current-library-v2"
    finally:
        snapshot.cleanup()

    # Deleting the live Library file must not affect the historical snapshot.
    library_file.unlink()
    snapshot2 = snapshot_module.build_history_render_snapshot(
        "p1", project["version_id"], ["media/clip.mp4"], project["run_root"])
    try:
        assert snapshot2.path_for(ref).read_bytes() == data
        assert not library_file.exists()
    finally:
        snapshot2.cleanup()


@pytest.mark.parametrize(("error_text", "expected_code"), [
    ("history object is missing", "MISSING_OBJECT"),
    ("history object digest mismatch: C:\\secret-library\\objects\\ab", "CORRUPT_OBJECT"),
])
def test_asset_reader_failure_fails_closed_without_path_leak(
        project, monkeypatch, error_text, expected_code):
    from video_director.project_version_store import ProjectVersionStore

    _entry, _calls, _ref = _install_asset_contract(
        monkeypatch, project, b"historical-library-v1")

    def failing_read_asset_bytes(self, requested_version, requested_asset):
        raise history.HistoryError(error_text)

    monkeypatch.setattr(ProjectVersionStore, "read_asset_bytes",
                        failing_read_asset_bytes, raising=False)
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", project["version_id"], ["media/clip.mp4"], project["run_root"])
    assert info.value.code == expected_code
    assert "secret-library" not in str(info.value)
    assert "secret-library" not in repr(info.value)
    assert _leftovers(project["run_root"]) == []


def test_asset_bytes_sha_or_size_mismatch_fails_closed(project, monkeypatch):
    good = b"historical-library-v1"
    for overrides in (
        {"sha256": _sha(b"different-bytes"), "cas": _sha(b"different-bytes")},
        {"size_bytes": len(good) + 1},
    ):
        _entry, _calls, _ref = _install_asset_contract(
            monkeypatch, project, good, entry_overrides=overrides)
        with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
            snapshot_module.build_history_render_snapshot(
                "p1", project["version_id"], ["media/clip.mp4"], project["run_root"])
        assert info.value.code in {"CORRUPT_OBJECT", "CORRUPT_MANIFEST"}
        assert _leftovers(project["run_root"]) == []


def test_asset_manifest_metadata_is_validated(project, monkeypatch):
    data = b"historical-library-v1"
    for overrides in (
        {"asset_id": "Bad Asset"},
        {"asset_id": "other-id"},
        {"kind": "invalid"},
        {"entry_type": "unknown_entry_type"},
    ):
        _entry, _calls, _ref = _install_asset_contract(
            monkeypatch, project, data, entry_overrides=overrides)
        with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
            snapshot_module.build_history_render_snapshot(
                "p1", project["version_id"], ["media/clip.mp4"], project["run_root"])
        assert info.value.code == "CORRUPT_MANIFEST"
        assert _leftovers(project["run_root"]) == []


# ------------------- Batch IV: real B1+B2 save -> replace/delete Library -> snapshot


_REAL_B1_FILM = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90"></head>
<body><section id="clip-track" data-label="clip">
<video id="v1" src="media/clip.mp4#t=0,2" at="0" data-asset-id="lib-clip"
 style="left:0px;top:0px;width:160px;height:90px"></video>
</section></body></html>"""


def _real_b1_project(tmp_path, monkeypatch, *, library: bytes = b"library-video-v1"):
    storage = _storage(tmp_path, monkeypatch)
    root = storage / "p1"
    (root / "media").mkdir(parents=True)
    (root / "film.html").write_text(_REAL_B1_FILM, encoding="utf-8")
    (root / "media" / "clip.mp4").write_bytes(b"clip-bytes")
    library_dir = storage / "assets" / "local"
    library_dir.mkdir(parents=True)
    payload = library_dir / "lib-clip.mp4"
    payload.write_bytes(library)
    catalog_path = storage / "assets" / "catalog.json"
    catalog = {
        "lib-clip": {
            "asset_id": "lib-clip",
            "type": "video",
            "source": "user",
            "file": str(payload),
            "content_hash": _sha(library),
            "tags": [],
            "description": "",
            "created_at": 1,
        }
    }
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    return root, payload, catalog_path, library, _run_root(tmp_path)


def test_real_b1_save_then_library_replace_delete_renders_historical_cas(
        tmp_path, monkeypatch):
    root, payload, catalog_path, library, run_root = _real_b1_project(
        tmp_path, monkeypatch)
    saved = _save("p1")
    version_id = saved["version_id"]
    assert saved["closure_status"] == "COMPLETE"
    entry = next(item for item in saved["entries"]
                 if item.get("entry_type") == "asset_id")
    assert entry["asset_id"] == "lib-clip"
    assert entry["sha256"] == _sha(library)
    assert entry["size_bytes"] == len(library)

    # Replace the live Library file and catalog row after the save.
    new_library = b"library-video-v2-replaced"
    payload.write_bytes(new_library)
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog["lib-clip"]["content_hash"] = _sha(new_library)
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    library_before = (payload.read_bytes(), catalog_path.read_bytes())
    root_before = _fingerprint(root)

    snapshot = snapshot_module.build_history_render_snapshot(
        "p1", version_id, ["media/clip.mp4#t=0,2"], run_root)
    try:
        asset_path = snapshot.path_for("asset-id/lib-clip")
        assert asset_path is not None
        assert asset_path.read_bytes() == library
        assert snapshot.path_for("media/clip.mp4").read_bytes() == b"clip-bytes"
        report = snapshot.report()
        asset_item = next(item for item in report["resources"]
                          if item["src"] == "asset-id/lib-clip")
        assert asset_item["sha256"] == _sha(library)
        assert asset_item["size_bytes"] == len(library)
        snapshot.validate_sources()
        assert (payload.read_bytes(), catalog_path.read_bytes()) == library_before
        assert _fingerprint(root) == root_before
    finally:
        snapshot.cleanup()

    # Deleting the live Library file must not affect historical rendering.
    payload.unlink()
    snapshot2 = snapshot_module.build_history_render_snapshot(
        "p1", version_id, ["media/clip.mp4#t=0,2"], run_root)
    try:
        assert snapshot2.path_for("asset-id/lib-clip").read_bytes() == library
        assert not payload.exists()
    finally:
        snapshot2.cleanup()

    # Corrupt and then missing CAS objects fail closed with typed errors.
    cas_path = _cas_path("p1", entry)
    original_cas = cas_path.read_bytes()
    cas_path.write_bytes(b"corrupt-cas-bytes")
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "p1", version_id, ["media/clip.mp4#t=0,2"], run_root)
    assert info.value.code in {"CORRUPT_OBJECT", "CORRUPT_MANIFEST"}
    assert _leftovers(run_root) == []

    cas_path.write_bytes(original_cas)
    cas_path.unlink()
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info2:
        snapshot_module.build_history_render_snapshot(
            "p1", version_id, ["media/clip.mp4#t=0,2"], run_root)
    assert info2.value.code in {"MISSING_OBJECT", "CORRUPT_OBJECT"}
    assert _leftovers(run_root) == []


# ------------------- Batch VI: real Chromium historical render HTTP snapshot


def test_real_chromium_history_http_serves_srcset_image_set_from_cas(tmp_path, monkeypatch):
    from io import BytesIO
    from urllib.parse import parse_qs, urlsplit

    from PIL import Image
    from playwright.sync_api import sync_playwright

    def make_png(color):
        buffer = BytesIO()
        Image.new("RGB", (8, 8), color).save(buffer, format="PNG")
        return buffer.getvalue()

    storage = _storage(tmp_path, monkeypatch)
    root = storage / "phttp"
    film = (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=160,height=90"></head><body>'
        '<section id="scene" data-label="scene"><iframe id="scene-frame" '
        'src="scenes/a.html#t=0,1" at="0" '
        'style="left:0px;top:0px;width:160px;height:90px"></iframe>'
        '</section></body></html>')
    scene = (
        '<!doctype html><html><head><meta charset="utf-8"><style>'
        'html,body{margin:0;width:100%;height:100%}'
        '#bg{width:20px;height:20px;background-image:image-set("../assets/bg.png" 1x)}'
        '</style></head><body>'
        '<img id="photo" srcset="../assets/photo.png 1x" width="20" height="20">'
        '<div id="bg"></div></body></html>')
    photo = make_png((220, 30, 30))
    bg = make_png((30, 30, 220))
    _write(root, "film.html", film.encode("utf-8"))
    _write(root, "scenes/a.html", scene.encode("utf-8"))
    _write(root, "assets/photo.png", photo)
    _write(root, "assets/bg.png", bg)
    fd.parse_film(film)
    saved = _save("phttp")
    # Replace/delete the live files after the save; rendering must use CAS bytes.
    _write(root, "assets/photo.png", make_png((1, 2, 3)))
    (root / "assets" / "bg.png").unlink()
    run_root = _run_root(tmp_path)
    snapshot = snapshot_module.build_history_render_snapshot(
        "phttp", saved["version_id"], ["film.html"], run_root)
    server = film_render._RenderHTTPServer(("127.0.0.1", 0), "phttp", snapshot)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    captured = {}
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                page = browser.new_page()
                page.set_default_timeout(15000)
                lock = threading.Lock()

                def on_response(response):
                    parts = urlsplit(response.url)
                    if parts.path != "/media":
                        return
                    src = (parse_qs(parts.query).get("src") or [""])[0]
                    if src in {"assets/photo.png", "assets/bg.png"}:
                        with lock:
                            captured[src] = response

                page.on("response", on_response)
                page.goto(
                    f"{base}/media?project_id=phttp&src=film.html",
                    wait_until="load", timeout=15000)
                page.wait_for_timeout(1500)
                photo_response = captured.get("assets/photo.png")
                bg_response = captured.get("assets/bg.png")
                assert photo_response is not None
                assert bg_response is not None
                assert photo_response.body() == photo
                assert bg_response.body() == bg
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        snapshot.cleanup()

    # A missing historical CAS object for a dependency fails closed.
    entry = _entry("phttp", saved["version_id"], "assets/photo.png")
    cas_path = _cas_path("phttp", entry)
    cas_path.unlink()
    with pytest.raises(snapshot_module.HistoryRenderSnapshotError) as info:
        snapshot_module.build_history_render_snapshot(
            "phttp", saved["version_id"], ["film.html"], run_root)
    assert info.value.code in {"MISSING_OBJECT", "CORRUPT_OBJECT"}
    assert _leftovers(run_root) == []
