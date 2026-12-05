# -*- coding: utf-8 -*-
"""Contracts for the first-class unmatched timeline slot (FilmDocument UNMATCHED)."""
from __future__ import annotations

from video_director import film_document as fd


UNMATCHED_SAMPLE = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=1920,height=1080"><style>body{margin:0}</style></head>
<body>
<section id="video-main" data-label="主画面">
<video id="clip-a" src="../assets/a.mp4#t=0,4" at="0"></video>
<unmatched id="u1" at="4" data-unmatched-duration="3.5" data-unmatched-requirement="将军出征镜头" data-unmatched-reason="NO_CANDIDATE"></unmatched>
</section>
</body></html>'''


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
    import pytest
    with pytest.raises(fd.FilmError):
        fd.create_unmatched_slot("   ", 1.0)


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


def test_unmatched_slot_only_counts_in_its_own_track():
    doc = fd.parse_film(UNMATCHED_SAMPLE)
    tracks = {track["id"]: track for track in doc["tracks"]}
    assert fd.unmatched_slots(doc)[0]["id"] == "u1"
    # the real video clip is not an unmatched slot
    video_ids = [clip["id"] for clip in tracks["video-main"]["clips"] if clip["tag"] != "unmatched"]
    assert video_ids == ["clip-a"]