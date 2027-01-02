"""Regression tests for audio_library shared assets in Project History (B2).

Before this fix, save() wrote the closure's ``../audio_library/...`` file node
directly into the private Git index, and ``git update-index`` failed with
``Invalid path '../audio_library/...'`` on any project that uses a registered
audio_library BGM.  These tests use the real B1 dependency closure (a real
project manifest row, audio_manifest registry, no Asset Catalog entry) and the
real Windows filesystem (NTFS junctions, no skipped symlink stand-ins).

Coverage:
- save maps the BGM to ``asset-id/<id>`` and never writes ``../audio_library``
  into the Git tree; list/diff/restore and CAS bytes are complete;
- restore recreates a missing file/directory and replaces a target holding
  different bytes, with a backup recorded before the overwrite and cleaned up;
- a mid-restore write failure and a commit-point failure roll both the BGM and
  project files back to their exact pre-restore bytes;
- traversal/absolute/backslash metadata paths fail closed on load and restore;
- a real directory junction/symlink at ``audio_library`` or a child directory
  fails closed without writing through the link;
- an unregistered audio_library file node or an audio asset without a linked
  closure file node fails save closed instead of writing an unsafe tree path.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from video_director import film_document as fd
from video_director import history_git_store as git_store
from video_director import history_manifest as manifest_codec
from video_director import history_read_service as read_service
from video_director import project_history as history
from video_director import project_version_store as version_store
from video_director.film_dependency_closure import compute_dependency_closure

BGM_ID = "bgm-calm-piano-pad"
BGM_REL = "bgm/calm-piano-pad.mp3"
BGM_KEY = "../audio_library/bgm/calm-piano-pad.mp3"
_REPARSE_ATTRIBUTE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

_FILM = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90"></head>
<body><section id="clip-track" data-label="clip">
<video id="v1" src="media/clip.mp4#t=0,1" at="0"
 style="left:0px;top:0px;width:160px;height:90px"></video>
<audio id="audio-5" src="../audio_library/bgm/calm-piano-pad.mp3#t=0,2" at="1"
 data-role="bgm" data-asset-id="bgm-calm-piano-pad"></audio>
</section></body></html>"""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fixture(
    tmp_path: Path, monkeypatch, *,
    bgm: bytes = b"bgm-v1-bytes",
    clip: bytes = b"clip-v1-bytes",
    film: str = _FILM,
):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p1"
    (root / "media").mkdir(parents=True)
    (root / "media" / "clip.mp4").write_bytes(clip)
    (root / "assets").mkdir()
    audio_root = storage / "audio_library"
    bgm_path = audio_root / BGM_REL
    bgm_path.parent.mkdir(parents=True)
    bgm_path.write_bytes(bgm)
    (audio_root / "audio_manifest.json").write_text(json.dumps([{
        "asset_id": BGM_ID,
        "file": BGM_REL,
        "type": "bgm",
        "license": {
            "source": "self-generated",
            "commercial_use": True,
            "attribution_required": False,
        },
    }], ensure_ascii=False), encoding="utf-8")
    (root / "assets" / "manifest.json").write_text(json.dumps([{
        "id": BGM_ID,
        "type": "bgm",
        "file": str(bgm_path),
    }], ensure_ascii=False), encoding="utf-8")
    (root / "film.html").write_text(film, encoding="utf-8")
    fd.parse_film(film)
    return storage, root, bgm_path, history.ProjectVersionStore("p1")


def _asset_entries(manifest: dict) -> list[dict]:
    return [
        entry for entry in manifest["entries"]
        if entry.get("entry_type") == manifest_codec.ENTRY_TYPE_ASSET_ID
    ]


def _tree_refs(store: history.ProjectVersionStore, version_id: str) -> list[str]:
    return sorted(git_store.list_tree_files(
        store.git_dir, store.work_tree, version_id))


def _files_state(root: Path) -> dict[str, bytes]:
    state: dict[str, bytes] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            name for name in dirnames
            if not version_store._is_reparse_point(
                (Path(dirpath) / name).lstat())
        ]
        for name in sorted(filenames):
            path = Path(dirpath) / name
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and not (
                    int(getattr(info, "st_file_attributes", 0) or 0)
                    & _REPARSE_ATTRIBUTE):
                state[path.relative_to(root).as_posix()] = path.read_bytes()
    return state


