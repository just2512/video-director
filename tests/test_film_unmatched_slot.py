# -*- coding: utf-8 -*-
"""Contracts for the first-class unmatched timeline slot (FilmDocument UNMATCHED)."""
from __future__ import annotations

import pytest

from video_director import film_document as fd


UNMATCHED_SAMPLE = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=1920,height=1080"><style>body{margin:0}</style></head>
<body>
<section id="video-main" data-label="主画面">
<video id="clip-a" src="../assets/a.mp4#t=0,4" at="0"></video>
<unmatched id="u1" at="4" data-unmatched-duration="3.5" data-unmatched-requirement="将军出征镜头" data-unmatched-reason="NO_CANDIDATE"></unmatched>
</section>
</body></html>'''


VALID_UNMATCHED_TAG = (
    '<unmatched id="u1" at="4" data-unmatched-duration="3.5" '
    'data-unmatched-requirement="将军出征镜头" '
    'data-unmatched-reason="NO_CANDIDATE"></unmatched>'
)


def test_create_unmatched_slot_structure():
    slot = fd.create_unmatched_slot("将军出征镜头", 3.5, at=1.0, reason="NO_CANDIDATE")
    assert slot["tag"] == "unmatched"
    assert slot["id"].startswith("unmatched-")
    attrs = slot["attrs"]
    assert "src" not in attrs
    assert "data-asset-id" not in attrs
    assert attrs["data-unmatched-duration"] == "3.5"
    assert attrs["data-unmatched-requirement"] == "将军出征镜头"
    assert attrs["data-unmatched-reason"] == "NO_CANDIDATE"


def test_create_unmatched_slot_requires_requirement():
    with pytest.raises(fd.FilmError):
        fd.create_unmatched_slot("   ", 1.0)


def test_create_unmatched_slot_rejects_nonpositive_duration_and_invalid_id():
    for duration in (0, -1, float("nan"), float("inf")):
        with pytest.raises(fd.FilmError):
            fd.create_unmatched_slot("将军出征镜头", duration)

    for clip_id in ("", "bad.id", "x" * 81):
        with pytest.raises(fd.FilmError):
            fd.create_unmatched_slot("将军出征镜头", 1.0, clip_id=clip_id)


def test_create_unmatched_slot_generates_unique_stable_safe_ids():
    first = fd.create_unmatched_slot("同一镜头需求", 1.0)
    second = fd.create_unmatched_slot("同一镜头需求", 1.0)

    assert first["id"].startswith("unmatched-")
    assert second["id"].startswith("unmatched-")
    assert first["id"] != second["id"]
    assert len(first["id"]) <= 80
    assert len(second["id"]) <= 80


def test_unmatched_slot_duration_is_explicit():
    slot = fd.create_unmatched_slot("需求", 3.25)
    assert fd.clip_duration(slot) == 3.25


def test_unmatched_slot_round_trip_preserves_state():
    doc = fd.parse_film(UNMATCHED_SAMPLE)
    slots = fd.unmatched_slots(doc)
    assert [s["id"] for s in slots] == ["u1"]
    assert fd.clip_duration(slots[0]) == 3.5

    text = fd.serialize_film(doc)
    restored = fd.unmatched_slots(fd.parse_film(text))
    assert len(restored) == 1
    assert restored[0]["id"] == "u1"
    assert restored[0]["attrs"]["data-unmatched-requirement"] == "将军出征镜头"
    assert restored[0]["attrs"]["data-unmatched-reason"] == "NO_CANDIDATE"
    assert restored[0]["attrs"]["data-unmatched-duration"] == "3.5"


def test_export_blocked_by_unmatched():
    doc = fd.parse_film(UNMATCHED_SAMPLE)
    blocked = fd.export_blocked_by_unmatched(doc)
    assert [s["id"] for s in blocked] == ["u1"]


def test_unmatched_slot_rejects_asset_reference():
    slot = fd.create_unmatched_slot("需求", 1.0)
    slot["attrs"]["src"] = "../assets/x.mp4#t=0,1"
    slot["attrs"]["data-asset-id"] = "asset-x"
    issues = fd.unmatched_slot_issues(slot)
    assert any("src" in issue for issue in issues)
    assert any("data-asset-id" in issue for issue in issues)


def test_unmatched_slot_flags_missing_fields():
    slot = {"tag": "unmatched", "id": "u", "attrs": {}}
    issues = fd.unmatched_slot_issues(slot)
    assert any("data-unmatched-duration" in issue for issue in issues)
    assert any("data-unmatched-requirement" in issue for issue in issues)


def test_unmatched_slot_issues_enforces_source_free_positive_duration_and_bounds():
    slot = fd.create_unmatched_slot("将军出征镜头", 1.0)
    slot["attrs"].update({
        "at": "-1",
        "data-unmatched-duration": "0",
        "data-unmatched-requirement": "x" * 2001,
        "src": "",
        "data-asset-id": "",
    })

    issues = fd.unmatched_slot_issues(slot)
    assert any("at" in issue for issue in issues)
    assert any("data-unmatched-duration" in issue for issue in issues)
    assert any("2000" in issue for issue in issues)
    assert any("不能包含 src" in issue for issue in issues)
    assert any("不能包含 data-asset-id" in issue for issue in issues)


def test_unmatched_slot_only_counts_in_its_own_track():
    doc = fd.parse_film(UNMATCHED_SAMPLE)
    tracks = {track["id"]: track for track in doc["tracks"]}
    assert fd.unmatched_slots(doc)[0]["id"] == "u1"
    # the real video clip is not an unmatched slot
    video_ids = [clip["id"] for clip in tracks["video-main"]["clips"] if clip["tag"] != "unmatched"]
    assert video_ids == ["clip-a"]

def test_unmatched_move_preserves_identity_requirement_reason_and_duration():
    doc = fd.parse_film(UNMATCHED_SAMPLE)
    expanded, _ = fd.apply_ops(doc, [{
        "op": "track_add", "track_id": "video-broll", "label": "B-roll", "index": 1,
    }])
    original_requirement = fd.unmatched_slots(expanded)[0]["attrs"]["data-unmatched-requirement"]

    moved, normalized = fd.apply_ops(expanded, [{
        "op": "move", "clip": "u1", "track_id": "video-broll", "at": 6.0,
    }])

    slot = fd.unmatched_slots(moved)[0]
    assert slot["id"] == "u1"
    assert slot["tag"] == "unmatched"
    assert next(track["id"] for track in moved["tracks"] if slot in track["clips"]) == "video-broll"
    assert slot["attrs"]["at"] == "6"
    assert slot["attrs"]["data-unmatched-duration"] == "3.5"
    assert slot["attrs"]["data-unmatched-requirement"] == original_requirement
    assert slot["attrs"]["data-unmatched-reason"] == "NO_CANDIDATE"
    assert "src" not in slot["attrs"]
    assert "data-asset-id" not in slot["attrs"]
    assert normalized == [{"op": "move", "clip": "u1", "track_id": "video-broll", "at": "6"}]


def test_unmatched_trim_start_updates_only_position_and_explicit_duration():
    doc = fd.parse_film(UNMATCHED_SAMPLE)
    original_requirement = fd.unmatched_slots(doc)[0]["attrs"]["data-unmatched-requirement"]

    trimmed, normalized = fd.apply_ops(doc, [{
        "op": "trim", "clip": "u1", "edge": "start", "at": 5.0,
    }])

    slot = fd.unmatched_slots(trimmed)[0]
    assert slot["id"] == "u1"
    assert slot["tag"] == "unmatched"
    assert slot["attrs"]["at"] == "5"
    assert slot["attrs"]["data-unmatched-duration"] == "2.5"
    assert slot["attrs"]["data-unmatched-requirement"] == original_requirement
    assert slot["attrs"]["data-unmatched-reason"] == "NO_CANDIDATE"
    assert "src" not in slot["attrs"]
    assert normalized == [{"op": "trim", "clip": "u1", "edge": "start", "at": "5"}]
    restored = fd.parse_film(fd.serialize_film(trimmed))
    assert fd.unmatched_slots(restored)[0]["attrs"]["data-unmatched-duration"] == "2.5"


def test_unmatched_trim_end_updates_only_explicit_duration():
    doc = fd.parse_film(UNMATCHED_SAMPLE)
    original_requirement = fd.unmatched_slots(doc)[0]["attrs"]["data-unmatched-requirement"]

    trimmed, normalized = fd.apply_ops(doc, [{
        "op": "trim", "clip": "u1", "edge": "end", "end": 6.0,
    }])

    slot = fd.unmatched_slots(trimmed)[0]
    assert slot["id"] == "u1"
    assert slot["attrs"]["at"] == "4"
    assert slot["attrs"]["data-unmatched-duration"] == "2"
    assert slot["attrs"]["data-unmatched-requirement"] == original_requirement
    assert slot["attrs"]["data-unmatched-reason"] == "NO_CANDIDATE"
    assert "src" not in slot["attrs"]
    assert normalized == [{"op": "trim", "clip": "u1", "edge": "end", "end": "6"}]


def test_unmatched_trim_rejects_zero_or_negative_duration_without_mutating_input():
    import pytest

    doc = fd.parse_film(UNMATCHED_SAMPLE)
    before = fd.serialize_film(doc)
    with pytest.raises(fd.FilmError):
        fd.apply_ops(doc, [{"op": "trim", "clip": "u1", "edge": "end", "end": 4.0}])
    assert fd.serialize_film(doc) == before


def test_unmatched_split_is_explicitly_rejected_before_any_mutation():
    doc = fd.parse_film(UNMATCHED_SAMPLE)
    before = fd.serialize_film(doc)

    with pytest.raises(fd.FilmError) as exc:
        fd.apply_ops(doc, [{"op": "split", "clip": "u1", "at": 5.0, "new_id": "u1-right"}])

    assert exc.value.code == "UNMATCHED_SPLIT_UNSUPPORTED"
    assert fd.serialize_film(doc) == before
    assert [slot["id"] for slot in fd.unmatched_slots(doc)] == ["u1"]


def test_parser_rejects_unmatched_schema_violations_and_validation_reports_them():
    long_requirement = "x" * 2001
    malformed_tags = [
        (
            '<unmatched at="4" data-unmatched-duration="1" '
            'data-unmatched-requirement="将军出征镜头"></unmatched>',
            "clip.id",
        ),
        (
            '<unmatched id="u1" at="4" data-unmatched-duration="1" '
            'data-unmatched-requirement="将军出征镜头" data-asset-id=""></unmatched>',
            "attrs.data-asset-id:forbidden",
        ),
        (
            '<unmatched id="u1" at="4" data-unmatched-duration="1" '
            'data-unmatched-requirement="' + long_requirement + '"></unmatched>',
            "attrs.data-unmatched-requirement:max_length",
        ),
    ]

    for malformed_tag, expected_field in malformed_tags:
        malformed = UNMATCHED_SAMPLE.replace(VALID_UNMATCHED_TAG, malformed_tag)
        with pytest.raises(fd.FilmError):
            fd.parse_film(malformed)

        validation_doc, diagnostics = fd.parse_film_for_validation(malformed)
        assert len(fd.unmatched_slots(validation_doc)) == 1
        assert len(diagnostics) == 1
        assert expected_field in diagnostics[0]["invalid_fields"]
