"""P0' multi-candidate retrieval, global assignment and explicit unmatched tests."""

from itertools import product

import pytest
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


def test_reuse_fallback_is_not_added_to_global_reservation_map(monkeypatch):
    from video_director import matcher

    scenes = [
        {"id": "S1", "text": "咖啡特写"},
        {"id": "S2", "text": "咖啡特写"},
    ]
    assets = {
        "coffee": _asset("coffee", "coffee.mp4", keywords=["咖啡特写"]),
    }
    observed_reservations = {}
    original_enforce = matcher.enforce_assignments

    def capture_reservations(*args, **kwargs):
        observed_reservations.update(kwargs["reserved_asset_ids_by_scene"])
        return original_enforce(*args, **kwargs)

    monkeypatch.setattr(matcher, "enforce_assignments", capture_reservations)
    assignments = matcher.match_assets(scenes, assets)

    assert assignments == {"S1": "coffee", "S2": "coffee"}
    # S1 owns the first-pass unique allocation. S2 is a later reuse fallback,
    # so it sees S1's reservation but must not reserve the same asset in turn.
    assert observed_reservations == {"S1": [], "S2": ["coffee"]}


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



def test_llm_only_candidate_marks_unmeasured_channels_separately():
    scenes = [{"id": "S1", "text": "scene"}]
    assets = {"opaque": _asset("opaque", "clip.mp4")}
    candidates_out = []

    # The generic filename "clip" has only incidental one-character overlap
    # with "scene"; an unused-asset preference must not promote it to evidence.
    assert retrieve_candidates("scene", assets) == []

    assignments = match_assets(
        scenes,
        assets,
        lambda _prompt: '{"assignments":[{"scene_id":"S1","asset_id":"opaque"}]}',
        candidate_results_out=candidates_out,
    )

    assert assignments == {"S1": "opaque"}
    candidate = candidates_out[0]["candidates"][0]
    status = candidate["score_component_status"]
    assert status["keyword_overlap"] == "NOT_EVALUATED"
    assert status["filename_metadata_overlap"] == "NOT_EVALUATED"
    assert status["description_overlap"] == "NOT_EVALUATED"
    assert status["embedding"] == "NOT_INTEGRATED"
    assert status["ocr"] == "NOT_INTEGRATED"
    assert status["asr"] == "NOT_INTEGRATED"
    assert status["llm_rank_preference"] == "RANKING_ADJUSTMENT"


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


def test_candidate_exposes_scored_and_not_integrated_channels():
    assets = {
        "with-description": _asset(
            "with-description", "coffee-close.mp4",
            description="\u5496\u5561\u5e97\u5185\u666f", keywords=["\u5496\u5561\u7279\u5199"],
        ),
        "without-description": _asset(
            "without-description", "coffee-shop.mp4",
            description="", keywords=["\u5496\u5561\u7279\u5199"],
        ),
    }
    candidates = {
        item.asset_id: item
        for item in retrieve_candidates("\u5496\u5561\u7279\u5199", assets)
    }

    with_description = candidates["with-description"]
    without_description = candidates["without-description"]
    assert "filename_metadata_overlap" in with_description.score_components
    assert with_description.score_component_status["keyword_overlap"] == "EVALUATED"
    assert with_description.score_component_status["filename_metadata_overlap"] == "EVALUATED"
    assert with_description.score_component_status["description_overlap"] == "EVALUATED"
    assert without_description.score_component_status["description_overlap"] == "NOT_PROVIDED"
    for channel in ("embedding", "ocr", "asr"):
        assert with_description.score_component_status[channel] == "NOT_INTEGRATED"
    serialized = with_description.to_dict()
    assert serialized["score_component_status"] == with_description.score_component_status
    assert with_description.score == 2.6
    assert with_description.score == sum(with_description.score_components.values())
    assert "unused_asset_preference" not in with_description.provenance["evidence"]
    assert "unused_asset_preference" in with_description.provenance["ranking_adjustments"]


