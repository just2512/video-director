"""P0' regression tests for explicit must-not-show metadata conflicts."""

from video_director import matcher
from video_director.models import AssetRef


def _asset(asset_id="a1", *, file="/assets/clip.mp4", keywords=None, description=""):
    return AssetRef(
        id=asset_id,
        type="video",
        file=file,
        duration=4.0,
        keywords=keywords or [],
        description=description,
    )


def test_exact_prohibited_keyword_is_rejected_with_auditable_evidence():
    rejected = []
    candidates = matcher.retrieve_candidates(
        {"id": "S01", "text": "人物特写", "must_not_show": "酒瓶"},
        {"a1": _asset(keywords=["酒瓶"])},
        rejections_out=rejected,
    )

    assert candidates == []
    assert rejected == [{
        "asset_id": "a1",
        "status": "REJECTED",
        "reason": "MUST_NOT_SHOW_METADATA_CONFLICT",
        "evidence": [{
            "constraint": "酒瓶",
            "source": "asset_keywords",
            "evidence": "酒瓶",
            "reason": "EXACT_METADATA_MATCH_FOR_MUST_NOT_SHOW",
        }],
    }]


def test_exact_prohibited_filename_stem_is_rejected():
    rejected = []
    candidates = matcher.retrieve_candidates(
        {"id": "S01", "text": "人物特写", "must_not_show": ["酒瓶"]},
        {"a1": _asset(file="/assets/酒瓶.mp4")},
        rejections_out=rejected,
    )

    assert candidates == []
    assert rejected[0]["evidence"][0]["source"] == "filename_stem"


def test_partial_filename_overlap_is_not_promoted_to_a_visual_conflict():
    rejected = []
    candidates = matcher.retrieve_candidates(
        {"id": "S01", "text": "历史场景", "must_not_show": "酒瓶"},
        {"a1": _asset(file="/assets/无酒瓶场景.mp4", keywords=["历史场景"])},
        rejections_out=rejected,
    )

    assert len(candidates) == 1
    assert rejected == []


def test_llm_selection_cannot_override_explicit_metadata_conflict():
    scene = {
        "id": "S01",
        "text": "人物特写",
        "must_not_show": "酒瓶",
    }
    candidate_rows = []
    match_rows = []

    assignments = matcher.match_assets(
        [scene],
        {"a1": _asset(keywords=["酒瓶"])},
        llm_call=lambda _prompt: (
            '{"assignments": [{"scene_id": "S01", "asset_id": "a1"}]}'
        ),
        candidate_results_out=candidate_rows,
        match_results_out=match_rows,
    )

    assert assignments == {}
    assert match_rows[0]["status"] == "UNMATCHED"
    assert match_rows[0]["reason"] == "NO_CANDIDATE_SURVIVED_EXPLICIT_METADATA_CONSTRAINT"
    assert candidate_rows[0]["rejected_candidates"][0]["asset_id"] == "a1"