def _make_directory_link(link: Path, target: Path) -> None:
    """Create a real Windows NTFS junction, or a POSIX directory symlink."""
    if sys.platform == "win32":
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True, check=False,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        info = link.lstat()
        assert int(getattr(info, "st_file_attributes", 0) or 0) & _REPARSE_ATTRIBUTE
    else:
        os.symlink(target, link, target_is_directory=True)
        assert link.is_symlink()


def _unlink_directory_link(link: Path) -> None:
    try:
        os.rmdir(link)
    except NotADirectoryError:
        link.unlink()
    except FileNotFoundError:
        pass


def _forge_version_commit(
    store: history.ProjectVersionStore, manifest: dict,
    tree_payloads: dict[str, bytes],
) -> str:
    git_dir = store.git_dir
    work_tree = store.work_tree
    tree_entries = {
        ref: git_store.write_blob(git_dir, work_tree, payload)
        for ref, payload in tree_payloads.items()
    }
    tree_id = git_store.build_tree(git_dir, work_tree, tree_entries)
    commit_id = git_store.commit_tree(
        git_dir, work_tree, tree_id,
        message=manifest_codec._message_from_manifest(manifest),
        parents=[],
    )
    git_store.update_ref(
        git_dir, work_tree, f"refs/heads/version/{commit_id}", commit_id)
    return commit_id


def test_audio_library_bgm_save_list_diff_restore(tmp_path, monkeypatch):
    storage, root, bgm_path, store = _fixture(tmp_path, monkeypatch)
    # No Asset Catalog exists: BGM identity comes only from audio_manifest.
    assert not (storage / "assets" / "catalog.json").exists()

    closure = compute_dependency_closure("p1")
    assert history._closure_status(closure) == "COMPLETE"
    nodes = {node["ref"]: node for node in closure["nodes"]}
    assert nodes[BGM_KEY]["status"] == "PRESENT"
    asset_node = next(
        node for node in closure["asset_graph"]["nodes"]
        if node.get("asset_type") == "bgm")
    assert asset_node["asset_id"] == BGM_ID
    assert asset_node["storage_scope"] == "audio_library"
    assert asset_node["status"] == "PRESENT"

    v1_film = (root / "film.html").read_bytes()
    v1_clip = (root / "media" / "clip.mp4").read_bytes()
    v1_bgm = bgm_path.read_bytes()
    saved = store.save(label="v1")
    v1 = saved["version_id"]
    manifest = store.load(v1)

    entries = _asset_entries(manifest)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["ref"] == f"asset-id/{BGM_ID}"
    assert entry["asset_id"] == BGM_ID
    assert entry["asset_type"] == "bgm"
    assert entry["storage_scope"] == "audio_library"
    assert entry["asset_metadata"] == {
        "relative": BGM_REL, "suffix": ".mp3", "catalog": {}}
    assert entry["sha256"] == _sha(v1_bgm)
    assert entry["size_bytes"] == len(v1_bgm)
    assert store.read_asset_bytes(v1, BGM_ID) == v1_bgm

    # The Git tree never contains the raw "../audio_library/..." reference and
    # the BGM is stored once, not double-counted as a file node + asset node.
    tree_refs = _tree_refs(store, v1)
    assert f"asset-id/{BGM_ID}" in tree_refs
    assert BGM_KEY not in tree_refs
    assert all(".." not in ref for ref in tree_refs)
    assert manifest["total_bytes"] == sum(
        item["size_bytes"] for item in manifest["entries"])
    assert [item["ref"] for item in manifest["entries"]].count(BGM_KEY) == 0
    assert store.verify() == {
        "checked_objects": len(manifest["entries"]),
        "problems": [], "git_problems": [],
    }
    assert len(store.versions()) == 1
    listed = read_service.list_versions("p1")
    assert listed["status"] == "READY"
    assert len(listed["versions"]) == 1

    # v2: change film, project media and BGM content.
    film_v2 = _FILM.replace("</body>", "<!-- v2 --></body>", 1)
    (root / "film.html").write_text(film_v2, encoding="utf-8")
    (root / "media" / "clip.mp4").write_bytes(b"clip-v2-changed")
    bgm_path.write_bytes(b"bgm-v2-changed-bytes")
    v2 = store.save(label="v2")["version_id"]
    diff = store.diff(v1, v2)
    assert diff["film_revision_changed"] is True
    assert "film.html" in diff["changed"]
    assert "media/clip.mp4" in diff["changed"]
    assert f"asset-id/{BGM_ID}" in diff["changed"]
    assert diff["added"] == [] and diff["removed"] == []
    assert len(store.versions()) == 2
    assert len(read_service.list_versions("p1")["versions"]) == 2

    # Restore v1 after the BGM file disappeared: bytes come from the CAS.
    bgm_path.unlink()
    report = store.restore(v1)
    assert report["restore_status"] == "COMPLETE"
    assert report["complete"] is True
    assert report["restored_library_assets"] == [BGM_ID]
    assert report["asset_entries"] == 1
    assert (root / "film.html").read_bytes() == v1_film
    assert store.load(v1)["film_revision"] == manifest["film_revision"]
    assert (root / "media" / "clip.mp4").read_bytes() == v1_clip
    assert bgm_path.read_bytes() == v1_bgm
    assert store.read_asset_bytes(v1, BGM_ID) == v1_bgm
    assert store.verify()["problems"] == []
    assert store.verify()["git_problems"] == []
    assert store.pending_transactions() == []

    # An already-matching target is left untouched and not reported.
    report2 = store.restore(v1)
    assert report2["restored_library_assets"] == []
    assert bgm_path.read_bytes() == v1_bgm


