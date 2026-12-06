from __future__ import annotations

from pathlib import Path

from PIL import Image

from video_director import config, film_document as fd, film_render


def test_gap_survives_the_real_film_look_render_pipeline_as_black_stage(tmp_path, monkeypatch):
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(tmp_path))
    project_id = "film-gap-look-pipeline"
    project_root = config.project_dir(project_id)
    project_root.mkdir(parents=True, exist_ok=True)

    gap = fd.create_intentional_gap(2.5, at=0.5, clip_id="gap-look")
    document = {
        "stage": {"width": 640, "height": 360},
        "fps": 24,
        "head_html": '<head><meta charset="utf-8"></head>',
        "tracks": [{
            "id": "track-main",
            "attrs": {"id": "track-main"},
            "clips": [gap],
        }],
    }
    film_path = project_root / fd.FILM_NAME
    film_path.write_text(fd.serialize_film(document), encoding="utf-8")

    state = fd.read_project_film(project_id)
    assert state["exists"] is True
    assert fd.unmatched_slots(state["doc"]) == []

    look = film_render.look_project_film(
        project_id,
        expected_revision=state["rev"],
        times=[1.0],
    )
    assert look["ok"] is True
    assert look["revision"] == state["rev"]
    image_path = Path(look["image_path"])
    assert image_path.is_file()

    with Image.open(image_path) as image:
        sample = image.convert("RGB")
        assert sample.width >= 640
        assert sample.height >= 360
        assert sample.getpixel((320, 180)) == (0, 0, 0)
