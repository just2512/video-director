from __future__ import annotations

import pytest

from video_director.film_document import create_unmatched_slot
from video_director.film_unmatched_qc import build_unmatched_qc_issues


def _document(*clips, track_id="video-main"):
    return {"tracks": [{"id": track_id, "clips": list(clips)}]}


def _slot(*, clip_id="slot-1", at=2.5, duration=3.0, requirement="A close-up of the key", reason="NO_CANDIDATE"):
    return create_unmatched_slot(
        requirement,
        duration,
        at=at,
        reason=reason,
        clip_id=clip_id,
    )


def test_valid_unmatched_slot_creates_location_rich_blocking_issue():
    slot = _slot()
    issues = build_unmatched_qc_issues(_document(slot))

    assert issues == [{
        "code": "UNMATCHED_SLOT_PRESENT",
        "severity": "BLOCKING",
        "clip_id": "slot-1",
        "track_id": "video-main",
        "at": 2.5,
        "duration": 3.0,
        "requirement": "A close-up of the key",
        "reason": "NO_CANDIDATE",
        "track_index": 0,
        "clip_index": 0,
        "blocking": True,
    }]


def test_multiple_slots_preserve_track_and_clip_order():
    first = _slot(clip_id="slot-a", at=0, duration=1, requirement="First")
    second = _slot(clip_id="slot-b", at=4, duration=2, requirement="Second")
    document = {
        "tracks": [
            {"id": "video-main", "clips": [first]},
            {"id": "video-broll", "clips": [second]},
        ]
    }

    issues = build_unmatched_qc_issues(document)

    assert [issue["clip_id"] for issue in issues] == ["slot-a", "slot-b"]
    assert [issue["track_id"] for issue in issues] == ["video-main", "video-broll"]
    assert [issue["track_index"] for issue in issues] == [0, 1]


def test_intentional_gap_and_regular_media_are_not_unmatched_blockers():
    gap = {"tag": "gap", "id": "gap-1", "attrs": {"at": "1", "duration": "2"}}
    video = {"tag": "video", "id": "video-1", "attrs": {"at": "3", "src": "media.mp4"}}

    assert build_unmatched_qc_issues(_document(gap, video)) == []


def test_no_unmatched_slots_returns_no_unmatched_issues():
    assert build_unmatched_qc_issues({"tracks": [{"id": "video-main", "clips": []}]}) == []


def test_missing_or_empty_clip_id_is_a_blocking_structure_error():
    slot = _slot()
    slot.pop("id")

    issue = build_unmatched_qc_issues(_document(slot))[0]

    assert issue["code"] == "UNMATCHED_SLOT_INVALID"
    assert issue["severity"] == "ERROR"
    assert issue["blocking"] is True
    assert "clip.id" in issue["invalid_fields"]
    assert issue["clip_id"] is None


def test_duplicate_slot_ids_mark_each_duplicate_as_invalid():
    first = _slot(clip_id="duplicate")
    second = _slot(clip_id="duplicate", at=5)

    issues = build_unmatched_qc_issues(_document(first, second))

    assert len(issues) == 2
    assert all(issue["code"] == "UNMATCHED_SLOT_INVALID" for issue in issues)
    assert all("clip.id:duplicate" in issue["invalid_fields"] for issue in issues)


def test_slot_id_must_be_unique_against_every_clip_tag():
    slot = _slot(clip_id="shared-id")
    ordinary_video = {
        "tag": "video",
        "id": "shared-id",
        "attrs": {"at": "0", "src": "real.mp4"},
    }
    document = {
        "tracks": [
            {"id": "video-main", "clips": [ordinary_video]},
            {"id": "video-broll", "clips": [slot]},
        ]
    }

    issue = build_unmatched_qc_issues(document)[0]

    assert issue["code"] == "UNMATCHED_SLOT_INVALID"
    assert "clip.id:duplicate" in issue["invalid_fields"]


def test_missing_track_id_is_reported_as_invalid():
    issue = build_unmatched_qc_issues({"tracks": [{"clips": [_slot()]}]})[0]

    assert issue["code"] == "UNMATCHED_SLOT_INVALID"
    assert "track.id" in issue["invalid_fields"]
    assert issue["track_id"] is None


