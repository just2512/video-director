from __future__ import annotations

import pytest
from PIL import Image

from video_director import film_document as fd
from video_director import film_scopes
from video_director.film_render import FilmRenderError, look_project_film


def _project(storage, project_id: str):
    project = storage / project_id
    (project / "images").mkdir(parents=True)
    image = Image.new("RGB", (64, 64))
    image.putdata([
        (255, 0, 0) if x < 32 else (0, 0, 255)
        for y in range(64) for x in range(64)
    ])
    image.save(project / "images" / "split.png")
    film = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=64,height=64"></head>
<body><section id="image-track" data-label="image">
<img id="scopes-clip" src="images/split.png#t=0,1" at="0"
 style="left:0px;top:0px;width:64px;height:64px;object-fit:fill"></section></body></html>"""
    (project / "film.html").write_text(film, encoding="utf-8")
    return project


def test_scopes_are_captured_from_the_shared_runtime_composite(tmp_path, monkeypatch):
    storage = tmp_path / "composer"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    _project(storage, "scopes-project")
    state = fd.read_project_film("scopes-project")
    result = look_project_film(
        "scopes-project",
        expected_revision=state["rev"],
        times=[0.5],
        include_scopes=True,
        publish_sheet=False,
    )
    scopes = result["scopes"]
    assert result["revision"] == state["rev"]
    assert result["sample_times"] == [0.5]
    assert result["image_path"] is None
    assert result["determinism_status"] == "PASS"
    assert scopes["source"] == "film-runtime-composited-frame"
    assert scopes["sample_pixels"] > 0
    assert sum(scopes["histogram"]["red"]) == scopes["sample_pixels"]
    assert sum(scopes["histogram"]["blue"]) == scopes["sample_pixels"]
    assert scopes["source_dimensions"]["width"] == 64
    assert scopes["source_dimensions"]["height"] == 64


def test_scopes_capture_rejects_revision_change_before_publishing(tmp_path, monkeypatch):
    storage = tmp_path / "composer"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project = _project(storage, "scopes-race-project")
    state = fd.read_project_film("scopes-race-project")
    original = film_scopes.analyze_png

    def racing_analyze(png, **kwargs):
        result = original(png, **kwargs)
        film_path = project / "film.html"
        film_path.write_text(
            film_path.read_text(encoding="utf-8") + "\n<!-- concurrent edit -->",
            encoding="utf-8",
        )
        return result

    monkeypatch.setattr(film_scopes, "analyze_png", racing_analyze)
    with pytest.raises(FilmRenderError) as excinfo:
        look_project_film(
            "scopes-race-project",
            expected_revision=state["rev"],
            times=[0.5],
            include_scopes=True,
            publish_sheet=False,
        )
    assert excinfo.value.code == "REVISION_CONFLICT"
    assert not (project / ".film" / "cache" / "look").exists()
