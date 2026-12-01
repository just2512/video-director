"""P0' multi-candidate retrieval, global assignment and explicit unmatched tests."""
from video_director.matcher import (
    Candidate,
    CandidateRetriever,
    _global_unique_assignment,
    match_assets,
    retrieve_candidates,
)
from video_director.models import AssetRef


def _asset(aid, filename, description="", keywords=None, duration=8.0):
    return AssetRef(
        id=aid,
        type="video",
        file=f"/tmp/{filename}",
        description=description,
        keywords=list(keywords or []),
        duration=duration,
    )


def test_retriever_returns_all_positive_candidates_in_rank_order():
    assets = {
        "coffee-close": _asset("coffee-close", "coffee-close.mp4", keywords=["咖啡特写"]),
        "coffee-shop": _asset("coffee-shop", "coffee-shop.mp4", description="咖啡店内景"),
        "chart": _asset("chart", "chart.mp4", keywords=["数据图表"]),
    }
    candidates = retrieve_candidates("咖啡特写", assets)

    assert len(candidates) == 2
    assert candidates[0].asset_id == "coffee-close"
    assert candidates[0].score > candidates[1].score
    assert candidates[0].start == 0.0
    assert candidates[0].end == 8.0
    assert candidates[0].provenance["source"] == "deterministic"
    assert candidates[0].score_components


def test_global_assignment_optimizes_total_score_not_scene_greedy_order():
    scenes = [{"id": "S1"}, {"id": "S2"}]
    candidates = {
        "S1": [
            Candidate("A", score_components={"evidence": 10.0}),
            Candidate("B", score_components={"evidence": 9.0}),
        ],
        "S2": [
            Candidate("A", score_components={"evidence": 8.0}),
        ],
    }

    assert _global_unique_assignment(scenes, candidates) == {"S1": "B", "S2": "A"}


def test_no_positive_candidate_produces_explicit_unmatched():
    scenes = [{"id": "S1", "text": "完全无关的火星基地"}]
    assets = {"a": _asset("a", "clip-a.mp4", description="", keywords=[])}
    candidates_out = []
    results_out = []

    assignments = match_assets(
        scenes, assets, candidate_results_out=candidates_out,
        match_results_out=results_out,
    )

    assert assignments == {}
    assert candidates_out == [{"scene_id": "S1", "candidates": []}]
    assert results_out[0]["status"] == "UNMATCHED"
    assert results_out[0]["reason"] == "NO_POSITIVE_RETRIEVAL_CANDIDATE"


def test_reuse_when_needed_only_after_unique_global_allocation_is_exhausted():
    scenes = [
        {"id": "S1", "text": "咖啡特写"},
        {"id": "S2", "text": "咖啡特写"},
    ]
    assets = {"coffee": _asset("coffee", "coffee.mp4", keywords=["咖啡特写"])}
    results = []

    assignments = match_assets(scenes, assets, match_results_out=results)

    assert assignments == {"S1": "coffee", "S2": "coffee"}
    assert all(row["status"] == "MATCHED" for row in results)


def test_never_reuse_leaves_exhausted_scene_unmatched():
    scenes = [
        {"id": "S1", "text": "咖啡特写"},
        {"id": "S2", "text": "咖啡特写"},
    ]
    assets = {"coffee": _asset("coffee", "coffee.mp4", keywords=["咖啡特写"])}
    results = []

    assignments = match_assets(
        scenes,
        assets,
        policy_by_scene={"S2": {"reuse_policy": "never_reuse"}},
        match_results_out=results,
    )

    assert assignments == {"S1": "coffee"}
    assert results[0]["status"] == "MATCHED"
    assert results[1]["status"] == "UNMATCHED"
    assert results[1]["reason"] == "REUSE_POLICY_NEVER_REUSE_OR_ALLOCATION_REJECTED"


def test_llm_candidate_is_preserved_as_provenance_without_sequential_fallback():
    scenes = [{"id": "S1", "text": "咖啡特写"}]
    assets = {
        "a": _asset("a", "a.mp4", keywords=["咖啡特写"]),
        "b": _asset("b", "b.mp4", keywords=["咖啡店"]),
    }
    provenance = {}

    def llm(_prompt):
        return '{"assignments":[{"scene_id":"S1","asset_id":"b"}]}'

    assignments = match_assets(scenes, assets, llm, provenance_out=provenance)

    assert assignments["S1"] == "b"
    assert provenance["S1"] == "llm"



def test_global_assignment_maximizes_match_count_before_raw_score():
    scenes = [{"id": "S1"}, {"id": "S2"}]
    candidates = {
        "S1": [
            Candidate("A", score_components={"evidence": 100.0}),
            Candidate("B", score_components={"evidence": 1.0}),
        ],
        "S2": [
            Candidate("A", score_components={"evidence": 0.5}),
        ],
    }

    # Two positive assignments (S1->B, S2->A) outrank one high-score match
    # plus an unmatched scene (S1->A).
    assert _global_unique_assignment(scenes, candidates) == {"S1": "B", "S2": "A"}



def test_candidate_retriever_adapter_is_the_replaceable_material_boundary():
    assets = {"coffee": _asset("coffee", "coffee.mp4", keywords=["咖啡特写"])}
    retriever = CandidateRetriever(assets)

    candidates = retriever.retrieve({
        "id": "S1",
        "text": "咖啡特写",
        "must_show": ["咖啡杯"],
        "must_not_show": ["酒瓶"],
    })

    assert [item.asset_id for item in candidates] == ["coffee"]
    constraints = candidates[0].provenance["constraints"]
    assert constraints["must_show"] == ["咖啡杯"]
    assert constraints["must_not_show"] == ["酒瓶"]
    assert constraints["evaluation"] == "NOT_EVALUATED_BY_DETERMINISTIC_METADATA_RETRIEVER"