@pytest.mark.parametrize("duration", [None, "", "abc", 0, -1, float("nan"), float("inf"), True])
def test_non_positive_missing_or_non_finite_duration_is_invalid(duration):
    slot = _slot()
    if duration is None:
        slot["attrs"].pop("data-unmatched-duration")
    else:
        slot["attrs"]["data-unmatched-duration"] = duration

    issue = build_unmatched_qc_issues(_document(slot))[0]

    assert issue["code"] == "UNMATCHED_SLOT_INVALID"
    assert "attrs.data-unmatched-duration" in issue["invalid_fields"]


@pytest.mark.parametrize("at", [None, "abc", -0.1, float("nan"), float("inf"), True])
def test_invalid_timeline_start_is_reported(at):
    slot = _slot()
    if at is None:
        slot["attrs"].pop("at")
    else:
        slot["attrs"]["at"] = at

    issue = build_unmatched_qc_issues(_document(slot))[0]

    assert issue["code"] == "UNMATCHED_SLOT_INVALID"
    assert "attrs.at" in issue["invalid_fields"]


@pytest.mark.parametrize("requirement", [None, "", "   ", 3, "x" * 2001])
def test_missing_blank_non_text_or_oversized_requirement_is_invalid(requirement):
    slot = _slot()
    if requirement is None:
        slot["attrs"].pop("data-unmatched-requirement")
    else:
        slot["attrs"]["data-unmatched-requirement"] = requirement

    issue = build_unmatched_qc_issues(_document(slot))[0]

    assert issue["code"] == "UNMATCHED_SLOT_INVALID"
    assert any(field.startswith("attrs.data-unmatched-requirement") for field in issue["invalid_fields"])


@pytest.mark.parametrize("forbidden", ["src", "data-asset-id"])
def test_fabricated_media_reference_is_forbidden_even_when_empty(forbidden):
    slot = _slot()
    slot["attrs"][forbidden] = ""

    issue = build_unmatched_qc_issues(_document(slot))[0]

    assert issue["code"] == "UNMATCHED_SLOT_INVALID"
    assert f"attrs.{forbidden}:forbidden" in issue["invalid_fields"]


def test_missing_reason_is_normalized_to_unspecified():
    slot = _slot()
    slot["attrs"].pop("data-unmatched-reason")

    issue = build_unmatched_qc_issues(_document(slot))[0]

    assert issue["code"] == "UNMATCHED_SLOT_PRESENT"
    assert issue["reason"] == "UNSPECIFIED"


def test_non_text_reason_is_invalid():
    slot = _slot()
    slot["attrs"]["data-unmatched-reason"] = {"reason": "NO_CANDIDATE"}

    issue = build_unmatched_qc_issues(_document(slot))[0]

    assert issue["code"] == "UNMATCHED_SLOT_INVALID"
    assert "attrs.data-unmatched-reason" in issue["invalid_fields"]


def test_invalid_attributes_do_not_leak_source_paths_into_qc_issue():
    slot = _slot()
    slot["attrs"]["src"] = r"C:\private\source\secret.mp4"
    slot["attrs"]["data-asset-id"] = "invented-asset"

    issue = build_unmatched_qc_issues(_document(slot))[0]
    serialized = repr(issue)

    assert issue["code"] == "UNMATCHED_SLOT_INVALID"
    assert "secret.mp4" not in serialized
    assert "invented-asset" not in serialized


def test_non_mapping_document_is_rejected_explicitly():
    with pytest.raises(TypeError, match="document must be a mapping"):
        build_unmatched_qc_issues([])

@pytest.mark.parametrize(
    ("tracks", "message"),
    [
        (None, "document.tracks must be a list"),
        ([None], r"document.tracks\[0\] must be a mapping"),
        ([{"id": "video-main", "clips": None}], r"document.tracks\[0\].clips must be a list"),
        ([{"id": "video-main", "clips": [None]}], r"document.tracks\[0\].clips\[0\] must be a mapping"),
    ],
)
def test_malformed_document_containers_fail_closed(tracks, message):
    with pytest.raises(TypeError, match=message):
        build_unmatched_qc_issues({"tracks": tracks})
