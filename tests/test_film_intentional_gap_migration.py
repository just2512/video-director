"""Focused migration contract for legacy CompositionIR intentional gaps."""
from __future__ import annotations

from video_director import film_document as fd
from video_director.models import CompositionIR, Layer, LayerType, ProjectSpec, SceneIR


def test_legacy_intentional_gaps_migrate_with_absolute_timing_and_source_lineage():
    composition = CompositionIR(
        project=ProjectSpec(width=640, height=360, fps=24, duration=11.0),
        scenes=[
            SceneIR(
                id="scene-intro",
                start=0.0,
                duration=8.0,
                text="",
                layers=[
                    Layer(
                        type=LayerType.image,
                        id="intro-image",
                        track_id="intro-main-track",
                        start=0.0,
                        duration=8.0,
                    ),
                ],
            ),
            SceneIR(
                id="scene-gap-migration",
                start=8.0,
                duration=3.0,
                text="A deliberate black interval",
                layers=[
                    Layer(
                        type=LayerType.gap,
                        id="legacy-gap-primary",
                        clip_id="legacy-gap-primary",
                        track_id="legacy-main-track",
                        start=0.0,
                        duration=3.0,
                    ),
                    Layer(
                        type=LayerType.gap,
                        id="legacy-gap-overlay",
                        clip_id="legacy-gap-overlay",
                        track_id="legacy-overlay-track",
                        start=1.0,
                        duration=2.0,
                        locked=True,
                    ),
                ],
            )
        ],
    )

    result = fd.build_film_from_composition(
        "intentional-gap-migration-contract", composition
    )
    document = result["document"]
    gaps = fd.intentional_gaps(document)

    assert len(gaps) == 2
    by_source_id = {
        gap["attrs"]["data-source-id"]: gap
        for gap in gaps
    }
    assert set(by_source_id) == {"legacy-gap-primary", "legacy-gap-overlay"}

    primary = by_source_id["legacy-gap-primary"]
    overlay = by_source_id["legacy-gap-overlay"]
    assert primary["tag"] == overlay["tag"] == "gap"
    assert primary["attrs"]["at"] == "8"
    assert primary["attrs"]["data-gap-duration"] == "3"
    assert overlay["attrs"]["at"] == "9"
    assert overlay["attrs"]["data-gap-duration"] == "2"
    assert primary["attrs"]["data-source-scene-id"] == "scene-gap-migration"
    assert overlay["attrs"]["data-source-scene-id"] == "scene-gap-migration"
    assert primary["attrs"]["data-source-track-id"] == "legacy-main-track"
    assert overlay["attrs"]["data-source-track-id"] == "legacy-overlay-track"
    assert "data-clip-locked" not in primary["attrs"]
    assert "data-clip-locked" in overlay["attrs"]

    assert all("src" not in gap["attrs"] for gap in gaps)
    assert all("data-asset-id" not in gap["attrs"] for gap in gaps)
    assert fd.unmatched_slots(document) == []

    reopened = fd.parse_film(fd.serialize_film(document))
    reopened_gaps = {
        gap["attrs"]["data-source-id"]: gap
        for gap in fd.intentional_gaps(reopened)
    }
    assert set(reopened_gaps) == set(by_source_id)
    assert reopened_gaps["legacy-gap-primary"]["attrs"]["at"] == "8"
    assert reopened_gaps["legacy-gap-overlay"]["attrs"]["at"] == "9"
    assert fd.unmatched_slots(reopened) == []
