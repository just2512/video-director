from __future__ import annotations

import json

from video_director import config, film_document as fd
from video_director.models import CompositionIR


def test_intentional_gap_migrates_to_source_less_film_document_and_round_trips(
    tmp_path, monkeypatch
):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "intentional-gap-migration"
    project_root = config.project_dir(project_id)
    plans = project_root / "plans"
    plans.mkdir(parents=True, exist_ok=True)

    source = {
        "project": {"width": 320, "height": 180, "fps": 24, "duration": 4},
        "scenes": [{
            "id": "scene-intentional-gap",
            "start": 0,
            "duration": 4,
            "text": "An intentional blank interval",
            "layers": [{
                "id": "gap-intentional-01",
                "type": "gap",
                "start": 0,
                "duration": 4,
                "track_id": "source-track-2",
            }],
        }],
        "assets": [],
        "audio": [],
    }
    source_path = plans / "composition.json"
    source_text = json.dumps(source, ensure_ascii=False, indent=2)
    source_path.write_text(source_text, encoding="utf-8")
    ir = CompositionIR.model_validate(source)

    migrated = fd.build_film_from_composition(project_id, ir)
    document = migrated["document"]
    gaps = fd.intentional_gaps(document)

    assert migrated["warnings"] == []
    assert migrated["clip_count"] == sum(len(track["clips"]) for track in document["tracks"])
    assert len(gaps) == 1
    gap = gaps[0]
    assert gap["tag"] == "gap"
    assert gap["attrs"]["at"] == "0"
    assert gap["attrs"]["data-gap-duration"] == "4"
    assert gap["attrs"]["data-source-id"] == "gap-intentional-01"
    assert gap["attrs"]["data-source-scene-id"] == "scene-intentional-gap"
    assert gap["attrs"]["data-source-track-id"] == "source-track-2"
    assert "src" not in gap["attrs"]
    assert "data-asset-id" not in gap["attrs"]
    assert fd.unmatched_slots(document) == []

    film_html = fd.serialize_film(document)
    reopened = fd.parse_film(film_html)
    reopened_gap = fd.intentional_gaps(reopened)[0]
    assert reopened_gap["id"] == gap["id"]
    assert fd.clip_duration(reopened_gap) == 4.0
    assert fd.serialize_film(reopened) == film_html
    assert "migration/source-composition.json" in migrated["pages"]
    assert source_path.read_text(encoding="utf-8") == source_text
    assert not (project_root / fd.FILM_NAME).exists()
    assert not (project_root / fd.MIGRATION_NAME).exists()