def test_audio_library_restore_replaces_changed_target_and_recreates_dir(
        tmp_path, monkeypatch):
    storage, root, bgm_path, store = _fixture(tmp_path, monkeypatch)
    v1_film = (root / "film.html").read_bytes()
    v1_clip = (root / "media" / "clip.mp4").read_bytes()
    v1_bgm = bgm_path.read_bytes()
    v1 = store.save(label="v1")["version_id"]

    # Target exists with different bytes: a backup is recorded before overwrite.
    unknown_bgm = b"user-replaced-bgm-different"
    bgm_path.write_bytes(unknown_bgm)
    (root / "media" / "clip.mp4").write_bytes(b"user-replaced-clip")
    backups: list[tuple[str, str]] = []
    original_backup = manifest_codec._backup_before_bytes

    def recording_backup(project_id, transaction_id, ref, data):
        if data is not None:
            backups.append((ref, _sha(data)))
        return original_backup(project_id, transaction_id, ref, data)

    monkeypatch.setattr(
        manifest_codec, "_backup_before_bytes", recording_backup)
    report = store.restore(v1)
    assert report["restored_library_assets"] == [BGM_ID]
    assert any(
        ref.startswith(f"audio:{BGM_ID}:") and digest == _sha(unknown_bgm)
        for ref, digest in backups
    )
    assert bgm_path.read_bytes() == v1_bgm
    assert (root / "media" / "clip.mp4").read_bytes() == v1_clip
    assert (root / "film.html").read_bytes() == v1_film
    backups_dir = root / ".video-director" / "history" / "backups"
    assert not backups_dir.exists() or not any(backups_dir.iterdir())

    # Target directory entirely missing: restore recreates parents safely.
    bgm_path.unlink()
    bgm_path.parent.rmdir()
    assert not (storage / "audio_library" / "bgm").exists()
    (root / "media" / "clip.mp4").write_bytes(b"user-replaced-clip-again")
    report2 = store.restore(v1)
    assert report2["restored_library_assets"] == [BGM_ID]
    assert bgm_path.read_bytes() == v1_bgm
    assert (root / "media" / "clip.mp4").read_bytes() == v1_clip
    assert store.verify()["problems"] == []
    assert store.pending_transactions() == []


def test_audio_library_restore_write_failure_rolls_back_existing_bytes(
        tmp_path, monkeypatch):
    _storage, root, bgm_path, store = _fixture(tmp_path, monkeypatch)
    v1 = store.save(label="v1")["version_id"]

    # Pre-restore state: project film changed, BGM replaced with user bytes.
    film_changed = _FILM.replace("</body>", "<!-- unsaved --></body>", 1)
    (root / "film.html").write_text(film_changed, encoding="utf-8")
    current_bgm = b"current-user-bgm-before-failed-restore"
    bgm_path.write_bytes(current_bgm)

    original_write = store._write_audio_library_payload
    calls: list[str] = []
    failures: list[str] = []

    def failing_write(*args, **kwargs):
        result = original_write(*args, **kwargs)
        calls.append("wrote")
        if not failures:
            failures.append("simulated post-write failure")
            raise history.HistoryError("simulated post-write failure")
        return result

    monkeypatch.setattr(store, "_write_audio_library_payload", failing_write)
    with pytest.raises(history.HistoryError, match="simulated post-write failure"):
        store.restore(v1)
    # One forward write and one rollback write restored the exact old bytes.
    assert calls == ["wrote", "wrote"]
    assert failures == ["simulated post-write failure"]
    # The target was written then rolled back to its exact pre-restore bytes;
    # project files were rolled back by the journal.
    assert bgm_path.read_bytes() == current_bgm
    assert (root / "film.html").read_text(encoding="utf-8") == film_changed
    assert store.pending_transactions() == []
    backups_dir = root / ".video-director" / "history" / "backups"
    assert not backups_dir.exists() or not any(backups_dir.iterdir())
    assert store.verify()["problems"] == []


