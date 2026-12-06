from __future__ import annotations

import json

import pytest

from video_director import config, film_document as fd
from video_director.models import CompositionIR


def test_intentional_gap_rejects_film_migration_before_any_film_artifacts(
    tmp_path, monkeypatch
):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "intentional-gap-migration-guard"
    project_root = config.project_dir(project_id)
    plans = project_root / "plans"
    plans.mkdir(parents=True, exist_ok=True)

    source = {
        "project": {
            "width": 320,
            "height": 180,
            "fps": 24,
            "duration": 4,
        },
        "scenes": [
            {
                "id": "scene-intentional-gap",
                "start": 0,
                "duration": 4,
                "text": "An intentional blank interval",
                "layers": [
                    {
                        "id": "gap-intentional-01",
                        "type": "gap",
                        "start": 0,
                        "duration": 4,
                    }
                ],
            }
        ],
        "assets": [],
        "audio": [],
    }
    source_path = plans / "composition.json"
    source_text = json.dumps(source, ensure_ascii=False, indent=2)
    source_path.write_text(source_text, encoding="utf-8")
    ir = CompositionIR.model_validate(source)

    with pytest.raises(fd.FilmError) as rejected:
        fd.build_film_from_composition(project_id, ir)

    error = rejected.value
    assert error.code == "INTENTIONAL_GAP_MIGRATION_UNSUPPORTED"
    assert error.status == 422
    assert "scene-intentional-gap" in str(error)
    assert "gap-intentional-01" in str(error)
    assert "[0.000s, 4.000s)" in str(error)
    assert "not an UNMATCHED shot slot" in str(error)

    # The failed preview must not create an authoritative FilmDocument,
    # migration manifest, or a partial source archive. Original CompositionIR
    # remains the only persisted representation and is byte-for-byte unchanged.
    assert source_path.read_text(encoding="utf-8") == source_text
    assert not (project_root / fd.FILM_NAME).exists()
    assert not (project_root / fd.MIGRATION_NAME).exists()
    assert not (project_root / "migration" / "source-composition.json").exists()