def test_global_assignment_matches_exhaustive_oracle_for_all_small_candidate_graphs():
    """Exhaustively check cardinality-first, then normalized-score assignment.

    Two scenes and three assets produce 729 possible sparse/dense weighted
    candidate graphs when each edge is absent, weak, or strong. The oracle
    enumerates every legal assignment; the Hungarian result must be optimal.
    """
    scene_ids = ["S1", "S2"]
    asset_ids = ["A", "B", "C"]
    edge_values = (None, 0.25, 0.75)

    for graph in product(edge_values, repeat=len(scene_ids) * len(asset_ids)):
        candidates_by_scene = {}
        normalized = {}
        offset = 0
        for sid in scene_ids:
            row = graph[offset:offset + len(asset_ids)]
            offset += len(asset_ids)
            candidates = [
                Candidate(aid, score_components={"evidence": score})
                for aid, score in zip(asset_ids, row)
                if score is not None
            ]
            candidates_by_scene[sid] = candidates
            scale = max((candidate.score for candidate in candidates), default=0.0)
            if scale > 0:
                for candidate in candidates:
                    normalized[(sid, candidate.asset_id)] = candidate.score / scale

        actual = _global_unique_assignment(
            [{"id": sid} for sid in scene_ids], candidates_by_scene,
        )
        assert len(actual) == len(set(actual.values()))
        assert all((sid, aid) in normalized and normalized[(sid, aid)] > 0
                   for sid, aid in actual.items())

        best_cardinality = -1
        best_weight = -1.0
        for choices in product([None, *asset_ids], repeat=len(scene_ids)):
            selected = [(sid, aid) for sid, aid in zip(scene_ids, choices) if aid]
            if len({aid for _, aid in selected}) != len(selected):
                continue
            if any((sid, aid) not in normalized for sid, aid in selected):
                continue
            cardinality = len(selected)
            weight = sum(normalized[(sid, aid)] for sid, aid in selected)
            if (cardinality, weight) > (best_cardinality, best_weight):
                best_cardinality, best_weight = cardinality, weight

        actual_weight = sum(normalized[(sid, aid)] for sid, aid in actual.items())
        assert len(actual) == best_cardinality
        assert abs(actual_weight - best_weight) < 1e-9


def test_local_embedding_candidates_are_merged_without_a_cosine_reject_threshold(monkeypatch):
    """Visual-only candidates keep their actual shot bounds during rank fusion."""
    import sys
    import types

    assets = {
        "metadata": _asset("metadata", "coffee-close.mp4", keywords=["咖啡特写"]),
        "visual-only": _asset("visual-only", "opaque-video.mp4", keywords=[]),
    }
    fake = types.ModuleType("video_director.local_embedding_retriever")
    fake.get_configured_provider = lambda: object()
    fake.rank_assets_by_embedding = lambda text, rows, provider=None: [
        {
            "asset_id": "visual-only",
            "score": 0.91,
            "start": 3.0,
            "end": 5.0,
            "provenance": {"provider": "cn-clip", "input_mode": "frame_aggregate"},
        },
        {
            "asset_id": "metadata",
            "score": 0.72,
            "provenance": {"provider": "cn-clip", "input_mode": "frame_aggregate"},
        },
    ]
    monkeypatch.setitem(sys.modules, "video_director.local_embedding_retriever", fake)

    candidates = CandidateRetriever(assets).retrieve({"id": "S1", "text": "咖啡特写"})
    by_id = {item.asset_id: item for item in candidates}

    assert set(by_id) == {"metadata", "visual-only"}
    assert by_id["visual-only"].score_component_status["embedding"] == "EVALUATED"
    assert by_id["visual-only"].score_components["embedding"] == 0.91
    assert by_id["visual-only"].start == 3.0
    assert by_id["visual-only"].end == 5.0
    assert by_id["visual-only"].provenance["source"] == "local_embedding"
    assert by_id["metadata"].provenance["source"] == "hybrid"
    assert by_id["metadata"].provenance["retrieval_fusion"]["used_for"] == "ranking_only"
    assert all(item.score > 0 for item in candidates)