def test_audio_library_restore_head_failure_rolls_back_audio_and_project(
        tmp_path, monkeypatch):
    _storage, root, bgm_path, store = _fixture(tmp_path, monkeypatch)
    v1 = store.save(label="v1")["version_id"]

    film_changed = _FILM.replace("</body>", "<!-- unsaved-head --></body>", 1)
    (root / "film.html").write_text(film_changed, encoding="utf-8")
    current_bgm = b"current-user-bgm-before-head-failure"
    bgm_path.write_bytes(current_bgm)

    def failing_head(commit_id):
        raise RuntimeError("simulated head write failure")

    monkeypatch.setattr(store, "_write_head", failing_head)
    with pytest.raises(RuntimeError, match="simulated head write failure"):
        store.restore(v1)
    assert bgm_path.read_bytes() == current_bgm
    assert (root / "film.html").read_text(encoding="utf-8") == film_changed
    assert store.pending_transactions() == []
    backups_dir = root / ".video-director" / "history" / "backups"
    assert not backups_dir.exists() or not any(backups_dir.iterdir())
    assert store.verify()["problems"] == []


@pytest.mark.parametrize("relative", [
    "../escape.mp3",
    "bgm/../../escape.mp3",
    "/abs/escape.mp3",
    "C:/escape.mp3",
    "bgm\\escape.mp3",
    "bgm//escape.mp3",
    "bgm/./escape.mp3",
    "bgm/escape",
    "bgm/escape.mp3:stream",
    "",
])
def test_audio_library_metadata_rejects_traversal_and_absolute_paths(relative):
    with pytest.raises(history.HistoryError):
        version_store._normalize_asset_metadata(
            {"relative": relative, "suffix": Path(relative).suffix or ".mp3"},
            "v", "asset-id/bgm-x", version_store._AUDIO_LIBRARY_SCOPE)
    with pytest.raises(history.HistoryError):
        version_store._validate_audio_library_relative(
            relative, "bgm-x")


def test_forged_audio_library_metadata_and_scope_fail_closed(
        tmp_path, monkeypatch):
    storage, root, _bgm_path, store = _fixture(tmp_path, monkeypatch)
    good = store.load(store.save(label="v1")["version_id"])
    entry = _asset_entries(good)[0]
    pointer = history._pointer_bytes(
        entry["kind"], entry["sha256"], entry["size_bytes"])

    # Forged manifest metadata with traversal is rejected on load.
    for metadata in (
        {"relative": "../escape.mp3", "suffix": ".mp3", "catalog": {}},
        {"relative": "bgm/../../escape.mp3", "suffix": ".mp3", "catalog": {}},
        {"relative": "/abs/escape.mp3", "suffix": ".mp3", "catalog": {}},
        {"relative": "", "suffix": ".mp3", "catalog": {}},
        {"zone": "local", "suffix": ".mp3", "catalog": {}},
    ):
        forged_entry = dict(entry, asset_metadata=metadata)
        manifest = {
            "parent": None, "parents": [],
            "film_revision": good["film_revision"],
            "film_sha256": good["film_sha256"],
            "entries": [forged_entry],
            "closure_status": "COMPLETE",
            "closure_summary": {},
        }
        forged = _forge_version_commit(
            store, manifest, {entry["ref"]: pointer})
        with pytest.raises(history.HistoryError):
            store.load(forged)

    # An asset entry with an unsupported scope fails restore before writing.
    forged_entry = dict(
        entry, storage_scope="external",
        asset_metadata={"zone": "local", "suffix": ".mp3", "catalog": {}})
    manifest = {
        "parent": None, "parents": [],
        "film_revision": good["film_revision"],
        "film_sha256": good["film_sha256"],
        "entries": [forged_entry],
        "closure_status": "COMPLETE",
        "closure_summary": {},
    }
    forged = _forge_version_commit(store, manifest, {entry["ref"]: pointer})
    before_storage = _files_state(storage / "audio_library")
    before_project = _files_state(root / "media")
    with pytest.raises(history.HistoryError, match="作用域不受支持"):
        store.restore(forged)
    assert _files_state(storage / "audio_library") == before_storage
    assert _files_state(root / "media") == before_project
    assert store.pending_transactions() == []


