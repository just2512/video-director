from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from video_director import film_document as fd
from video_director import film_render, renderer
from video_director import project_history as history
from video_director import project_review_state as review_state

FILM_IMAGE = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style></head>
<body><section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,4" at="0"
 style="left:0px;top:0px;width:160px;height:90px">
</section></body></html>'''

FILM_CAPTURE = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style></head>
<body><section id="video-track" data-label="video">
<video id="v1" src="media/a.webm#t=0,2" at="0"
 style="left:0px;top:0px;width:160px;height:90px"></video>
</section><section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,2" at="2"
 style="left:0px;top:0px;width:160px;height:90px">
</section></body></html>'''

FILM_AUDIO = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style></head>
<body><section id="audio-track" data-label="audio">
<audio id="a1" src="media/a.webm#t=0,2" at="0"></audio>
</section></body></html>'''


def _storage(tmp_path, monkeypatch) -> Path:
    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    return storage


def _project(storage: Path, project_id: str = "p1", *, film: str = FILM_IMAGE) -> Path:
    project = storage / project_id
    project.mkdir(parents=True, exist_ok=True)
    (project / "film.html").write_text(film, encoding="utf-8")
    (project / "img").mkdir(exist_ok=True)
    Image.new("RGB", (160, 90), (200, 40, 40)).save(project / "img" / "p.png")
    return project


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _png_bytes(color: tuple[int, int, int] = (30, 120, 200)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 18), color).save(buffer, format="PNG")
    return buffer.getvalue()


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


def _ffmpeg_or_skip() -> str:
    exe = renderer._ffmpeg()
    if not (Path(exe).is_file() or shutil.which(exe)):
        pytest.skip("FFmpeg is unavailable in this environment")
    return exe


def _write_video_fixture(project: Path) -> None:
    """Generate a real moving video in the temp project; no binary is committed."""
    ffmpeg = _ffmpeg_or_skip()
    media = project / "media" / "a.webm"
    media.parent.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(
        [
            ffmpeg, "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc=size=160x90:rate=10:duration=2",
            "-an", "-c:v", "libvpx", "-deadline", "realtime", "-cpu-used", "8",
            "-b:v", "200k", str(media),
        ],
        capture_output=True, text=True, timeout=120, check=False,
    )
    if completed.returncode != 0 or not media.is_file():
        pytest.skip("FFmpeg could not generate the video fixture: "
                    + (completed.stderr or "")[-400:])


def _assert_png(payload: bytes) -> None:
    assert payload.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(io.BytesIO(payload)) as image:
        assert image.size == (160, 90)


def test_capture_returns_real_runtime_png_bound_to_revision(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage, film=FILM_CAPTURE)
    _write_video_fixture(project)
    state = fd.read_project_film("p1")
    film_before = (project / "film.html").read_bytes()
    cache = project / ".film" / "cache" / "look"
    cache.mkdir(parents=True)
    sentinel = cache / f"contact-{state['rev']}.png"
    sentinel.write_bytes(b"EXISTING-CONTACT-SHEET")

    result = film_render.capture_film_frame(
        "p1", state["rev"], 1.0, clip_id="v1")

    assert result["project_id"] == "p1"
    assert result["revision"] == state["rev"]
    assert result["time"] == 1.0
    assert result["sample_times"] == [1.0]
    assert result["determinism_status"] == "PASS"
    assert result["active_clip_id"] == "v1"
    assert result["active_clip_kind"] == "video"
    assert result["active_clip_title"] is None
    assert result["active_clips"] == [
        {"clip_id": "v1", "kind": "video", "title": None}]
    png_bytes = result["png_bytes"]
    _assert_png(png_bytes)
    assert result["sha256"] == _sha(png_bytes)

    snapshot = result["resource_snapshot"]
    resources = {entry["src"]: entry for entry in snapshot["resources"]}
    assert "media/a.webm" in resources
    assert len(resources["media/a.webm"]["sha256"]) == 64

    # A single-frame capture must never publish or replace the look cache.
    assert sentinel.read_bytes() == b"EXISTING-CONTACT-SHEET"
    assert sorted(path.name for path in cache.iterdir()) == [sentinel.name]
    assert (project / "film.html").read_bytes() == film_before

    saved = review_state.save_review_screenshot(
        "p1", expected_revision=state["rev"], time=1.0, png_bytes=png_bytes)
    assert saved == {"path": f"screenshots/{result['sha256']}.png",
                     "sha256": result["sha256"]}
    shot = project / review_state.REVIEWS_REL / saved["path"]
    assert shot.read_bytes() == png_bytes
    assert (project / "film.html").read_bytes() == film_before


def test_capture_without_clip_id_resolves_single_active_clip(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage, film=FILM_CAPTURE)
    _write_video_fixture(project)
    revision = fd.read_project_film("p1")["rev"]

    result = film_render.capture_film_frame("p1", revision, 2.5)

    assert result["revision"] == revision
    assert result["time"] == 2.5
    assert result["active_clip_id"] == "i1"
    assert result["active_clip_kind"] == "img"
    assert result["active_clips"] == [
        {"clip_id": "i1", "kind": "img", "title": None}]
    _assert_png(result["png_bytes"])


def test_capture_rejects_stale_revision_and_invalid_time(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project(storage, film=FILM_CAPTURE)
    revision = fd.read_project_film("p1")["rev"]

    with pytest.raises(film_render.FilmRenderError) as raised:
        film_render.capture_film_frame("p1", "0" * 40, 1.0)
    assert raised.value.code == "REVISION_CONFLICT"

    with pytest.raises(film_render.FilmRenderError) as raised:
        film_render.capture_film_frame("p1", "", 1.0)
    assert raised.value.code == "EXPECTED_REVISION_REQUIRED"

    for value in (-1.0, 4.0, 4.5, float("nan")):
        with pytest.raises(film_render.FilmRenderError) as raised:
            film_render.capture_film_frame("p1", revision, value)
        assert raised.value.code == "INVALID_CAPTURE_TIME"


def test_capture_rejects_clip_mismatch_and_ambiguity(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _project(storage, film=FILM_CAPTURE)
    revision = fd.read_project_film("p1")["rev"]

    with pytest.raises(film_render.FilmRenderError) as raised:
        film_render.capture_film_frame("p1", revision, 1.0, clip_id="missing")
    assert raised.value.code == "CLIP_NOT_FOUND"

    with pytest.raises(film_render.FilmRenderError) as raised:
        film_render.capture_film_frame("p1", revision, 1.0, clip_id="i1")
    assert raised.value.code == "CLIP_NOT_ACTIVE"

    with pytest.raises(film_render.FilmRenderError) as raised:
        film_render.capture_film_frame("p1", revision, 1.0, clip_id="")
    assert raised.value.code == "INVALID_CLIP_ID"

    _project(storage, project_id="audio-project", film=FILM_AUDIO)
    audio_revision = fd.read_project_film("audio-project")["rev"]
    with pytest.raises(film_render.FilmRenderError) as raised:
        film_render.capture_film_frame(
            "audio-project", audio_revision, 1.0, clip_id="a1")
    assert raised.value.code == "CLIP_NOT_VISUAL"


def test_save_review_screenshot_is_content_addressed_and_reused(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    revision = fd.read_project_film("p1")["rev"]
    png_bytes = _png_bytes()
    digest = _sha(png_bytes)

    first = review_state.save_review_screenshot(
        "p1", expected_revision=revision, time=2.0, png_bytes=png_bytes)

    assert first == {"path": f"screenshots/{digest}.png", "sha256": digest}
    screenshots = project / review_state.REVIEWS_REL / "screenshots"
    shot = screenshots / f"{digest}.png"
    assert shot.is_file() and shot.read_bytes() == png_bytes
    assert sorted(path.name for path in screenshots.iterdir()) == [f"{digest}.png"]

    second = review_state.save_review_screenshot(
        "p1", expected_revision=revision, time=2.0, png_bytes=png_bytes)

    assert second == first
    assert sorted(path.name for path in screenshots.iterdir()) == [f"{digest}.png"]


def test_save_review_screenshot_rejects_stale_revision_and_non_png(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    revision = fd.read_project_film("p1")["rev"]

    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.save_review_screenshot(
            "p1", expected_revision="0" * 40, time=2.0, png_bytes=_png_bytes())
    assert raised.value.code == "REVISION_CONFLICT"
    assert not (project / ".video-director").exists()

    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.save_review_screenshot(
            "p1", expected_revision=revision, time=2.0, png_bytes=b"not-a-png")
    assert raised.value.code == "INVALID_REVIEW_SCREENSHOT"
    assert not (project / ".video-director").exists()


def test_save_review_screenshot_rejects_time_outside_document(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    revision = fd.read_project_film("p1")["rev"]

    for value in (-1.0, 4.0, 5.0):
        with pytest.raises(review_state.ReviewStateError) as raised:
            review_state.save_review_screenshot(
                "p1", expected_revision=revision, time=value, png_bytes=_png_bytes())
        assert raised.value.code == "INVALID_REVIEW_SCREENSHOT", value
        assert not (project / ".video-director").exists()

    for value in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(review_state.ReviewStateError) as raised:
            review_state.save_review_screenshot(
                "p1", expected_revision=revision, time=value, png_bytes=_png_bytes())
        assert raised.value.code == "INVALID_REVIEW_STATE", value
        assert not (project / ".video-director").exists()


def test_save_review_screenshot_fails_closed_on_tampered_content(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    revision = fd.read_project_film("p1")["rev"]
    png_bytes = _png_bytes()
    saved = review_state.save_review_screenshot(
        "p1", expected_revision=revision, time=2.0, png_bytes=png_bytes)
    shot = project / review_state.REVIEWS_REL / saved["path"]
    shot.write_bytes(b"tampered-content")

    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.save_review_screenshot(
            "p1", expected_revision=revision, time=2.0, png_bytes=png_bytes)

    assert raised.value.code == "INVALID_REVIEW_STATE"
    assert shot.read_bytes() == b"tampered-content"


@pytest.mark.parametrize("level", [".video-director", "reviews", "screenshots"])
def test_save_review_screenshot_rejects_reparse_directory(
        tmp_path, monkeypatch, level):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    revision = fd.read_project_film("p1")["rev"]
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel.txt"
    sentinel.write_bytes(b"OUTSIDE-SENTINEL")

    if level == ".video-director":
        link = project / ".video-director"
    elif level == "reviews":
        (project / ".video-director").mkdir()
        link = project / ".video-director" / "reviews"
    else:
        link = project / ".video-director" / "reviews" / "screenshots"
        link.parent.mkdir(parents=True)
    if not _make_directory_link(link, outside):
        pytest.skip("directory links are unavailable on this runner")
    if os.name == "nt":
        info = link.lstat()
        assert int(getattr(info, "st_file_attributes", 0)) & 0x400

    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.save_review_screenshot(
            "p1", expected_revision=revision, time=2.0, png_bytes=_png_bytes())

    assert raised.value.code == "REVIEW_PATH_UNSAFE"
    assert sentinel.read_bytes() == b"OUTSIDE-SENTINEL"
    assert sorted(path.name for path in outside.iterdir()) == ["sentinel.txt"]


def test_review_item_persists_screenshot_and_resource_snapshot(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    revision = fd.read_project_film("p1")["rev"]
    png_bytes = _png_bytes()
    saved = review_state.save_review_screenshot(
        "p1", expected_revision=revision, time=2.0, png_bytes=png_bytes)
    snapshot = {
        "resource_count": 1,
        "resources": [{
            "src": "img/p.png",
            "size_bytes": (project / "img" / "p.png").stat().st_size,
            "sha256": _sha((project / "img" / "p.png").read_bytes()),
        }],
    }
    item = {
        "id": "review-1",
        "type": "annotation",
        "film_revision": revision,
        "clip_id": "i1",
        "time": 2.0,
        "geometry": {"kind": "point", "x": 0.25, "y": 0.5},
        "screenshot": saved,
        "resource_snapshot": snapshot,
    }

    review_state.append_review_item_for_revision("p1", revision, item)

    stored = review_state.read_review_state("p1")["items"][0]
    assert stored["screenshot"] == saved
    assert stored["resource_snapshot"] == snapshot
    shot = project / review_state.REVIEWS_REL / saved["path"]
    assert _sha(shot.read_bytes()) == saved["sha256"]

    exists, refs, error = review_state.review_state_dependencies("p1")
    assert exists is True and error is None
    assert refs == [f"{review_state.REVIEWS_REL}/{saved['path']}"]


def test_project_history_restores_saved_screenshot_bytes(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    revision = fd.read_project_film("p1")["rev"]
    png_bytes = _png_bytes()
    saved = review_state.save_review_screenshot(
        "p1", expected_revision=revision, time=2.0, png_bytes=png_bytes)
    review_state.append_review_item_for_revision("p1", revision, {
        "id": "review-1",
        "type": "annotation",
        "film_revision": revision,
        "clip_id": "i1",
        "time": 2.0,
        "geometry": {"kind": "point", "x": 0.5, "y": 0.5},
        "screenshot": saved,
        "resource_snapshot": {"resource_count": 0, "resources": []},
    })
    shot = project / review_state.REVIEWS_REL / saved["path"]
    ref = f"{review_state.REVIEWS_REL}/{saved['path']}"
    film_sha = _sha((project / "film.html").read_bytes())

    store = history.ProjectVersionStore("p1")
    version = store.save()

    assert ref in {entry["ref"] for entry in version["entries"]}
    assert version["closure_status"] == "COMPLETE"

    shot.write_bytes(b"changed-after-save")
    result = store.restore(version["version_id"])

    assert result["restore_status"] == "COMPLETE"
    assert shot.read_bytes() == png_bytes
    assert _sha((project / "film.html").read_bytes()) == film_sha


def test_capture_rejects_project_root_junction(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage, project_id="target")
    revision = fd.read_project_film("target")["rev"]
    alias = storage / "alias"
    if not _make_directory_link(alias, project):
        pytest.skip("directory links are unavailable on this runner")

    with pytest.raises(film_render.FilmRenderError) as raised:
        film_render.capture_film_frame("alias", revision, 1.0)

    assert raised.value.code == "LOOK_PROJECT_ROOT_UNSAFE"


def _fs_snapshot(root: Path) -> list[tuple[str, str, int]]:
    if not root.exists():
        return []
    out: list[tuple[str, str, int]] = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        try:
            info = path.lstat()
        except OSError:
            continue
        kind = "dir" if path.is_dir() else "file"
        out.append((rel, kind, info.st_size if kind == "file" else 0))
    return out


def test_rejected_screenshot_requests_leave_no_filesystem_byproducts(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    revision = fd.read_project_film("p1")["rev"]
    png_bytes = _png_bytes()
    before_storage = _fs_snapshot(storage)
    before_project = _fs_snapshot(project)
    cases = [
        ({"expected_revision": "0" * 40, "time": 2.0, "png_bytes": png_bytes},
         "REVISION_CONFLICT"),
        ({"expected_revision": revision, "time": 4.0, "png_bytes": png_bytes},
         "INVALID_REVIEW_SCREENSHOT"),
        ({"expected_revision": revision, "time": -1.0, "png_bytes": png_bytes},
         "INVALID_REVIEW_SCREENSHOT"),
        ({"expected_revision": revision, "time": 2.0, "png_bytes": b"not-a-png"},
         "INVALID_REVIEW_SCREENSHOT"),
    ]
    for kwargs, expected_code in cases:
        with pytest.raises(review_state.ReviewStateError) as raised:
            review_state.save_review_screenshot("p1", **kwargs)
        assert raised.value.code == expected_code
        assert _fs_snapshot(storage) == before_storage
        assert _fs_snapshot(project) == before_project
        assert not (project / "plans").exists()
        assert not (project / ".video-director").exists()


def test_save_review_screenshot_missing_storage_root_creates_nothing(tmp_path, monkeypatch):
    storage = tmp_path / "missing-storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))

    with pytest.raises(review_state.ReviewStateError):
        review_state.save_review_screenshot(
            "p1", expected_revision="0" * 40, time=1.0, png_bytes=_png_bytes())

    assert not storage.exists()


def test_append_review_item_rejects_mismatched_item_film_revision_without_writes(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    revision = fd.read_project_film("p1")["rev"]
    before_storage = _fs_snapshot(storage)

    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.append_review_item_for_revision("p1", revision, {
            "id": "review-wrong-revision",
            "type": "annotation",
            "film_revision": "0" * 40,
            "clip_id": "i1",
            "time": 2.0,
            "geometry": {"kind": "point", "x": 0.5, "y": 0.5},
        })

    assert raised.value.code == "REVISION_CONFLICT"
    assert _fs_snapshot(storage) == before_storage
    assert not (project / "plans").exists()
    assert not (project / ".video-director").exists()


def test_append_review_item_stale_expected_revision_leaves_no_byproducts(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage)
    before_storage = _fs_snapshot(storage)

    with pytest.raises(review_state.ReviewStateError) as raised:
        review_state.append_review_item_for_revision("p1", "0" * 40, {
            "id": "review-stale",
            "type": "annotation",
            "film_revision": "0" * 40,
            "clip_id": "i1",
            "time": 2.0,
            "geometry": {"kind": "point", "x": 0.5, "y": 0.5},
        })

    assert raised.value.code == "REVISION_CONFLICT"
    assert _fs_snapshot(storage) == before_storage
    assert not (project / "plans").exists()


def test_capture_failure_paths_leave_no_filesystem_byproducts(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    project = _project(storage, film=FILM_CAPTURE)
    revision = fd.read_project_film("p1")["rev"]
    before_storage = _fs_snapshot(storage)
    before_project = _fs_snapshot(project)

    with pytest.raises(film_render.FilmRenderError) as raised:
        film_render.capture_film_frame("p1", "0" * 40, 1.0)
    assert raised.value.code == "REVISION_CONFLICT"
    with pytest.raises(film_render.FilmRenderError) as raised:
        film_render.capture_film_frame("p1", revision, 99.0)
    assert raised.value.code == "INVALID_CAPTURE_TIME"
    with pytest.raises(film_render.FilmRenderError) as raised:
        film_render.capture_film_frame("p1", revision, 1.0, clip_id="missing-clip")
    assert raised.value.code == "CLIP_NOT_FOUND"

    assert _fs_snapshot(storage) == before_storage
    assert _fs_snapshot(project) == before_project
    assert not (project / "plans").exists()


def test_capture_film_frame_missing_storage_root_creates_nothing(tmp_path, monkeypatch):
    storage = tmp_path / "missing-storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))

    with pytest.raises(film_render.FilmRenderError):
        film_render.capture_film_frame("p1", "0" * 40, 1.0)

    assert not storage.exists()
