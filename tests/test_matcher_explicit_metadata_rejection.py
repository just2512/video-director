"""Explicit metadata contradictions are hard rejections, not ranking hints."""
from video_director.matcher import match_assets, retrieve_candidates
from video_director.models import AssetRef


def _asset(aid, filename, keywords):
    return AssetRef(
        id=aid, type="video", file=f"/tmp/{filename}",
        description="", keywords=list(keywords), duration=8.0,
    )


def test_must_not_show_exact_keyword_conflict_is_rejected_with_provenance():
    assets = {
        "conflict": _asset("conflict", "coffee-close.mp4", ["咖啡特写", "酒瓶"]),
        "eligible": _asset("eligible", "coffee-shop.mp4", ["咖啡特写"]),
    }
    rejected = []
    candidates = retrieve_candidates(
        {"id": "S1", "text": "咖啡特写", "must_not_show": ["酒瓶"]},
        assets, rejections_out=rejected,
    )

    assert "conflict" not in [item.asset_id for item in candidates]
    assert [item.asset_id for item in candidates] == ["eligible"]
    assert rejected == [{
        "asset_id": "conflict",
        "status": "REJECTED",
        "reason": "MUST_NOT_SHOW_METADATA_CONFLICT",
        "evidence": [{
            "constraint": "酒瓶",
            "source": "asset_keywords",
            "evidence": "酒瓶",
            "reason": "EXACT_METADATA_MATCH_FOR_MUST_NOT_SHOW",
        }],
    }]


def test_llm_rank_cannot_override_explicit_must_not_show_rejection():
    assets = {"conflict": _asset("conflict", "coffee-close.mp4", ["咖啡特写", "酒瓶"])}
    candidates_out = []
    matches_out = []

    assignments = match_assets(
        [{"id": "S1", "text": "咖啡特写", "must_not_show": ["酒瓶"]}],
        assets,
        llm_call=lambda _prompt: '{"assignments":[{"scene_id":"S1","asset_id":"conflict"}]}',
        candidate_results_out=candidates_out,
        match_results_out=matches_out,
    )

    assert assignments == {}
    assert candidates_out[0]["candidates"] == []
    assert candidates_out[0]["rejected_candidates"][0]["asset_id"] == "conflict"
    assert matches_out[0]["status"] == "UNMATCHED"
    assert matches_out[0]["reason"] == "NO_CANDIDATE_SURVIVED_EXPLICIT_METADATA_CONSTRAINT"


def test_missing_must_show_metadata_is_not_treated_as_visual_rejection():
    assets = {"candidate": _asset("candidate", "coffee-close.mp4", ["咖啡特写"])}
    candidates = retrieve_candidates(
        {"id": "S1", "text": "咖啡特写", "must_show": ["人物停顿"]}, assets,
    )
    assert [item.asset_id for item in candidates] == ["candidate"]
    assert candidates[0].provenance["constraints"]["evaluation"] == "NOT_EVALUATED_BY_DETERMINISTIC_METADATA_RETRIEVER"


def test_filename_negative_requires_exact_full_stem_not_chinese_bigram():
    assets = {
        "negated": _asset("negated", "无酒瓶场景.mp4", ["咖啡特写"]),
        "explicit": _asset("explicit", "酒瓶.mp4", ["咖啡特写"]),
    }
    rejected = []
    candidates = retrieve_candidates(
        {"id": "S1", "text": "咖啡特写", "must_not_show": ["酒瓶"]},
        assets, rejections_out=rejected,
    )
    assert [item.asset_id for item in candidates] == ["negated"]
    assert [item["asset_id"] for item in rejected] == ["explicit"]
