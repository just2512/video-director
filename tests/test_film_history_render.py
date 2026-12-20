"""Real Chromium rendering of saved FilmDocument history versions.

These tests create a real project with two saved History versions whose scene
bytes differ, then modify the live workspace so it differs from both.  Rendering
the same timestamp from version A and version B must serve pixels and resource
hashes from each saved version's HistoryRenderSnapshot -- never from the live
``film.html`` or live scene files.  Missing, corrupt and unsafe historical
dependencies must fail as explicit ``HISTORICAL_RENDER_BLOCKED`` errors.
"""
from __future__ import annotations

import hashlib
import io
from pathlib import Path

import pytest

from video_director import film_document as fd
from video_director import film_history_render as history_render
from video_director import film_render
from video_director import history_read_service as read_service
from video_director import project_version_store as store_module

PROJECT = "hist-render"
A_COLOR = (220, 30, 30)
B_COLOR = (30, 200, 40)
C_COLOR = (30, 40, 220)
D_COLOR = (230, 200, 30)


def _film(scene_src: str = "scenes/a.html", label: str = "scene") -> str:
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=160,height=90">'
        '<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style></head>'
        f'<body><section id="scene" data-label="{label}">'
        f'<iframe id="scene-frame" src="{scene_src}#t=0,2" at="0" '
        'style="left:0px;top:0px;width:160px;height:90px"></iframe></section></body></html>'
    )


def _scene(color: tuple[int, int, int]) -> str:
    r, g, b = color
    css = f"rgb({r},{g},{b})"
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        f'<style>html,body{{margin:0;width:100%;height:100%;background:{css};overflow:hidden}}'
        f'#background{{position:fixed;inset:0;background:{css}}}</style></head>'
        '<body><div id="background"></div><script>'
        'window.film={duration:2,ready:Promise.resolve(),frame:function(t){'
        f'document.getElementById("background").style.backgroundColor="{css}";'
        '}};</script></body></html>'
    )


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _cas_path(project_root: Path, entry: dict) -> Path:
    base = project_root / ".video-director" / "history" / "objects"
    if entry.get("kind") == "media":
        base = base / "media"
    return base / entry["cas"]


