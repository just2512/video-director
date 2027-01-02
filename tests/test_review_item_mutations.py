"""Revision-bound review item mutations: service + real HTTP API contract tests.

API contract frozen for the Screening UI worker (P3):

  POST /api/editor/film/review-item   (JSON body)

  1. Create (unchanged legacy path, no ``action`` field):
       {project_id, expected_revision, item}
       -> 200 {ok:true, project_id, revision, item, items:[...]}
     New items default to ``status: "open"``; explicit ``"open"``/``"resolved"``
     is validated, any other value is 422 INVALID_REVIEW_STATE.

  2. Mutation (``action`` field present):
       {project_id, expected_revision, action, item_id, text?}
       action = "update_text" (requires string ``text``, max 4000 chars)
              | "resolve"     (status -> "resolved")
              | "reopen"      (status -> "open")
              | "delete"      (removes the item; screenshot files are kept)
       -> 200 {ok:true, project_id, revision, items:[...]}
          ``items`` is the full updated item list.  Every item includes
          ``id/type/status/film_revision/time`` plus its existing optional
          fields (``clip_id/time_range/geometry/text/screenshot/resource_snapshot``).
          Items stored without ``status`` normalize to ``"open"``.

  Mutations are allowed only for items whose ``film_revision`` equals the
  current FilmDocument revision; items from historical revisions are read-only
  (REVIEW_ITEM_READ_ONLY).  All errors return {ok:false, code, error}:
    400 PROJECT_ID_REQUIRED / INVALID_FILM_REQUEST / INVALID_REQUEST_SIZE / INVALID_JSON
    422 INVALID_REVIEW_REQUEST  malformed action/item_id/text/expected_revision
    422 INVALID_REVIEW_STATE    bad item_id/text/status or corrupt/unsafe state
    404 REVIEW_ITEM_NOT_FOUND
    409 REVISION_CONFLICT       (+ advisory ``revision`` = current film revision)
    409 FILM_NOT_INITIALIZED    (+ advisory ``revision: null``)
    409 REVIEW_ITEM_READ_ONLY   (historical-revision item, immutable)
    409 REVIEW_STATE_UNSAFE / REVIEW_PATH_UNSAFE (safety fail-closed)
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from PIL import Image

from video_director import film_document as fd
from video_director import film_render
from video_director import project_lock as project_lock_mod
from video_director import project_review_state as review_state
from webui import server as web_server

PROJECT_ID = "p1"

FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style></head>
<body><section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,4" at="0"
 style="left:0px;top:0px;width:160px;height:90px">
</section></body></html>'''


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha_file(path: Path) -> str:
    return _sha(path.read_bytes())


def _storage(tmp_path, monkeypatch) -> Path:
    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    return storage


def _project(storage: Path, project_id: str = PROJECT_ID, *, film: str | None = FILM) -> Path:
    project = storage / project_id
    project.mkdir(parents=True, exist_ok=True)
    if film is not None:
        (project / "film.html").write_text(film, encoding="utf-8")
    (project / "img").mkdir(exist_ok=True)
    Image.new("RGB", (160, 90), (200, 40, 40)).save(project / "img" / "p.png")
    return project


def _png_bytes(color=(30, 120, 200)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 18), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _capture_factory(png_bytes: bytes):
    digest = _sha(png_bytes)

    def capture(project_id, expected_revision, time, *, clip_id=None):
        return {
            "ok": True,
            "project_id": project_id,
            "revision": expected_revision,
            "time": time,
            "duration": 4.0,
            "png_bytes": png_bytes,
            "sha256": digest,
            "resource_snapshot": {
                "resource_count": 1,
                "resources": [{"asset_id": "img/p.png"}],
            },
            "active_clip_id": clip_id or "i1",
            "active_clip_kind": "img",
            "active_clip_title": None,
            "active_clips": [],
            "sample_times": [time],
            "determinism_status": "PASS",
        }

    return capture


def _annotation(item_id: str, revision: str, *, time: float = 2.0) -> dict:
    return {
        "id": item_id,
        "type": "annotation",
        "film_revision": revision,
        "clip_id": "i1",
        "time": time,
        "geometry": {"kind": "rect", "x": 0.125, "y": 0.25,
                     "width": 0.25, "height": 0.125},
    }


def _comment(item_id: str, revision: str, *, text: str = "  需要复核这一帧  ") -> dict:
    # Text-only item: geometry would trigger the Chromium capture path.
    return {
        "id": item_id,
        "type": "comment",
        "film_revision": revision,
        "clip_id": "i1",
        "time": 2.5,
        "time_range": [2.0, 3.0],
        "text": text,
    }


def _add_annotation(pid: str, revision: str, item_id: str, png_bytes: bytes) -> dict:
    return review_state.create_review_item_for_revision(
        pid, revision, _annotation(item_id, revision),
        capture_frame=_capture_factory(png_bytes))["item"]


def _add_comment(pid: str, revision: str, item_id: str, *, text: str = "需要复核这一帧") -> dict:
    return review_state.create_review_item_for_revision(
        pid, revision, _comment(item_id, revision, text=text))["item"]


def _state_path(project: Path) -> Path:
    return project / review_state.REVIEW_STATE_REF


def _tree_snapshot(root: Path) -> list[tuple[str, str, str]]:
    if not root.exists():
        return []
    out: list[tuple[str, str, str]] = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        try:
            info = path.lstat()
        except OSError:
            continue
        if os.path.islink(str(path)) or bool(
                int(getattr(info, "st_file_attributes", 0) or 0) & 0x400):
            out.append((rel, "link", ""))
        elif path.is_dir():
            out.append((rel, "dir", ""))
        elif path.is_file():
            out.append((rel, "file", _sha_file(path)))
        else:
            out.append((rel, "other", ""))
    return out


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


def _bump_revision(pid: str, old_revision: str) -> str:
    changed = fd.edit_project_film(
        pid, old_revision,
        [{"op": "set", "clip": "i1", "field": "at", "value": "0.5"}],
        require_base=True, source="review-mutation-test",
    )
    assert changed.get("ok") is True, changed
    new_revision = fd.read_project_film(pid)["rev"]
    assert new_revision != old_revision
    return new_revision


def _rewrite_film_revision(storage: Path, project_id: str) -> str:
    """Change one clip attribute and return the new revision (caller holds lock)."""
    film_path = storage / project_id / "film.html"
    document = fd.parse_film(film_path.read_text(encoding="utf-8"))
    for track in document["tracks"]:
        for clip in track["clips"]:
            if "at" in clip.get("attrs", {}):
                clip["attrs"]["at"] = "0.25"
                text = fd.serialize_film(document)
                film_path.write_text(text, encoding="utf-8")
                return fd.revision_of(text)
    raise AssertionError("film has no clip with an at attribute")


def _request(base_url: str, path: str, *, method: str = "GET", payload: dict | None = None):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request = Request(
        base_url + path,
        data=body,
        headers={"Content-Type": "application/json"} if body is not None else {},
        method=method,
    )
    try:
        with urlopen(request, timeout=90) as response:
            raw = response.read()
            return response.status, json.loads(raw.decode("utf-8")) if raw else {}
    except HTTPError as response:
        raw = response.read()
        return response.code, json.loads(raw.decode("utf-8")) if raw else {}


@contextmanager
def _running_server(tmp_path, monkeypatch):
    root = tmp_path / "composer"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(root))
    monkeypatch.setattr(web_server, "STORAGE", root.parent)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield root, f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def _post_item(base: str, payload: dict) -> tuple[int, dict]:
    return _request(base, "/api/editor/film/review-item", method="POST", payload=payload)


# ---------------------------------------------------------------------------
# Schema: optional status, legacy compatibility, round-trip
# ---------------------------------------------------------------------------

def test_legacy_item_without_status_reads_as_open_and_round_trips(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    reviews = project / ".video-director" / "reviews"
    reviews.mkdir(parents=True)
    raw_items = [_comment("legacy-1", "rev-1"), _annotation("legacy-2", "rev-1")]
    raw_items[1]["status"] = "resolved"
    raw_payload = {"schema": review_state.REVIEW_STATE_SCHEMA, "items": raw_items}
    state_path = _state_path(project)
    state_path.write_text(json.dumps(raw_payload), encoding="utf-8")
    raw_sha = _sha_file(state_path)

    state = review_state.read_review_state(PROJECT_ID)

    assert state["items"][0]["status"] == "open"
    assert state["items"][1]["status"] == "resolved"
    assert review_state.validate_review_state(PROJECT_ID, state) == state
    # Reading never rewrites a legacy file.
    assert _sha_file(state_path) == raw_sha

    saved = review_state.save_review_state(PROJECT_ID, state)
    assert saved["items"][0]["status"] == "open"
    assert review_state.read_review_state(PROJECT_ID) == saved


@pytest.mark.parametrize("status", ["done", "OPEN", "", 1, True, None, []])
def test_review_item_status_validation_rejects_invalid_values(tmp_path, monkeypatch, status):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    item = _comment("bad-status", "rev-1")
    item["status"] = status

    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.save_review_state(PROJECT_ID, {
            "schema": review_state.REVIEW_STATE_SCHEMA, "items": [item]})

    assert raised.value.code == "INVALID_REVIEW_STATE"
    assert not _state_path(project).exists()


def test_create_defaults_status_open_and_preserves_explicit_status(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project(storage)
    revision = fd.read_project_film(PROJECT_ID)["rev"]

    first = review_state.create_review_item_for_revision(
        PROJECT_ID, revision, _comment("c-1", revision))
    assert first["item"]["status"] == "open"

    explicit = _comment("c-2", revision, text="已处理")
    explicit["status"] = "resolved"
    second = review_state.create_review_item_for_revision(PROJECT_ID, revision, explicit)
    assert second["item"]["status"] == "resolved"
    assert [item["status"] for item in review_state.read_review_state(PROJECT_ID)["items"]] == [
        "open", "resolved"]


# ---------------------------------------------------------------------------
# Direct service mutations
# ---------------------------------------------------------------------------

def test_resolve_and_reopen_persist_status_without_touching_film_or_siblings(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    revision = fd.read_project_film(PROJECT_ID)["rev"]
    _add_annotation(PROJECT_ID, revision, "a-1", _png_bytes())
    _add_comment(PROJECT_ID, revision, "c-1")
    film_before = _sha_file(project / "film.html")
    shots_before = sorted(p.relative_to(project).as_posix()
                          for p in (project / review_state.REVIEWS_REL / "screenshots").iterdir())

    resolved = review_state.set_review_item_status_for_revision(
        PROJECT_ID, revision, "a-1", "resolved")

    assert resolved["revision"] == revision
    assert resolved["item"]["status"] == "resolved"
    assert resolved["item"]["id"] == "a-1"
    assert [item["status"] for item in resolved["state"]["items"]] == ["resolved", "open"]
    assert review_state.read_review_state(PROJECT_ID) == resolved["state"]
    assert _sha_file(project / "film.html") == film_before
    assert sorted(p.relative_to(project).as_posix()
                  for p in (project / review_state.REVIEWS_REL / "screenshots").iterdir()) == shots_before

    reopened = review_state.set_review_item_status_for_revision(
        PROJECT_ID, revision, "a-1", "open")
    assert reopened["item"]["status"] == "open"
    assert review_state.read_review_state(PROJECT_ID)["items"][0]["status"] == "open"

    state_before = _state_path(project).read_bytes()
    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.set_review_item_status_for_revision(PROJECT_ID, revision, "a-1", "done")
    assert raised.value.code == "INVALID_REVIEW_STATE"
    assert _state_path(project).read_bytes() == state_before


def test_update_text_valid_invalid_and_too_long(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    revision = fd.read_project_film(PROJECT_ID)["rev"]
    _add_comment(PROJECT_ID, revision, "c-1", text="旧文本")
    _add_annotation(PROJECT_ID, revision, "a-1", _png_bytes())
    state_before = _state_path(project).read_bytes()

    updated = review_state.update_review_item_for_revision(
        PROJECT_ID, revision, "c-1", text="  新文本  ")
    assert updated["item"]["text"] == "新文本"
    persisted = review_state.read_review_state(PROJECT_ID)["items"]
    assert persisted[0]["text"] == "新文本"
    assert persisted[0]["time_range"] == [2.0, 3.0]
    assert persisted[0]["clip_id"] == "i1"
    assert persisted[0]["status"] == "open"

    # Exactly MAX_TEXT is accepted; MAX_TEXT + 1 is rejected without writing.
    boundary = review_state.update_review_item_for_revision(
        PROJECT_ID, revision, "c-1", text="x" * review_state.MAX_TEXT)
    assert len(boundary["item"]["text"]) == review_state.MAX_TEXT
    state_after_boundary = _state_path(project).read_bytes()
    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.update_review_item_for_revision(
            PROJECT_ID, revision, "c-1", text="x" * (review_state.MAX_TEXT + 1))
    assert raised.value.code == "INVALID_REVIEW_STATE"
    assert _state_path(project).read_bytes() == state_after_boundary

    # Clearing text is valid for annotation but invalid for comment/question.
    cleared = review_state.update_review_item_for_revision(
        PROJECT_ID, revision, "a-1", text="标注备注")
    assert cleared["item"]["text"] == "标注备注"
    assert cleared["item"]["geometry"] == {
        "kind": "rect", "x": 0.125, "y": 0.25, "width": 0.25, "height": 0.125}
    assert "screenshot" in cleared["item"]
    annotation_cleared = review_state.update_review_item_for_revision(
        PROJECT_ID, revision, "a-1", text=None)
    assert "text" not in annotation_cleared["item"]
    assert annotation_cleared["item"]["geometry"] == cleared["item"]["geometry"]
    state_before_invalid = _state_path(project).read_bytes()
    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.update_review_item_for_revision(
            PROJECT_ID, revision, "c-1", text=None)
    assert raised.value.code == "INVALID_REVIEW_STATE"
    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.update_review_item_for_revision(PROJECT_ID, revision, "c-1", text=123)
    assert raised.value.code == "INVALID_REVIEW_STATE"
    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.update_review_item_for_revision(
            PROJECT_ID, revision, "bad id!", text="ok")
    assert raised.value.code == "INVALID_REVIEW_STATE"
    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.update_review_item_for_revision(PROJECT_ID, "  ", "c-1", text="ok")
    assert raised.value.code == "EXPECTED_REVISION_REQUIRED"
    assert _state_path(project).read_bytes() == state_before_invalid
    assert state_before_invalid != state_before


def test_delete_removes_only_target_and_keeps_screenshots(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    revision = fd.read_project_film(PROJECT_ID)["rev"]
    png_shared = _png_bytes((10, 20, 30))
    png_other = _png_bytes((40, 50, 60))
    a1 = _add_annotation(PROJECT_ID, revision, "a-1", png_shared)
    a2 = _add_annotation(PROJECT_ID, revision, "a-2", png_shared)
    a3 = _add_annotation(PROJECT_ID, revision, "a-3", png_other)
    assert a3["screenshot"] != a1["screenshot"]
    _add_comment(PROJECT_ID, revision, "c-1")
    assert a1["screenshot"] == a2["screenshot"]
    film_before = _sha_file(project / "film.html")
    shots_dir = project / review_state.REVIEWS_REL / "screenshots"
    shots_before = {p.name: p.read_bytes() for p in shots_dir.iterdir()}
    assert len(shots_before) == 2

    deleted = review_state.delete_review_item_for_revision(PROJECT_ID, revision, "a-2")

    assert deleted["revision"] == revision
    assert deleted["item"] is None
    assert [item["id"] for item in deleted["state"]["items"]] == ["a-1", "a-3", "c-1"]
    assert [item["id"] for item in review_state.read_review_state(PROJECT_ID)["items"]] == [
        "a-1", "a-3", "c-1"]
    assert {p.name: p.read_bytes() for p in shots_dir.iterdir()} == shots_before
    assert _sha_file(project / "film.html") == film_before
    # The surviving item sharing the deleted item's screenshot still verifies.
    packet = review_state.read_review_evidence_packet(PROJECT_ID, revision, "a-1")
    assert packet["png_bytes"] == png_shared
    assert packet["screenshot"]["path"] == a1["screenshot"]["path"]

    # Deleting the last referrer still keeps the content-addressed file.
    review_state.delete_review_item_for_revision(PROJECT_ID, revision, "a-1")
    review_state.delete_review_item_for_revision(PROJECT_ID, revision, "a-3")
    assert sorted(shots_before) == sorted(p.name for p in shots_dir.iterdir())
    assert _sha_file(project / "film.html") == film_before

    state_before = _state_path(project).read_bytes()
    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.delete_review_item_for_revision(PROJECT_ID, revision, "a-1")
    assert raised.value.code == "REVIEW_ITEM_NOT_FOUND"
    assert _state_path(project).read_bytes() == state_before


@pytest.mark.parametrize("operation", ["update_text", "resolve", "reopen", "delete"])
def test_stale_revision_conflict_leaves_state_and_film_untouched(
        tmp_path, monkeypatch, operation):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    revision = fd.read_project_film(PROJECT_ID)["rev"]
    _add_comment(PROJECT_ID, revision, "c-1")
    _add_annotation(PROJECT_ID, revision, "a-1", _png_bytes())
    # Remove lock byproducts so pre-lock rejection can assert none are recreated.
    shutil.rmtree(project / "plans", ignore_errors=True)
    tree_before = _tree_snapshot(project)
    film_before = _sha_file(project / "film.html")

    def run(expected: str):
        if operation == "update_text":
            return review_state.update_review_item_for_revision(
                PROJECT_ID, expected, "c-1", text="改")
        if operation == "resolve":
            return review_state.set_review_item_status_for_revision(
                PROJECT_ID, expected, "c-1", "resolved")
        if operation == "reopen":
            return review_state.set_review_item_status_for_revision(
                PROJECT_ID, expected, "c-1", "open")
        return review_state.delete_review_item_for_revision(PROJECT_ID, expected, "c-1")

    with pytest.raises(review_state.ReviewStateError) as raised:
        run("0" * 40)
    assert raised.value.code == "REVISION_CONFLICT"
    assert _tree_snapshot(project) == tree_before
    assert not (project / "plans").exists()
    assert _sha_file(project / "film.html") == film_before

    # A real FilmDocument edit makes the previous revision stale as well.
    new_revision = _bump_revision(PROJECT_ID, revision)
    tree_after_edit = _tree_snapshot(project)
    with pytest.raises(review_state.ReviewStateError) as raised:
        run(revision)
    assert raised.value.code == "REVISION_CONFLICT"
    assert _tree_snapshot(project) == tree_after_edit
    assert fd.read_project_film(PROJECT_ID)["rev"] == new_revision


def test_historical_revision_item_is_read_only(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    old_revision = fd.read_project_film(PROJECT_ID)["rev"]
    _add_annotation(PROJECT_ID, old_revision, "old-annotation", _png_bytes())
    _add_comment(PROJECT_ID, old_revision, "old-comment")
    new_revision = _bump_revision(PROJECT_ID, old_revision)
    _add_comment(PROJECT_ID, new_revision, "new-comment")
    tree_before = _tree_snapshot(project)
    film_before = _sha_file(project / "film.html")

    operations = [
        lambda: review_state.update_review_item_for_revision(
            PROJECT_ID, new_revision, "old-comment", text="改历史"),
        lambda: review_state.set_review_item_status_for_revision(
            PROJECT_ID, new_revision, "old-comment", "resolved"),
        lambda: review_state.set_review_item_status_for_revision(
            PROJECT_ID, new_revision, "old-annotation", "resolved"),
        lambda: review_state.delete_review_item_for_revision(
            PROJECT_ID, new_revision, "old-annotation"),
    ]
    for operation in operations:
        with pytest.raises(review_state.ReviewStateError) as raised:
            operation()
        assert raised.value.code == "REVIEW_ITEM_READ_ONLY"
        assert _tree_snapshot(project) == tree_before
        assert _sha_file(project / "film.html") == film_before

    # The current-revision item remains mutable.
    updated = review_state.set_review_item_status_for_revision(
        PROJECT_ID, new_revision, "new-comment", "resolved")
    assert updated["item"]["status"] == "resolved"
    statuses = {item["id"]: item["status"] for item in updated["state"]["items"]}
    assert statuses == {"old-annotation": "open", "old-comment": "open",
                        "new-comment": "resolved"}


def test_missing_item_and_uninitialized_project_leave_no_side_effects(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    uninit = _project(storage, "uninit", film=None)
    tree_uninit = _tree_snapshot(uninit)
    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.set_review_item_status_for_revision(
            "uninit", "0" * 40, "c-1", "resolved")
    assert raised.value.code == "FILM_NOT_INITIALIZED"
    assert _tree_snapshot(uninit) == tree_uninit
    assert not (uninit / ".video-director").exists()
    assert not (uninit / "plans").exists()

    project = _project(storage)
    film_before = _sha_file(project / "film.html")
    tree_before = _tree_snapshot(project)
    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.delete_review_item_for_revision(
            PROJECT_ID, "0" * 40, "missing")
    # Stale revision wins over missing item, and creates nothing.
    assert raised.value.code == "REVISION_CONFLICT"
    assert _tree_snapshot(project) == tree_before

    revision = fd.read_project_film(PROJECT_ID)["rev"]
    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.delete_review_item_for_revision(PROJECT_ID, revision, "missing")
    assert raised.value.code == "REVIEW_ITEM_NOT_FOUND"
    assert _tree_snapshot(project) == tree_before
    assert not (project / ".video-director").exists()
    assert not (project / "plans").exists()
    assert _sha_file(project / "film.html") == film_before


def test_corrupt_state_and_tampered_screenshot_fail_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    revision = fd.read_project_film(PROJECT_ID)["rev"]
    created = _add_annotation(PROJECT_ID, revision, "a-1", _png_bytes())
    film_before = _sha_file(project / "film.html")
    state_path = _state_path(project)
    state_before = state_path.read_bytes()

    shot_path = project / review_state.REVIEWS_REL / created["screenshot"]["path"]
    shot_path.write_bytes(b"tampered-png")
    tree_tampered = _tree_snapshot(project)
    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.set_review_item_status_for_revision(
            PROJECT_ID, revision, "a-1", "resolved")
    assert raised.value.code == "INVALID_REVIEW_STATE"
    assert state_path.read_bytes() == state_before
    assert _tree_snapshot(project) == tree_tampered
    assert _sha_file(project / "film.html") == film_before

    state_path.write_text("{broken", encoding="utf-8")
    broken_tree = _tree_snapshot(project)
    for call in (
        lambda: review_state.update_review_item_for_revision(
            PROJECT_ID, revision, "a-1", text="x"),
        lambda: review_state.set_review_item_status_for_revision(
            PROJECT_ID, revision, "a-1", "resolved"),
        lambda: review_state.delete_review_item_for_revision(PROJECT_ID, revision, "a-1"),
    ):
        with pytest.raises(review_state.ReviewStateError) as raised:
            call()
        assert raised.value.code == "INVALID_REVIEW_STATE"
        assert _tree_snapshot(project) == broken_tree
    assert _sha_file(project / "film.html") == film_before


def test_project_root_junction_is_rejected_by_mutations(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    target = _project(storage, "target")
    revision = fd.read_project_film("target")["rev"]
    _add_comment("target", revision, "c-1")
    alias = storage / "alias"
    if not _make_directory_link(alias, target):
        pytest.skip("directory links are unavailable on this runner")
    tree_before = _tree_snapshot(target)

    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.set_review_item_status_for_revision(
            "alias", revision, "c-1", "resolved")
    assert raised.value.code == "REVIEW_PATH_UNSAFE"
    assert _tree_snapshot(target) == tree_before


# ---------------------------------------------------------------------------
# Real HTTP API tests (ThreadingHTTPServer)
# ---------------------------------------------------------------------------

def test_http_resolve_reopen_update_delete_roundtrip(tmp_path, monkeypatch):
    png = _png_bytes()
    with _running_server(tmp_path, monkeypatch) as (root, base):
        project = _project(root)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        film_before = _sha_file(project / "film.html")
        monkeypatch.setattr(film_render, "capture_film_frame", _capture_factory(png))

        status, created = _post_item(base, {
            "project_id": PROJECT_ID,
            "expected_revision": revision,
            "item": _annotation("rv-1", revision),
        })
        assert status == 200, created
        assert created["ok"] is True
        assert created["item"]["status"] == "open"
        assert created["item"]["film_revision"] == revision
        assert created["item"]["geometry"] == {
            "kind": "rect", "x": 0.125, "y": 0.25, "width": 0.25, "height": 0.125}
        shot_path = project / review_state.REVIEWS_REL / created["item"]["screenshot"]["path"]
        shot_bytes = shot_path.read_bytes()
        assert _sha(shot_bytes) == created["item"]["screenshot"]["sha256"]

        status, comment = _post_item(base, {
            "project_id": PROJECT_ID,
            "expected_revision": revision,
            "item": _comment("c-1", revision),
        })
        assert status == 200, comment
        assert comment["item"]["status"] == "open"
        assert comment["item"]["text"] == "需要复核这一帧"
        assert len(comment["items"]) == 2

        # resolve -> {ok, project_id, revision, items}
        status, body = _post_item(base, {
            "project_id": PROJECT_ID, "expected_revision": revision,
            "action": "resolve", "item_id": "rv-1",
        })
        assert status == 200, body
        assert set(body) == {"ok", "project_id", "revision", "items"}
        assert body["project_id"] == PROJECT_ID and body["revision"] == revision
        items = {item["id"]: item for item in body["items"]}
        assert items["rv-1"]["status"] == "resolved"
        assert items["c-1"]["status"] == "open"
        assert items["rv-1"]["screenshot"] == created["item"]["screenshot"]
        assert items["rv-1"]["geometry"] == created["item"]["geometry"]
        assert items["rv-1"]["clip_id"] == "i1"
        assert items["rv-1"]["time"] == 2.0

        status, snapshot = _request(
            base, f"/api/editor/film/review-state?project_id={PROJECT_ID}")
        assert status == 200
        assert {item["id"]: item["status"] for item in snapshot["state"]["items"]} == {
            "rv-1": "resolved", "c-1": "open"}

        # resolve is idempotent; reopen flips back to open.
        status, again = _post_item(base, {
            "project_id": PROJECT_ID, "expected_revision": revision,
            "action": "resolve", "item_id": "rv-1",
        })
        assert status == 200, again
        status, reopened = _post_item(base, {
            "project_id": PROJECT_ID, "expected_revision": revision,
            "action": "reopen", "item_id": "rv-1",
        })
        assert status == 200, reopened
        assert {item["id"]: item["status"] for item in reopened["items"]}["rv-1"] == "open"

        # update_text trims and keeps every other field.
        status, updated = _post_item(base, {
            "project_id": PROJECT_ID, "expected_revision": revision,
            "action": "update_text", "item_id": "c-1", "text": "  已修改  ",
        })
        assert status == 200, updated
        updated_items = {item["id"]: item for item in updated["items"]}
        assert updated_items["c-1"]["text"] == "已修改"
        assert updated_items["c-1"]["time_range"] == [2.0, 3.0]
        assert updated_items["c-1"]["clip_id"] == "i1"

        status, annotated = _post_item(base, {
            "project_id": PROJECT_ID, "expected_revision": revision,
            "action": "update_text", "item_id": "rv-1", "text": "标注备注",
        })
        assert status == 200, annotated
        annotated_item = {item["id"]: item for item in annotated["items"]}["rv-1"]
        assert annotated_item["text"] == "标注备注"
        assert annotated_item["geometry"] == created["item"]["geometry"]
        assert annotated_item["screenshot"] == created["item"]["screenshot"]
        assert annotated_item["status"] == "open"

        # delete removes the item but keeps the content-addressed screenshot.
        status, deleted = _post_item(base, {
            "project_id": PROJECT_ID, "expected_revision": revision,
            "action": "delete", "item_id": "rv-1",
        })
        assert status == 200, deleted
        assert [item["id"] for item in deleted["items"]] == ["c-1"]
        assert shot_path.read_bytes() == shot_bytes
        status, snapshot = _request(
            base, f"/api/editor/film/review-state?project_id={PROJECT_ID}")
        assert [item["id"] for item in snapshot["state"]["items"]] == ["c-1"]

        status, missing = _post_item(base, {
            "project_id": PROJECT_ID, "expected_revision": revision,
            "action": "delete", "item_id": "rv-1",
        })
        assert status == 404, missing
        assert missing["code"] == "REVIEW_ITEM_NOT_FOUND"
        assert _sha_file(project / "film.html") == film_before
        assert fd.read_project_film(PROJECT_ID)["rev"] == revision


def test_http_mutation_validation_and_error_mapping(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch) as (root, base):
        project = _project(root)
        old_revision = fd.read_project_film(PROJECT_ID)["rev"]
        _add_comment(PROJECT_ID, old_revision, "c-1")
        new_revision = _bump_revision(PROJECT_ID, old_revision)
        film_before = _sha_file(project / "film.html")

        # Stale revision conflicts with advisory current revision and no writes.
        tree_before = _tree_snapshot(project)
        status, body = _post_item(base, {
            "project_id": PROJECT_ID, "expected_revision": old_revision,
            "action": "resolve", "item_id": "c-1",
        })
        assert status == 409, body
        assert body["ok"] is False and body["code"] == "REVISION_CONFLICT"
        assert body["revision"] == new_revision
        assert _tree_snapshot(project) == tree_before

        # Historical-revision item is read-only.
        status, body = _post_item(base, {
            "project_id": PROJECT_ID, "expected_revision": new_revision,
            "action": "resolve", "item_id": "c-1",
        })
        assert status == 409, body
        assert body["code"] == "REVIEW_ITEM_READ_ONLY"
        assert _tree_snapshot(project) == tree_before

        status, created = _post_item(base, {
            "project_id": PROJECT_ID, "expected_revision": new_revision,
            "item": _comment("c-2", new_revision, text="当前版本"),
        })
        assert status == 200, created
        tree_current = _tree_snapshot(project)

        status, body = _post_item(base, {
            "project_id": PROJECT_ID, "expected_revision": new_revision,
            "action": "resolve", "item_id": "missing-id",
        })
        assert status == 404, body
        assert body["code"] == "REVIEW_ITEM_NOT_FOUND"
        assert _tree_snapshot(project) == tree_current

        malformed = [
            ({"project_id": PROJECT_ID, "expected_revision": new_revision,
              "action": "archive", "item_id": "c-2"}, 422, "INVALID_REVIEW_REQUEST"),
            ({"project_id": PROJECT_ID, "expected_revision": new_revision,
              "action": 5, "item_id": "c-2"}, 422, "INVALID_REVIEW_REQUEST"),
            ({"project_id": PROJECT_ID, "expected_revision": new_revision,
              "action": None, "item_id": "c-2"}, 422, "INVALID_REVIEW_REQUEST"),
            ({"project_id": PROJECT_ID, "expected_revision": new_revision,
              "action": "resolve"}, 422, "INVALID_REVIEW_REQUEST"),
            ({"project_id": PROJECT_ID, "expected_revision": new_revision,
              "action": "resolve", "item_id": "   "}, 422, "INVALID_REVIEW_REQUEST"),
            ({"project_id": PROJECT_ID, "expected_revision": new_revision,
              "action": "resolve", "item_id": 7}, 422, "INVALID_REVIEW_REQUEST"),
            ({"project_id": PROJECT_ID,
              "action": "resolve", "item_id": "c-2"}, 422, "INVALID_REVIEW_REQUEST"),
            ({"project_id": PROJECT_ID, "expected_revision": "",
              "action": "resolve", "item_id": "c-2"}, 422, "INVALID_REVIEW_REQUEST"),
            ({"project_id": PROJECT_ID, "expected_revision": 123,
              "action": "resolve", "item_id": "c-2"}, 422, "INVALID_REVIEW_REQUEST"),
            ({"project_id": PROJECT_ID, "expected_revision": new_revision,
              "action": "update_text", "item_id": "c-2"}, 422, "INVALID_REVIEW_REQUEST"),
            ({"project_id": PROJECT_ID, "expected_revision": new_revision,
              "action": "update_text", "item_id": "c-2", "text": 5},
             422, "INVALID_REVIEW_REQUEST"),
            ({"project_id": PROJECT_ID, "expected_revision": new_revision,
              "action": "update_text", "item_id": "c-2", "text": True},
             422, "INVALID_REVIEW_REQUEST"),
            ({"project_id": PROJECT_ID, "expected_revision": new_revision,
              "action": "resolve", "item_id": "c-2", "text": "x"},
             422, "INVALID_REVIEW_REQUEST"),
            ({"project_id": PROJECT_ID, "expected_revision": new_revision,
              "action": "delete", "item_id": "c-2", "text": "x"},
             422, "INVALID_REVIEW_REQUEST"),
            ({"project_id": PROJECT_ID, "expected_revision": new_revision,
              "action": "update_text", "item_id": "c-2",
              "text": "x" * (review_state.MAX_TEXT + 1)}, 422, "INVALID_REVIEW_STATE"),
            ({"project_id": PROJECT_ID, "expected_revision": new_revision,
              "action": "resolve", "item_id": "bad id!"}, 422, "INVALID_REVIEW_STATE"),
        ]
        for payload, expected_status, expected_code in malformed:
            status, body = _post_item(base, payload)
            assert status == expected_status, (payload, status, body)
            assert body["ok"] is False
            assert body["code"] == expected_code, (payload, body)
            assert _tree_snapshot(project) == tree_current
            assert _sha_file(project / "film.html") == film_before

        # Missing/invalid project_id keep the global handler behavior.
        status, body = _post_item(base, {
            "expected_revision": new_revision, "action": "resolve", "item_id": "c-2"})
        assert status == 400 and body["code"] == "PROJECT_ID_REQUIRED", body
        status, body = _post_item(base, {
            "project_id": "../escape", "expected_revision": new_revision,
            "action": "resolve", "item_id": "c-2"})
        assert status == 400 and body["code"] == "INVALID_FILM_REQUEST", body

        # Uninitialized project -> 409 with advisory revision null, no writes.
        uninit = _project(root, "uninit", film=None)
        uninit_tree = _tree_snapshot(uninit)
        status, body = _post_item(base, {
            "project_id": "uninit", "expected_revision": new_revision,
            "action": "resolve", "item_id": "c-2",
        })
        assert status == 409, body
        assert body["code"] == "FILM_NOT_INITIALIZED"
        assert body["revision"] is None
        assert _tree_snapshot(uninit) == uninit_tree
        assert _sha_file(project / "film.html") == film_before


def test_http_create_path_without_action_is_unchanged(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch) as (root, base):
        project = _project(root)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        film_before = _sha_file(project / "film.html")

        status, body = _post_item(base, {
            "project_id": PROJECT_ID,
            "expected_revision": revision,
            "item": _comment("c-1", revision),
        })
        assert status == 200, body
        assert body["ok"] is True
        assert set(body) == {"ok", "project_id", "revision", "item", "items"}
        assert body["item"]["id"] == "c-1"
        assert body["item"]["status"] == "open"
        assert "screenshot" not in body["item"]
        assert len(body["items"]) == 1

        # Legacy create validation behavior is preserved.
        status, body = _post_item(base, {"project_id": PROJECT_ID, "item": {}})
        assert status == 400 and body["code"] == "INVALID_REVIEW_REQUEST", body
        status, body = _post_item(base, {
            "project_id": PROJECT_ID,
            "expected_revision": revision,
            "item": {**_comment("c-2", revision), "status": "done"},
        })
        assert status == 422 and body["code"] == "INVALID_REVIEW_STATE", body
        assert len(review_state.read_review_state(PROJECT_ID)["items"]) == 1
        assert _sha_file(project / "film.html") == film_before


def test_http_mutation_revision_check_and_write_share_one_lock(tmp_path, monkeypatch):
    editor_inside = threading.Event()
    release_editor = threading.Event()
    lock_attempted = threading.Event()
    post_done = threading.Event()

    with _running_server(tmp_path, monkeypatch) as (root, base):
        project_id = "lock-project"
        project = _project(root, project_id)
        old_revision = fd.read_project_film(project_id)["rev"]
        _add_comment(project_id, old_revision, "c-1")
        before_items = review_state.read_review_state(project_id)["items"]
        film_before_edit = _sha_file(project / "film.html")
        real_module_lock = review_state.project_lock

        def tracking_lock(pid):
            lock_attempted.set()
            return real_module_lock(pid)

        monkeypatch.setattr(review_state, "project_lock", tracking_lock)

        def editor():
            with project_lock_mod.project_lock(project_id):
                editor_inside.set()
                assert release_editor.wait(15)
                _rewrite_film_revision(root, project_id)

        result: dict = {}

        def mutate():
            result["value"] = _post_item(base, {
                "project_id": project_id, "expected_revision": old_revision,
                "action": "resolve", "item_id": "c-1",
            })
            post_done.set()

        editor_thread = threading.Thread(target=editor, daemon=True)
        editor_thread.start()
        assert editor_inside.wait(10), "editor never took the project lock"
        post_thread = threading.Thread(target=mutate, daemon=True)
        post_thread.start()
        assert lock_attempted.wait(10), "mutation POST never reached project_lock"
        assert not post_done.is_set(), (
            "mutation POST completed while the FilmDocument writer held the lock")
        release_editor.set()
        editor_thread.join(timeout=20)
        post_thread.join(timeout=20)
        assert not editor_thread.is_alive()
        assert not post_thread.is_alive(), "mutation POST deadlocked on the project lock"

        status, body = result["value"]
        assert status == 409, (status, body)
        assert body["code"] == "REVISION_CONFLICT"
        assert body["revision"] == fd.read_project_film(project_id)["rev"]
        assert review_state.read_review_state(project_id)["items"] == before_items
        assert fd.read_project_film(project_id)["rev"] != old_revision
        assert _sha_file(project / "film.html") != film_before_edit


def test_http_concurrent_mutations_and_creates_preserve_all_items(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch) as (root, base):
        project = _project(root)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        film_before = _sha_file(project / "film.html")
        for index in range(8):
            _add_comment(PROJECT_ID, revision, f"a{index}", text=f"初始 {index}")

        operations = [
            ("resolve", "a0", None),
            ("resolve", "a1", None),
            ("resolve", "a6", None),
            ("update_text", "a2", "更新 2"),
            ("update_text", "a3", "更新 3"),
            ("delete", "a4", None),
            ("delete", "a5", None),
            ("create", "n0", None),
            ("create", "n1", None),
        ]

        def run(operation):
            action, item_id, text = operation
            if action == "create":
                return _post_item(base, {
                    "project_id": PROJECT_ID, "expected_revision": revision,
                    "item": _comment(item_id, revision, text=f"并发新增 {item_id}"),
                })
            payload = {"project_id": PROJECT_ID, "expected_revision": revision,
                       "action": action, "item_id": item_id}
            if text is not None:
                payload["text"] = text
            return _post_item(base, payload)

        with ThreadPoolExecutor(max_workers=len(operations)) as pool:
            results = list(pool.map(run, operations))
        assert [status for status, _body in results] == [200] * len(operations), results

        persisted = review_state.read_review_state(PROJECT_ID)["items"]
        by_id = {item["id"]: item for item in persisted}
        assert set(by_id) == {"a0", "a1", "a2", "a3", "a6", "a7", "n0", "n1"}
        assert len(persisted) == 8
        assert {item_id: by_id[item_id]["status"] for item_id in ("a0", "a1", "a6")} == {
            "a0": "resolved", "a1": "resolved", "a6": "resolved"}
        assert by_id["a2"]["text"] == "更新 2"
        assert by_id["a3"]["text"] == "更新 3"
        assert by_id["n0"]["status"] == "open" and by_id["n1"]["status"] == "open"
        assert _sha_file(project / "film.html") == film_before


def test_http_corrupt_state_and_unsafe_path_fail_closed(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch) as (root, base):
        project = _project(root)
        revision = fd.read_project_film(PROJECT_ID)["rev"]
        _add_comment(PROJECT_ID, revision, "c-1")
        state_path = _state_path(project)
        state_path.write_text("{broken", encoding="utf-8")
        film_before = _sha_file(project / "film.html")
        tree_before = _tree_snapshot(project)

        status, body = _post_item(base, {
            "project_id": PROJECT_ID, "expected_revision": revision,
            "action": "resolve", "item_id": "c-1",
        })
        assert status == 422, body
        assert body["code"] == "INVALID_REVIEW_STATE"
        assert _tree_snapshot(project) == tree_before
        assert _sha_file(project / "film.html") == film_before

        target = _project(root, "target")
        target_revision = fd.read_project_film("target")["rev"]
        _add_comment("target", target_revision, "c-1")
        alias = root / "alias"
        if not _make_directory_link(alias, target):
            pytest.skip("directory links are unavailable on this runner")
        target_tree = _tree_snapshot(target)
        status, body = _post_item(base, {
            "project_id": "alias", "expected_revision": target_revision,
            "action": "resolve", "item_id": "c-1",
        })
        assert status == 409, body
        assert body["code"] == "REVIEW_PATH_UNSAFE"
        assert _tree_snapshot(target) == target_tree