def test_audio_library_junction_or_symlink_fails_closed(tmp_path, monkeypatch):
    storage, root, bgm_path, store = _fixture(tmp_path, monkeypatch)
    v1 = store.save(label="v1")["version_id"]
    v1_film = (root / "film.html").read_bytes()

    # 1) audio_library root becomes a directory junction/symlink.
    external_root = tmp_path / "external-audio-library"
    (external_root / "bgm").mkdir(parents=True)
    (external_root / "bgm" / "calm-piano-pad.mp3").write_bytes(b"EXTERNAL-BGM")
    (external_root / "audio_manifest.json").write_text(
        json.dumps([{"asset_id": BGM_ID, "file": BGM_REL, "type": "bgm"}]),
        encoding="utf-8")
    real_audio = storage / "audio_library-real"
    os.rename(storage / "audio_library", real_audio)
    link = storage / "audio_library"
    _make_directory_link(link, external_root)
    try:
        before_external = _files_state(external_root)
        with pytest.raises(history.HistoryError, match="audio_library"):
            version_store._resolve_audio_library_target(
                storage, BGM_REL, BGM_ID)
        with pytest.raises(history.HistoryError, match="audio_library"):
            store.restore(v1)
        assert _files_state(external_root) == before_external
        assert (root / "film.html").read_bytes() == v1_film
        assert store.pending_transactions() == []
    finally:
        _unlink_directory_link(link)
        os.rename(real_audio, storage / "audio_library")

    # 2) only the bgm child directory becomes a junction/symlink.
    external_bgm = tmp_path / "external-bgm"
    external_bgm.mkdir()
    (external_bgm / "calm-piano-pad.mp3").write_bytes(b"EXTERNAL-BGM-CHILD")
    (storage / "audio_library" / "bgm-real").mkdir()
    bgm_path.rename(storage / "audio_library" / "bgm-real" / bgm_path.name)
    (storage / "audio_library" / "bgm").rmdir()
    child_link = storage / "audio_library" / "bgm"
    _make_directory_link(child_link, external_bgm)
    try:
        before_external = _files_state(external_bgm)
        with pytest.raises(history.HistoryError, match="audio_library"):
            version_store._resolve_audio_library_target(
                storage, BGM_REL, BGM_ID)
        with pytest.raises(history.HistoryError, match="audio_library"):
            store.restore(v1)
        assert _files_state(external_bgm) == before_external
        assert (root / "film.html").read_bytes() == v1_film
        assert store.pending_transactions() == []
    finally:
        _unlink_directory_link(child_link)
        os.rename(
            storage / "audio_library" / "bgm-real",
            storage / "audio_library" / "bgm")


def test_unregistered_audio_library_file_and_unmapped_asset_fail_save_closed(
        tmp_path, monkeypatch):
    _storage, root, bgm_path, store = _fixture(tmp_path, monkeypatch)
    film_bytes = (root / "film.html").read_bytes()
    film_sha = _sha(film_bytes)
    bgm = bgm_path.read_bytes()

    def fake_closure(project_id):
        return {
            "film": {"status": "PRESENT", "sha256": film_sha},
            "nodes": [
                {"ref": "film.html", "status": "PRESENT", "sha256": film_sha},
                {"ref": BGM_KEY, "status": "PRESENT",
                 "sha256": _sha(bgm), "size_bytes": len(bgm)},
            ],
            "node_count": 2,
            "missing": [], "external": [], "unresolved": [],
            "duplicate_content": [],
            "asset_graph": {"schema_version": 1, "nodes": [], "edges": [],
                            "issues": []},
        }

    monkeypatch.setattr(version_store, "compute_dependency_closure", fake_closure)
    with pytest.raises(history.HistoryError, match="缺少登记的资产身份"):
        store.save()
    assert store.head() is None
    assert store.versions() == []
    assert not [
        path for path in
        (root / ".video-director" / "history" / "git" / "refs").rglob("*")
        if path.is_file()
    ]

    # A present audio asset node without any linked closure file node fails.
    def fake_closure_unmapped(project_id):
        closure = fake_closure(project_id)
        closure["nodes"] = [
            node for node in closure["nodes"] if node["ref"] == "film.html"]
        closure["node_count"] = 1
        closure["asset_graph"] = {
            "schema_version": 1,
            "nodes": [{
                "id": f"asset:{BGM_ID}", "node_type": "asset",
                "asset_id": BGM_ID, "asset_type": "bgm",
                "storage_scope": "audio_library", "status": "PRESENT",
                "sha256": _sha(bgm), "size_bytes": len(bgm),
            }],
            "edges": [],
            "issues": [],
        }
        return closure

    monkeypatch.setattr(
        version_store, "compute_dependency_closure", fake_closure_unmapped)
    with pytest.raises(history.HistoryError, match="缺少唯一闭包文件节点"):
        store.save()
    assert store.head() is None