def _center_pixel(png_bytes: bytes) -> tuple[int, int, int]:
    from PIL import Image

    with Image.open(io.BytesIO(png_bytes)) as image:
        rgb = image.convert("RGB")
        return rgb.getpixel((rgb.width // 2, rgb.height // 2))


def _assert_color(actual: tuple[int, int, int], expected: tuple[int, int, int],
                  tolerance: int = 24) -> None:
    assert all(abs(int(a) - int(e)) <= tolerance
               for a, e in zip(actual, expected)), (actual, expected)


def _entries(pid: str, version_id: str) -> dict[str, dict]:
    manifest = read_service.read_manifest(pid, version_id)
    return {entry["ref"]: entry for entry in manifest["entries"]}


@pytest.fixture()
def project(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / PROJECT
    (root / "scenes").mkdir(parents=True)
    (root / "film.html").write_text(_film(), encoding="utf-8")
    (root / "scenes" / "a.html").write_text(_scene(A_COLOR), encoding="utf-8")
    fd.parse_film((root / "film.html").read_text(encoding="utf-8"))
    saved_a = store_module.ProjectVersionStore(PROJECT).save()

    (root / "scenes" / "a.html").write_text(_scene(B_COLOR), encoding="utf-8")
    fd.parse_film((root / "film.html").read_text(encoding="utf-8"))
    saved_b = store_module.ProjectVersionStore(PROJECT).save()

    # Live workspace differs from both saved versions in both scene and film.html.
    (root / "scenes" / "a.html").write_text(_scene(C_COLOR), encoding="utf-8")
    (root / "scenes" / "live.html").write_text(_scene(D_COLOR), encoding="utf-8")
    (root / "film.html").write_text(
        _film("scenes/live.html", label="live"), encoding="utf-8")
    fd.parse_film((root / "film.html").read_text(encoding="utf-8"))
    run_root = tmp_path / "run-temp"
    run_root.mkdir()
    return {
        "root": root,
        "storage": storage,
        "version_a": saved_a["version_id"],
        "version_b": saved_b["version_id"],
        "run_root": run_root,
    }


def test_renders_same_time_from_history_a_and_b_not_live(project):
    pytest.importorskip("playwright.sync_api")
    pid = PROJECT
    live_before = (project["root"] / "film.html").read_bytes()
    live_state = fd.read_project_film(pid)
    live_revision = live_state["rev"]
    live_film_sha = _sha(live_before)

    result_a = history_render.render_film_history_frame(
        pid, project["version_a"], 0.5, temp_root=project["run_root"])
    result_b = history_render.render_film_history_frame(
        pid, project["version_b"], 0.5, temp_root=project["run_root"])
    live = film_render.capture_film_frame(pid, live_revision, 0.5)

    assert result_a["ok"] is True and result_b["ok"] is True
    assert result_a["version_id"] == project["version_a"]
    assert result_b["version_id"] == project["version_b"]
    assert result_a["source"] == result_b["source"] == "history"
    assert result_a["provenance"] == "history"
    entries_a = _entries(pid, project["version_a"])
    entries_b = _entries(pid, project["version_b"])
    assert result_a["revision"] == read_service.read_manifest(
        pid, project["version_a"])["film_revision"]
    assert result_b["revision"] == read_service.read_manifest(
        pid, project["version_b"])["film_revision"]
    assert result_a["revision"] == result_b["revision"]

    # The same timestamp renders different pixels from A and B.
    assert result_a["sha256"] != result_b["sha256"]
    pixel_a = _center_pixel(result_a["png_bytes"])
    pixel_b = _center_pixel(result_b["png_bytes"])
    pixel_live = _center_pixel(live["png_bytes"])
    _assert_color(pixel_a, A_COLOR)
    _assert_color(pixel_b, B_COLOR)
    _assert_color(pixel_live, D_COLOR)
    _assert_color(pixel_a, A_COLOR)
    assert pixel_a != pixel_live and pixel_b != pixel_live

    # The materialized resources come from each saved version, not the live tree.
    report_a = {item["src"]: item for item in result_a["resource_snapshot"]["resources"]}
    report_b = {item["src"]: item for item in result_b["resource_snapshot"]["resources"]}
    sha_a = _sha(_scene(A_COLOR).encode("utf-8"))
    sha_b = _sha(_scene(B_COLOR).encode("utf-8"))
    assert report_a["scenes/a.html"]["sha256"] == sha_a == entries_a["scenes/a.html"]["sha256"]
    assert report_b["scenes/a.html"]["sha256"] == sha_b == entries_b["scenes/a.html"]["sha256"]
    assert report_a["scenes/a.html"]["sha256"] != report_b["scenes/a.html"]["sha256"]
    assert sha_a != _sha(_scene(C_COLOR).encode("utf-8"))
    assert report_a["film.html"]["sha256"] == entries_a["film.html"]["sha256"]
    assert report_b["film.html"]["sha256"] == entries_b["film.html"]["sha256"]
    assert report_a["film.html"]["sha256"] != live_film_sha
    assert report_b["film.html"]["sha256"] != live_film_sha

    # Historical rendering is read-only and leaves no snapshot temp behind.
    assert (project["root"] / "film.html").read_bytes() == live_before
    assert fd.read_project_film(pid)["rev"] == live_revision
    assert list(project["run_root"].iterdir()) == []


def test_missing_historical_resource_is_explicitly_blocked(project):
    pytest.importorskip("playwright.sync_api")
    entry = _entries(PROJECT, project["version_a"])["scenes/a.html"]
    cas_path = _cas_path(project["root"], entry)
    assert cas_path.is_file()
    cas_path.unlink()
    live_before = (project["root"] / "film.html").read_bytes()

    with pytest.raises(history_render.HistoricalFilmRenderError) as info:
        history_render.render_film_history_frame(
            PROJECT, project["version_a"], 0.5, temp_root=project["run_root"])

    error = info.value
    assert error.code == history_render.HISTORICAL_RENDER_BLOCKED
    assert error.blocked is True
    assert error.details["snapshot_code"] in {"MISSING_OBJECT", "CORRUPT_OBJECT"}
    assert hasattr(error, "png_bytes") is False
    assert (project["root"] / "film.html").read_bytes() == live_before
    assert list(project["run_root"].iterdir()) == []


def test_corrupt_history_object_is_explicitly_blocked(project):
    pytest.importorskip("playwright.sync_api")
    entry = _entries(PROJECT, project["version_b"])["scenes/a.html"]
    cas_path = _cas_path(project["root"], entry)
    original = cas_path.read_bytes()
    cas_path.write_bytes(b"X" * len(original))

    with pytest.raises(history_render.HistoricalFilmRenderError) as info:
        history_render.render_film_history_frame(
            PROJECT, project["version_b"], 0.5, temp_root=project["run_root"])

    assert info.value.code == history_render.HISTORICAL_RENDER_BLOCKED
    assert info.value.details["snapshot_code"] == "CORRUPT_OBJECT"
    assert list(project["run_root"].iterdir()) == []


def test_corrupt_or_unknown_version_is_explicitly_blocked(project):
    pytest.importorskip("playwright.sync_api")
    with pytest.raises(history_render.HistoricalFilmRenderError) as unknown:
        history_render.render_film_history_frame(
            PROJECT, "0" * 40, 0.5, temp_root=project["run_root"])
    assert unknown.value.code == history_render.HISTORICAL_RENDER_BLOCKED
    assert unknown.value.blocked is True
    assert unknown.value.details.get("snapshot_code")

    with pytest.raises(history_render.HistoricalFilmRenderError) as traversal:
        history_render.render_film_history_frame(
            PROJECT, "../" + "a" * 40, 0.5, temp_root=project["run_root"])
    assert traversal.value.code == history_render.HISTORICAL_RENDER_BLOCKED
    assert traversal.value.blocked is True
    assert list(project["run_root"].iterdir()) == []


def test_unsafe_historical_reference_is_blocked_without_live_fallback(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    storage = tmp_path / "storage-unsafe"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    pid = "hist-unsafe"
    root = storage / pid
    (root / "scenes").mkdir(parents=True)
    (root / "film.html").write_text(_film(), encoding="utf-8")
    unsafe_scene = _scene(A_COLOR).replace(
        "</body>", '<img src="../../outside.png"></body>')
    (root / "scenes" / "a.html").write_text(unsafe_scene, encoding="utf-8")
    fd.parse_film((root / "film.html").read_text(encoding="utf-8"))
    saved = store_module.ProjectVersionStore(pid).save()
    run_root = tmp_path / "run-unsafe"
    run_root.mkdir()

    with pytest.raises(history_render.HistoricalFilmRenderError) as info:
        history_render.render_film_history_frame(
            pid, saved["version_id"], 0.5, temp_root=run_root)
    assert info.value.code == history_render.HISTORICAL_RENDER_BLOCKED
    assert info.value.details["snapshot_code"] == "UNSAFE_REFERENCE"
    assert list(run_root.iterdir()) == []

    with pytest.raises(history_render.HistoricalFilmRenderError) as invalid_project:
        history_render.render_film_history_frame(
            "../" + PROJECT, saved["version_id"], 0.5, temp_root=run_root)
    assert invalid_project.value.code == history_render.HISTORICAL_RENDER_BLOCKED
    assert invalid_project.value.details["snapshot_code"] == "INVALID_PROJECT"
    assert list(run_root.iterdir()) == []