def test_local_embedding_uses_visual_intent_while_metadata_uses_full_scene_text(monkeypatch):
    import sys
    import types

    assets = {
        "metadata": _asset("metadata", "long-narration.mp4", keywords=["咖啡"]),
        "visual": _asset("visual", "opaque-video.mp4", keywords=[]),
    }
    seen_queries = []
    fake = types.ModuleType("video_director.local_embedding_retriever")
    fake.get_configured_provider = lambda: object()

    def rank(query, rows, provider=None):
        seen_queries.append(query)
        return [{
            "asset_id": "visual",
            "score": 0.88,
            "start": 2.0,
            "end": 4.0,
            "provenance": {"provider": "cn-clip", "input_mode": "frame_aggregate"},
        }]

    fake.rank_assets_by_embedding = rank
    monkeypatch.setitem(sys.modules, "video_director.local_embedding_retriever", fake)

    candidates = CandidateRetriever(assets).retrieve({
        "id": "S1",
        "text": "一段较长的叙事旁白，描述事情背景、原因和结果，但不是画面检索短句",
        "embedding_query": "咖啡制作过程的近景特写",
    })

    assert seen_queries == ["咖啡制作过程的近景特写"]
    visual = next(item for item in candidates if item.asset_id == "visual")
    assert visual.provenance["embedding"]["query_source"] == "director_visual_intent"


def test_local_embedding_does_not_resurrect_must_not_show_rejected_assets(monkeypatch):
    import sys
    import types

    assets = {
        "blocked": _asset("blocked", "wine-bottle.mp4", keywords=["酒瓶"]),
        "safe": _asset("safe", "coffee.mp4", keywords=["咖啡"]),
    }
    fake = types.ModuleType("video_director.local_embedding_retriever")
    fake.get_configured_provider = lambda: object()
    fake.rank_assets_by_embedding = lambda text, rows, provider=None: [
        {"asset_id": "blocked", "score": 0.99, "provenance": {}},
        {"asset_id": "safe", "score": 0.60, "provenance": {}},
    ]
    monkeypatch.setitem(sys.modules, "video_director.local_embedding_retriever", fake)

    candidates = CandidateRetriever(assets).retrieve({
        "id": "S1", "text": "咖啡", "must_not_show": ["酒瓶"],
    })

    assert [item.asset_id for item in candidates] == ["safe"]


def test_candidate_retriever_keeps_deterministic_path_when_local_provider_missing(monkeypatch):
    import sys
    import types

    assets = {"coffee": _asset("coffee", "coffee.mp4", keywords=["咖啡"])}
    fake = types.ModuleType("video_director.local_embedding_retriever")
    fake.get_configured_provider = lambda: None
    fake.rank_assets_by_embedding = lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("ranker must not run without a configured local provider")
    )
    monkeypatch.setitem(sys.modules, "video_director.local_embedding_retriever", fake)

    candidates = CandidateRetriever(assets).retrieve("咖啡")

    assert len(candidates) == 1
    assert candidates[0].provenance["source"] == "deterministic"
    assert "embedding" not in candidates[0].score_components


def test_llm_selection_joins_visual_and_metadata_rank_fusion_when_rn50_is_active(monkeypatch):
    import sys
    import types

    assets = {
        "metadata": _asset("metadata", "coffee-close.mp4", keywords=["咖啡特写"]),
        "visual": _asset("visual", "clip.mp4", keywords=[]),
    }
    fake = types.ModuleType("video_director.local_embedding_retriever")
    fake.get_configured_provider = lambda: object()
    fake.rank_assets_by_embedding = lambda text, rows, provider=None: [
        {"asset_id": "visual", "score": 0.92, "provenance": {"provider": "cn-clip"}},
        {"asset_id": "metadata", "score": 0.70, "provenance": {"provider": "cn-clip"}},
    ]
    monkeypatch.setitem(sys.modules, "video_director.local_embedding_retriever", fake)
    candidate_results = []

    assignments = match_assets(
        [{"id": "S1", "text": "咖啡特写"}],
        assets,
        lambda _prompt: '{"assignments":[{"scene_id":"S1","asset_id":"visual"}]}',
        candidate_results_out=candidate_results,
    )

    visual = next(
        item for item in candidate_results[0]["candidates"]
        if item["asset_id"] == "visual"
    )
    assert assignments == {"S1": "visual"}
    assert visual["score_components"]["llm_rank_preference"] == pytest.approx(1 / 61)
    assert visual["score"] == pytest.approx(2 / 61)
    assert visual["provenance"]["source"] == "hybrid"
    assert visual["provenance"]["retrieval_fusion"]["llm_rank"] == 1
