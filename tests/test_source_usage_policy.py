"""Source Diversity / Source Usage Policy regression tests."""

from video_director.models import AssetRef
from video_director.source_usage_policy import (
    ACCEPT, DEFER, NEVER_REUSE, PREFER_UNIQUE_SOURCE, REUSE_WHEN_NEEDED,
    SourcePolicy, UsageState, choose, decide, enforce_assignments,
)


def _asset(aid, source, provider=""):
    provenance = {"provider": provider} if provider else None
    return AssetRef(id=aid, type="video", file=f"/tmp/{aid}.mp4",
                    source=source, provenance=provenance, duration=4.0)


def test_same_asset_is_deferred_when_alternative_exists():
    a = _asset("a", "uploaded")
    b = _asset("b", "uploaded")
    state = UsageState()
    state.record(a)
    d = decide(a, state, SourcePolicy(), candidates=[a, b])
    assert d.status == "DEFER"
    chosen, cd = choose([a, b], state, SourcePolicy(), preferred_asset_id="a")
    assert chosen.id == "b"
    assert cd.status == ACCEPT


def test_unique_stock_provider_is_preferred_when_available():
    a = _asset("a", "stock", "pexels")
    b = _asset("b", "stock", "pixabay")
    state = UsageState()
    state.record(a)
    chosen, decision = choose([a, b], state, SourcePolicy(), preferred_asset_id="a")
    assert chosen.id == "b"
    assert "Provider" in decision.reason


def test_reuse_when_needed_relaxes_only_when_no_alternative_exists():
    a = _asset("a", "uploaded")
    state = UsageState()
    state.record(a)
    chosen, decision = choose(
        [a], state,
        SourcePolicy(reuse_policy=REUSE_WHEN_NEEDED),
        preferred_asset_id="a",
    )
    assert chosen.id == "a"
    assert decision.status == ACCEPT
    assert "允许" in decision.reason


def test_never_reuse_rejects_used_asset():
    a = _asset("a", "uploaded")
    state = UsageState()
    state.record(a)
    d = decide(a, state, SourcePolicy(reuse_policy=NEVER_REUSE), candidates=[a])
    assert d.status == "REJECT"


def test_assignment_policy_preserves_semantic_choice_when_no_conflict():
    assets = {"a": _asset("a", "uploaded"), "b": _asset("b", "stock", "pexels")}
    scenes = [{"id": "S01", "text": "一"}, {"id": "S02", "text": "二"}]
    assignments = {"S01": "a", "S02": "b"}
    result, decisions = enforce_assignments(
        scenes, assets, assignments, ["a", "b"],
        policy_by_scene={
            "S01": {"source_preference": "user_first", "reuse_policy": "reuse_when_needed",
                     "diversity_policy": PREFER_UNIQUE_SOURCE},
            "S02": {"source_preference": "stock_first", "reuse_policy": "reuse_when_needed",
                     "diversity_policy": PREFER_UNIQUE_SOURCE},
        },
    )
    assert result == assignments
    assert all(x["status"] == ACCEPT for x in decisions)


def test_matcher_enforces_policy_after_semantic_assignment(monkeypatch):
    from video_director import matcher
    a = _asset("a", "uploaded")
    b = _asset("b", "uploaded")
    assets = {"a": a, "b": b}
    scenes = [{"id": "S01", "text": "甲"}, {"id": "S02", "text": "乙"}]

    def fake_retrieve(scene, _assets, **_kwargs):
        if scene["id"] == "S01":
            return [matcher.Candidate("a", score_components={"fixture": 2.0})]
        return [
            matcher.Candidate("a", score_components={"fixture": 2.0}),
            matcher.Candidate("b", score_components={"fixture": 1.0}),
        ]

    monkeypatch.setattr(matcher, "retrieve_candidates", fake_retrieve)
    result = matcher.match_assets(scenes, assets, llm_call=None)
    assert result == {"S01": "a", "S02": "b"}



def test_assignment_policy_never_introduces_assets_outside_retrieved_candidates():
    assets = {
        "retrieved": _asset("retrieved", "uploaded"),
        "unrelated": _asset("unrelated", "stock", "pexels"),
    }
    scenes = [{"id": "S01", "text": "咖啡"}]
    result, decisions = enforce_assignments(
        scenes,
        assets,
        {"S01": "retrieved"},
        ["retrieved", "unrelated"],
        candidate_ids_by_scene={"S01": ["retrieved"]},
        reserved_asset_ids_by_scene={"S01": []},
    )
    assert result == {"S01": "retrieved"}
    assert decisions[0]["asset_id"] == "retrieved"


def test_assignment_policy_does_not_fill_scene_with_unretrieved_asset():
    assets = {"unrelated": _asset("unrelated", "stock", "pexels")}
    scenes = [{"id": "S01", "text": "火星基地"}]
    result, decisions = enforce_assignments(
        scenes,
        assets,
        {},
        ["unrelated"],
        candidate_ids_by_scene={"S01": []},
    )
    assert result == {}
    assert decisions[0]["asset_id"] == ""



def test_reserved_global_assignments_are_not_reused_as_policy_alternatives():
    assets = {
        "a": _asset("a", "uploaded"),
        "b": _asset("b", "stock", "pexels"),
    }
    scenes = [{"id": "S01"}, {"id": "S02"}]
    result, _ = enforce_assignments(
        scenes,
        assets,
        {"S01": "a", "S02": "b"},
        ["a", "b"],
        candidate_ids_by_scene={"S01": ["a", "b"], "S02": ["a", "b"]},
        reserved_asset_ids_by_scene={"S01": ["b"], "S02": ["a"]},
    )
    assert result == {"S01": "a", "S02": "b"}



def test_source_kind_treats_malformed_mapping_provenance_as_unknown_not_exception():
    from video_director.source_usage_policy import source_kind, source_provider

    asset = {"asset_id": "a", "source": "", "provenance": "legacy-provider-string"}
    assert source_kind(asset) == "unknown"
    assert source_provider(asset) == ""


def test_source_kind_prefers_explicit_source_when_provenance_shape_is_invalid():
    from video_director.source_usage_policy import source_kind

    assert source_kind({
        "asset_id": "a",
        "source": "uploaded",
        "provenance": ["unexpected", "shape"],
    }) == "uploaded"

def test_source_diversity_cannot_steal_another_scenes_reserved_global_candidate():
    assets = {
        "a": _asset("a", "uploaded"),
        "b": _asset("b", "uploaded"),
        "c": _asset("c", "stock", "pexels"),
    }
    scenes = [{"id": "S01"}, {"id": "S02"}, {"id": "S03"}]
    assignments = {"S01": "a", "S02": "b", "S03": "c"}

    result, decisions = enforce_assignments(
        scenes,
        assets,
        assignments,
        ["a", "b", "c"],
        policy_by_scene={
            sid: {
                "reuse_policy": REUSE_WHEN_NEEDED,
                "diversity_policy": PREFER_UNIQUE_SOURCE,
            }
            for sid in ("S01", "S02", "S03")
        },
        candidate_ids_by_scene={
            "S01": ["a"],
            "S02": ["b", "c"],
            "S03": ["c"],
        },
        reserved_asset_ids_by_scene={
            "S01": ["b", "c"],
            "S02": ["a", "c"],
            "S03": ["a", "b"],
        },
    )

    # S02's uploaded candidate is the only unreserved choice. The stock
    # candidate is already globally assigned to S03 and must not be stolen
    # merely to satisfy the soft source-diversity preference.
    assert result == assignments
    assert [row["asset_id"] for row in decisions] == ["a", "b", "c"]

