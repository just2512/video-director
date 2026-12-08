"""Focused migration contract: an unmatched shot layer becomes a blocking FilmDocument slot."""
from __future__ import annotations

from video_director import film_document as fd
from video_director.models import CompositionIR, Layer, LayerType, ProjectSpec, SceneIR


def test_unmatched_layer_migrates_to_blocking_unmatched_slot():
    composition = CompositionIR(
        project=ProjectSpec(width=640, height=360, fps=24, duration=5.0),
        scenes=[
            SceneIR(
                id="scene-unmatched",
                start=0.0,
                duration=5.0,
                text="一座空荡的古墓内部",
                layers=[
                    Layer(
                        type=LayerType.unmatched,
                        id="unmatched-primary",
                        clip_id="unmatched-primary",
                        track_id="main-track",
                        start=0.0,
                        duration=5.0,
                        text="一座空荡的古墓内部",
                        unmatched_reason="NO_POSITIVE_RETRIEVAL_CANDIDATE",
                    ),
                ],
            )
        ],
    )

    result = fd.build_film_from_composition("unmatched-migration-contract", composition)
    document = result["document"]
    slots = fd.unmatched_slots(document)

    assert len(slots) == 1
    slot = slots[0]
    assert slot["tag"] == "unmatched"
    attrs = slot["attrs"]
    assert attrs["data-unmatched-duration"] == "5"
    assert attrs["data-unmatched-requirement"] == "一座空荡的古墓内部"
    assert attrs["data-unmatched-reason"] == "NO_POSITIVE_RETRIEVAL_CANDIDATE"
    assert attrs["data-source-scene-id"] == "scene-unmatched"
    assert attrs["data-source-track-id"] == "main-track"
    assert "src" not in attrs
    assert "data-asset-id" not in attrs

    # The migrated unmatched slot is first-class: it blocks a default export.
    assert fd.export_blocked_by_unmatched(document) == slots

    reopened = fd.parse_film(fd.serialize_film(document))
    reopened_slots = fd.unmatched_slots(reopened)
    assert len(reopened_slots) == 1
    assert reopened_slots[0]["attrs"]["data-unmatched-requirement"] == "一座空荡的古墓内部"
    assert reopened_slots[0]["attrs"]["data-unmatched-reason"] == "NO_POSITIVE_RETRIEVAL_CANDIDATE"