def test_audio_library_and_asset_library_coexist_in_one_version(
        tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p1"
    (root / "media").mkdir(parents=True)
    (root / "assets").mkdir()

    # Asset Library video asset with a real catalog row.
    library_payload = storage / "assets" / "local" / "lib-clip.mp4"
    library_payload.parent.mkdir(parents=True)
    library_data = b"asset-library-video-bytes"
    library_payload.write_bytes(library_data)
    (storage / "assets" / "catalog.json").write_text(json.dumps({
        "lib-clip": {
            "asset_id": "lib-clip",
            "type": "video",
            "file": str(library_payload),
            "content_hash": _sha(library_data),
        },
    }, ensure_ascii=False), encoding="utf-8")
    (storage / "assets" / ".catalog.lock").write_bytes(b"0")

    # audio_library BGM asset registered only in audio_manifest.
    audio_root = storage / "audio_library"
    bgm_path = audio_root / BGM_REL
    bgm_path.parent.mkdir(parents=True)
    bgm_data = b"audio-library-bgm-bytes"
    bgm_path.write_bytes(bgm_data)
    (audio_root / "audio_manifest.json").write_text(json.dumps([{
        "asset_id": BGM_ID, "file": BGM_REL, "type": "bgm",
    }], ensure_ascii=False), encoding="utf-8")

    (root / "assets" / "manifest.json").write_text(json.dumps([
        {"id": "lib-clip", "type": "video", "file": str(library_payload)},
        {"id": BGM_ID, "type": "bgm", "file": str(bgm_path)},
    ], ensure_ascii=False), encoding="utf-8")
    film = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90"></head>
<body><section id="clip-track" data-label="clip">
<video id="v1" src="media/clip.mp4#t=0,1" at="0" data-asset-id="lib-clip"
 style="left:0px;top:0px;width:160px;height:90px"></video>
<audio id="audio-5" src="../audio_library/bgm/calm-piano-pad.mp3#t=0,2" at="1"
 data-role="bgm" data-asset-id="bgm-calm-piano-pad"></audio>
</section></body></html>"""
    (root / "film.html").write_text(film, encoding="utf-8")
    fd.parse_film(film)
    (root / "media" / "clip.mp4").write_bytes(b"clip-v1")

    store = history.ProjectVersionStore("p1")
    saved = store.save(label="both")
    manifest = store.load(saved["version_id"])
    scopes = {
        entry["asset_id"]: entry["storage_scope"]
        for entry in _asset_entries(manifest)
    }
    assert scopes == {"lib-clip": "asset_library", BGM_ID: "audio_library"}
    assert store.read_asset_bytes(saved["version_id"], "lib-clip") == library_data
    assert store.read_asset_bytes(saved["version_id"], BGM_ID) == bgm_data

    library_payload.unlink()
    bgm_path.unlink()
    (storage / "assets" / "catalog.json").write_text("{}", encoding="utf-8")
    report = store.restore(saved["version_id"])
    assert sorted(report["restored_library_assets"]) == sorted(
        ["lib-clip", BGM_ID])
    assert library_payload.read_bytes() == library_data
    assert bgm_path.read_bytes() == bgm_data
    catalog = json.loads(
        (storage / "assets" / "catalog.json").read_text(encoding="utf-8"))
    assert catalog["lib-clip"]["asset_id"] == "lib-clip"
    assert Path(catalog["lib-clip"]["file"]) == library_payload
    assert BGM_ID not in catalog
    assert store.verify()["problems"] == []
    assert store.pending_transactions() == []
