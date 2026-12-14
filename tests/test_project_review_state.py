from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from video_director import film_dependency_closure as closure
from video_director import project_history as history
from video_director import project_review_state as review_state

FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style></head>
<body><section id="scene-track" data-label="scene">
<img id="i1" src="img/p.png#t=0,4" at="0"
 style="left:0px;top:0px;width:160px;height:90px">
</section></body></html>'''


def _storage(tmp_path, monkeypatch) -> Path:
    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    return storage


def _project(storage: Path, project_id: str = "p1", *, with_media: bool = True) -> Path:
    project = storage / project_id
    project.mkdir(parents=True, exist_ok=True)
    (project / "film.html").write_text(FILM, encoding="utf-8")
    if with_media:
        (project / "img").mkdir(exist_ok=True)
        (project / "img" / "p.png").write_bytes(b"image-bytes")
    return project


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha_file(path: Path) -> str:
    return _sha(path.read_bytes())


def _annotation(item_id: str = "review-1", revision: str = "rev-1") -> dict:
    return {
        "id": item_id,
        "type": "annotation",
        "film_revision": revision,
        "clip_id": "i1",
        "time": 2.0,
        "geometry": {"kind": "rect", "x": 0.1250004, "y": 0.25,
                     "width": 0.25, "height": 0.125},
    }


def _comment(item_id: str = "review-2", revision: str = "rev-1") -> dict:
    return {
        "id": item_id,
        "type": "comment",
        "film_revision": revision,
        "clip_id": "i1",
        "time": 2.5,
        "time_range": [2.0, 3.0],
        "geometry": {"kind": "point", "x": 0.5, "y": 0.5},
        "text": "  需要复核这一帧  ",
    }


def _make_directory_link(link: Path, target: Path) -> bool:
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True, check=False,
        )
        return result.returncode == 0
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except OSError:
        return False


def _make_file_link(link: Path, target: Path) -> bool:
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        try:
            link.symlink_to(target)
            return True
        except OSError:
            pass
        result = subprocess.run(
            ["cmd", "/c", "mklink", str(link), str(target)],
            capture_output=True, text=True, check=False,
        )
        return result.returncode == 0
    try:
        link.symlink_to(target)
        return True
    except OSError:
        return False


def test_empty_review_state_does_not_create_files_or_directories(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    film_sha = _sha_file(project / "film.html")

    state = review_state.read_review_state("p1")

    assert state == {"schema": review_state.REVIEW_STATE_SCHEMA, "items": []}
    assert not (project / ".video-director").exists()
    assert not (project / ".video-director" / "reviews").exists()
    assert _sha_file(project / "film.html") == film_sha


def test_save_and_read_normalize_coordinates_and_keep_ids(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    film_sha = _sha_file(project / "film.html")

    saved = review_state.save_review_state("p1", {
        "schema": review_state.REVIEW_STATE_SCHEMA,
        "items": [_annotation(), _comment()],
    })

    assert [item["id"] for item in saved["items"]] == ["review-1", "review-2"]
    assert saved["items"][0]["geometry"]["x"] == 0.125
    assert saved["items"][1]["text"] == "需要复核这一帧"
    assert saved["items"][1]["time_range"] == [2.0, 3.0]
    assert review_state.read_review_state("p1") == saved
    path = storage / "p1" / review_state.REVIEW_STATE_REF
    assert path.is_file()
    assert _sha_file(storage / "p1" / "film.html") == film_sha
    assert not (storage / "p1" / "assets" / "manifest.json").exists()


@pytest.mark.parametrize("mutate", [
    lambda items: items[0]["geometry"].update(x=1.2),
    lambda items: items[0]["geometry"].update(width=0.95),
    lambda items: items[0].update(time=-0.1),
    lambda items: items[0].update(unknown_field=True),
    lambda items: items[1].update(time_range=[3.0, 2.0]),
    lambda items: items[1].update(type="bogus"),
    lambda items: items[1].pop("text"),
])
def test_invalid_review_items_are_rejected(tmp_path, monkeypatch, mutate):
    storage = _storage(tmp_path, monkeypatch)
    _project(storage)
    items = [_annotation(), _comment()]
    mutate(items)

    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.save_review_state("p1", {
            "schema": review_state.REVIEW_STATE_SCHEMA, "items": items})

    assert raised.value.code == "INVALID_REVIEW_STATE"


def test_duplicate_review_ids_are_rejected(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project(storage)

    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.save_review_state("p1", {
            "schema": review_state.REVIEW_STATE_SCHEMA,
            "items": [_annotation("review-1"), _annotation("review-1")],
        })

    assert raised.value.code == "INVALID_REVIEW_STATE"


def test_unknown_top_level_fields_and_bad_schema_are_rejected(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project(storage)
    with pytest.raises(review_state.ReviewStateError):
        review_state.save_review_state("p1", {
            "schema": review_state.REVIEW_STATE_SCHEMA, "items": [], "extra": 1})
    with pytest.raises(review_state.ReviewStateError):
        review_state.save_review_state("p1", {"schema": "wrong", "items": []})


def test_screenshot_sha_and_path_are_validated(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    reviews = project / ".video-director" / "reviews" / "screenshots"
    reviews.mkdir(parents=True)
    shot = reviews / "shot.png"
    shot.write_bytes(b"screenshot-v1")
    good = {"path": "screenshots/shot.png", "sha256": _sha_file(shot)}

    review_state.save_review_state("p1", {
        "schema": review_state.REVIEW_STATE_SCHEMA,
        "items": [dict(_annotation(), screenshot=good)],
    })
    assert review_state.read_review_state("p1")["items"][0]["screenshot"] == good

    for bad in (
        {"path": "../escape.png", "sha256": good["sha256"]},
        {"path": "/absolute.png", "sha256": good["sha256"]},
        {"path": "screenshots/shot.png", "sha256": "0" * 64},
    ):
        with pytest.raises(review_state.ReviewStateError):
            review_state.save_review_state("p1", {
                "schema": review_state.REVIEW_STATE_SCHEMA,
                "items": [dict(_annotation(), screenshot=bad)],
            })


def test_screenshot_file_symlink_is_rejected_on_save_and_read(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    reviews = project / ".video-director" / "reviews" / "screenshots"
    reviews.mkdir(parents=True)
    real = reviews / "real.png"
    real.write_bytes(b"screenshot-real")
    alias = reviews / "alias.png"
    if not _make_file_link(alias, real):
        pytest.skip("file symlinks need Developer Mode or SeCreateSymbolicLinkPrivilege on Windows")
    before = real.read_bytes()
    state = {
        "schema": review_state.REVIEW_STATE_SCHEMA,
        "items": [dict(_annotation(), screenshot={
            "path": "screenshots/alias.png", "sha256": _sha_file(real)})],
    }

    with pytest.raises(review_state.ReviewStateError):
        review_state.save_review_state("p1", state)

    (project / review_state.REVIEW_STATE_REF).write_text(
        json.dumps(state), encoding="utf-8")
    with pytest.raises(review_state.ReviewStateError):
        review_state.read_review_state("p1")

    assert real.read_bytes() == before
    assert alias.exists() and alias.is_symlink()


def test_screenshot_intermediate_directory_link_is_rejected(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    reviews = project / ".video-director" / "reviews"
    real_dir = reviews / "screenshots"
    real_dir.mkdir(parents=True)
    real = real_dir / "real.png"
    real.write_bytes(b"screenshot-in-directory")
    link = reviews / "aliasdir"
    if not _make_directory_link(link, real_dir):
        pytest.skip("directory links are unavailable on this runner")
    before = real.read_bytes()
    state = {
        "schema": review_state.REVIEW_STATE_SCHEMA,
        "items": [dict(_annotation(), screenshot={
            "path": "aliasdir/real.png", "sha256": _sha_file(real)})],
    }

    with pytest.raises(review_state.ReviewStateError):
        review_state.save_review_state("p1", state)

    (project / review_state.REVIEW_STATE_REF).write_text(
        json.dumps(state), encoding="utf-8")
    with pytest.raises(review_state.ReviewStateError):
        review_state.read_review_state("p1")

    assert real.read_bytes() == before
    assert (real_dir / "real.png").is_file()


def test_screenshot_directory_replaced_during_read_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    reviews = project / ".video-director" / "reviews"
    real_dir = reviews / "screenshots"
    real_dir.mkdir(parents=True)
    real = real_dir / "real.png"
    real.write_bytes(b"screenshot-original")
    other_dir = reviews / "other"
    other_dir.mkdir()
    other = other_dir / "real.png"
    other.write_bytes(b"screenshot-replacement")
    original_sha = _sha_file(real)
    replacement_sha = _sha_file(other)
    state = {
        "schema": review_state.REVIEW_STATE_SCHEMA,
        "items": [dict(_annotation(), screenshot={
            "path": "screenshots/real.png", "sha256": original_sha})],
    }
    (project / review_state.REVIEW_STATE_REF).write_text(
        json.dumps(state), encoding="utf-8")
    aside = reviews / "screenshots.aside"
    swapped = {"done": False}
    real_open = os.open

    def racing_open(path, flags, *args, **kwargs):
        if not swapped["done"] and os.path.normcase(str(path)) == os.path.normcase(str(real)):
            swapped["done"] = True
            os.rename(real_dir, aside)
            os.rename(other_dir, real_dir)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(review_state.os, "open", racing_open)
    try:
        with pytest.raises(review_state.ReviewStateError) as raised:
            review_state.read_review_state("p1")
        assert swapped["done"] is True
        assert raised.value.code == "INVALID_REVIEW_STATE"
    finally:
        if swapped["done"]:
            if real_dir.exists():
                os.rename(real_dir, other_dir)
            if aside.exists():
                os.rename(aside, real_dir)

    assert _sha_file(real_dir / "real.png") == original_sha
    assert _sha_file(other_dir / "real.png") == replacement_sha


def test_screenshot_directory_replaced_after_open_fails_postread_chain(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    reviews = project / ".video-director" / "reviews"
    real_dir = reviews / "screenshots"
    real_dir.mkdir(parents=True)
    real = real_dir / "real.png"
    real.write_bytes(b"screenshot-original")
    other_dir = reviews / "other"
    other_dir.mkdir()
    other = other_dir / "real.png"
    other.write_bytes(b"screenshot-replacement")
    original_sha = _sha_file(real)
    replacement_sha = _sha_file(other)
    state = {
        "schema": review_state.REVIEW_STATE_SCHEMA,
        "items": [dict(_annotation(), screenshot={
            "path": "screenshots/real.png", "sha256": original_sha})],
    }
    (project / review_state.REVIEW_STATE_REF).write_text(
        json.dumps(state), encoding="utf-8")
    aside = reviews / "screenshots.aside"
    swapped = {"done": False}
    read = {"payload": None}
    real_fdopen = os.fdopen

    class RacingReader:
        def __init__(self, handle):
            self._handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._handle.close()
            # Windows blocks renaming a directory that contains an open handle,
            # so swap after the successful read and close but before the
            # post-read chain revalidation runs.
            if read["payload"] is not None and not swapped["done"]:
                swapped["done"] = True
                os.rename(real_dir, aside)
                os.rename(other_dir, real_dir)
            return False

        def read(self, *args):
            read["payload"] = self._handle.read(*args)
            return read["payload"]

    def racing_fdopen(descriptor, *args, **kwargs):
        handle = real_fdopen(descriptor, *args, **kwargs)
        mode = args[0] if args else kwargs.get("mode", "")
        if mode != "rb":
            return handle
        return RacingReader(handle)

    monkeypatch.setattr(review_state.os, "fdopen", racing_fdopen)
    try:
        with pytest.raises(review_state.ReviewStateError) as raised:
            review_state.read_review_state("p1")
        assert raised.value.code == "INVALID_REVIEW_STATE"
        assert swapped["done"] is True
        assert read["payload"] == b"screenshot-original"
    finally:
        if swapped["done"]:
            if real_dir.exists():
                os.rename(real_dir, other_dir)
            if aside.exists():
                os.rename(aside, real_dir)

    assert _sha_file(real_dir / "real.png") == original_sha
    assert _sha_file(other_dir / "real.png") == replacement_sha


def test_reparse_reviews_directory_is_rejected(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage, "cache-owner")
    other = _project(storage, "cache-target")
    other_reviews = other / ".video-director" / "reviews"
    other_reviews.mkdir(parents=True)
    (other_reviews / "review-state.json").write_text(
        json.dumps({"schema": review_state.REVIEW_STATE_SCHEMA, "items": []}),
        encoding="utf-8",
    )
    (project / ".video-director").mkdir()
    link = project / ".video-director" / "reviews"
    if not _make_directory_link(link, other_reviews):
        pytest.skip("directory links are unavailable on this runner")

    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.read_review_state("cache-owner")
    assert raised.value.code == "REVIEW_PATH_UNSAFE"
    with pytest.raises(review_state.ReviewStateError):
        review_state.save_review_state("cache-owner", {
            "schema": review_state.REVIEW_STATE_SCHEMA, "items": []})


def test_project_root_junction_is_rejected(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    target = _project(storage, "review-target")
    alias = storage / "review-alias"
    if not _make_directory_link(alias, target):
        pytest.skip("directory links are unavailable on this runner")
    if os.name == "nt":
        info = alias.lstat()
        assert int(getattr(info, "st_file_attributes", 0)) & 0x400

    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.read_review_state("review-alias")

    assert raised.value.code == "REVIEW_PATH_UNSAFE"
    assert not (target / ".video-director" / "reviews").exists()


def test_revision_change_keeps_old_items_without_migration(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project(storage)
    old = _annotation("old", "rev-1")
    new = _comment("new", "rev-2")
    review_state.save_review_state("p1", {
        "schema": review_state.REVIEW_STATE_SCHEMA, "items": [old, new]})

    saved = review_state.read_review_state("p1")

    assert {item["id"]: item["film_revision"] for item in saved["items"]} == {
        "old": "rev-1", "new": "rev-2"}
    assert saved["items"][0]["time"] == old["time"]


def test_history_save_and_restore_include_review_state_and_screenshots(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    shot = project / ".video-director" / "reviews" / "screenshots" / "shot.png"
    shot.parent.mkdir(parents=True)
    shot.write_bytes(b"screenshot-v1")
    state = {
        "schema": review_state.REVIEW_STATE_SCHEMA,
        "items": [dict(_annotation(), screenshot={
            "path": "screenshots/shot.png", "sha256": _sha_file(shot)})],
    }
    review_state.save_review_state("p1", state)
    state_path = project / review_state.REVIEW_STATE_REF
    state_sha = _sha_file(state_path)
    shot_sha = _sha_file(shot)
    film_sha = _sha_file(project / "film.html")

    store = history.ProjectVersionStore("p1")
    saved = store.save()
    refs = {entry["ref"] for entry in saved["entries"]}
    assert review_state.REVIEW_STATE_REF in refs
    assert ".video-director/reviews/screenshots/shot.png" in refs
    assert saved["closure_status"] == "COMPLETE"

    state_path.write_text(json.dumps({
        "schema": review_state.REVIEW_STATE_SCHEMA,
        "items": [_comment("changed", "rev-2")],
    }), encoding="utf-8")
    shot.write_bytes(b"screenshot-v2")
    result = store.restore(saved["version_id"])

    assert result["restore_status"] == "COMPLETE"
    assert _sha_file(state_path) == state_sha
    assert _sha_file(shot) == shot_sha
    assert _sha_file(project / "film.html") == film_sha
    assert not (project / "assets" / "manifest.json").exists()


def test_closure_absent_review_state_adds_no_node_and_no_missing(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project(storage)

    report = closure.compute_dependency_closure("p1")

    refs = {node["ref"] for node in report["nodes"]}
    assert review_state.REVIEW_STATE_REF not in refs
    assert not any(item["ref"] == review_state.REVIEW_STATE_REF for item in report["missing"])
    assert not (storage / "p1" / ".video-director").exists()


def test_closure_discovers_screenshot_and_invalid_state_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    shot = project / ".video-director" / "reviews" / "screenshots" / "shot.png"
    shot.parent.mkdir(parents=True)
    shot.write_bytes(b"screenshot-v1")
    review_state.save_review_state("p1", {
        "schema": review_state.REVIEW_STATE_SCHEMA,
        "items": [dict(_annotation(), screenshot={
            "path": "screenshots/shot.png", "sha256": _sha_file(shot)})],
    })

    report = closure.compute_dependency_closure("p1")
    nodes = {node["ref"]: node for node in report["nodes"]}
    assert nodes[review_state.REVIEW_STATE_REF]["status"] == "PRESENT"
    assert nodes[".video-director/reviews/screenshots/shot.png"]["status"] == "PRESENT"

    (project / review_state.REVIEW_STATE_REF).write_text("{broken", encoding="utf-8")
    broken = closure.compute_dependency_closure("p1")
    broken_nodes = {node["ref"]: node for node in broken["nodes"]}
    assert broken_nodes[review_state.REVIEW_STATE_REF]["status"] == "INVALID"


def test_history_save_without_review_state_keeps_existing_behavior(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    store = history.ProjectVersionStore("p1")

    saved = store.save()

    assert saved["closure_status"] == "COMPLETE"
    assert review_state.REVIEW_STATE_REF not in {
        entry["ref"] for entry in saved["entries"]}
    assert not (project / ".video-director" / "reviews").exists()
