from __future__ import annotations

import pytest

from video_director import film_document as fd


def _document(*clips):
    return {
        "stage": {"width": 640, "height": 360},
        "fps": 24,
        "head_html": '<head><meta charset="utf-8"></head>',
        "tracks": [{
            "id": "track-main",
            "attrs": {"id": "track-main"},
            "clips": list(clips),
        }],
    }


def _round_trip_gap():
    gap = fd.create_intentional_gap(4.0, at=1.0, clip_id="gap-primary")
    return fd.parse_film(fd.serialize_film(_document(gap)))


def test_gap_is_a_first_class_source_less_clip_not_an_unmatched_slot():
    gap = fd.create_intentional_gap(2.5, at=1.25, clip_id="gap-primary")
    document = _document(gap)
    film_html = fd.serialize_film(document)
    reopened = fd.parse_film(film_html)
    parsed_gap = fd.intentional_gaps(reopened)[0]

    assert parsed_gap["tag"] == "gap"
    assert parsed_gap["id"] == "gap-primary"
    assert parsed_gap["attrs"]["at"] == "1.25"
    assert parsed_gap["attrs"]["data-gap-duration"] == "2.5"
    assert fd.clip_duration(parsed_gap) == 2.5
    assert fd.clip_end(parsed_gap) == 3.75
    assert fd.unmatched_slots(reopened) == []
    assert "src=" not in film_html
    assert "data-asset-id" not in film_html
    assert fd.serialize_film(reopened) == film_html


@pytest.mark.parametrize("attrs", [
    'id="gap-zero" at="0" data-gap-duration="0"',
    'id="gap-negative" at="0" data-gap-duration="-1"',
    'id="gap-missing-duration" at="0"',
    'at="0" data-gap-duration="2"',
    'id="gap-with-src" at="0" data-gap-duration="2" src="asset.mp4#t=0,2"',
    'id="gap-with-asset" at="0" data-gap-duration="2" data-asset-id="asset-1"',
    'id="gap-with-style" at="0" data-gap-duration="2" style="display:none"',
])
def test_gap_parser_rejects_missing_or_media_backed_gap_attributes(attrs):
    markup = (
        '<html><head><meta charset="utf-8"></head><body>'
        '<section id="track-main"><gap ' + attrs + '></gap></section>'
        '</body></html>'
    )
    with pytest.raises(fd.FilmError):
        fd.parse_film(markup)


def test_gap_move_trim_and_split_preserve_explicit_duration_and_identity():
    document = _round_trip_gap()

    moved, _ = fd.apply_ops(document, [{"op": "move", "clip": "gap-primary", "at": 2.0}])
    moved_gap = fd.intentional_gaps(moved)[0]
    assert moved_gap["id"] == "gap-primary"
    assert moved_gap["attrs"]["at"] == "2"
    assert fd.clip_duration(moved_gap) == 4.0

    trimmed_start, _ = fd.apply_ops(
        moved, [{"op": "trim", "clip": "gap-primary", "edge": "start", "at": 3.0}]
    )
    start_gap = fd.intentional_gaps(trimmed_start)[0]
    assert start_gap["attrs"]["at"] == "3"
    assert fd.clip_duration(start_gap) == 3.0

    trimmed_end, _ = fd.apply_ops(
        trimmed_start, [{"op": "trim", "clip": "gap-primary", "edge": "end", "end": 5.0}]
    )
    end_gap = fd.intentional_gaps(trimmed_end)[0]
    assert fd.clip_duration(end_gap) == 2.0

    split, _ = fd.apply_ops(
        document, [{"op": "split", "clip": "gap-primary", "at": 2.5, "new_id": "gap-right"}]
    )
    parts = fd.intentional_gaps(split)
    assert [part["id"] for part in parts] == ["gap-primary", "gap-right"]
    assert [fd.clip_duration(part) for part in parts] == [1.5, 2.5]
    assert [part["attrs"]["at"] for part in parts] == ["1", "2.5"]
    assert all("src" not in part["attrs"] for part in parts)


def test_ripple_delete_splits_an_overlapping_gap_without_source_ranges():
    cut = fd.create_intentional_gap(1.0, at=2.0, clip_id="gap-cut")
    affected = fd.create_intentional_gap(4.0, at=1.0, clip_id="gap-overlap")
    document = {
        "stage": {"width": 640, "height": 360},
        "fps": 24,
        "tracks": [
            {"id": "track-cut", "attrs": {"id": "track-cut"}, "clips": [cut]},
            {"id": "track-overlap", "attrs": {"id": "track-overlap"}, "clips": [affected]},
        ],
    }

    result = fd._apply_ripple_delete(document, "gap-cut")
    split = [gap for gap in fd.intentional_gaps(document) if gap["id"] != "gap-cut"]

    assert result["removed_clip_ids"] == ["gap-cut"]
    assert len(split) == 2
    left = next(gap for gap in split if gap["id"] == "gap-overlap")
    right = next(gap for gap in split if gap["id"] != "gap-overlap")
    assert fd.clip_duration(left) == 1.0
    assert fd.clip_duration(right) == 2.0
    assert right["attrs"]["at"] == "2"
    assert "src" not in left["attrs"] and "src" not in right["attrs"]


def test_gap_payload_has_no_media_url_or_unmatched_qc_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(tmp_path))
    document = _round_trip_gap()
    payload = fd.film_payload("gap-payload", {"exists": True, "doc": document, "rev": "rev-gap"})
    clip = payload["tracks"][0]["clips"][0]

    assert clip["media_url"] is None
    assert clip["src_in"] is None
    assert clip["src_out"] is None
    assert clip["duration"] == 4.0
    assert fd.unmatched_slots(document) == []


def test_gap_transactions_cannot_inject_media_or_presentation_attributes():
    document = _round_trip_gap()
    with pytest.raises(fd.FilmError):
        fd.apply_ops(
            document,
            [{"op": "set", "clip": "gap-primary", "field": "src", "value": "asset.mp4#t=0,2"}],
        )

    poisoned = _round_trip_gap()
    poisoned["tracks"][0]["clips"][0]["attrs"]["style"] = "display:none"
    with pytest.raises(fd.FilmError):
        fd.apply_ops(
            poisoned,
            [{"op": "move", "clip": "gap-primary", "at": 2.0}],
        )


def test_react_studio_exposes_gap_as_intentional_black_interval_not_unmatched():
    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    source = (root / "remotion_runtime" / "src" / "StudioCanvasInspector.tsx").read_text(encoding="utf-8")
    assert 'data-gap-inspector={clip.id}' in source
    assert '有意留白 · 黑场区间' in source
    assert 'fs-clip-intentional-gap' in source
    assert 'clip.tag === "gap"' in source
    assert 'clip.tag !== "gap"' in source
