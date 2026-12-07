"""Usage policy must not reintroduce assets excluded by retrieval."""
from video_director.source_usage_policy import enforce_assignments


def _asset(aid, source="uploaded"):
    return {"asset_id": aid, "source": source}


def test_policy_replaces_unretrieved_preference_with_retrieved_candidate():
    assets = {"unretrieved": _asset("unretrieved"), "eligible": _asset("eligible")}
    result, decisions = enforce_assignments(
        [{"id": "S1"}], assets, {"S1": "unretrieved"}, ["unretrieved", "eligible"],
        candidate_ids_by_scene={"S1": ["eligible"]},
    )
    assert result == {"S1": "eligible"}
    assert decisions[0]["asset_id"] == "eligible"


def test_policy_cannot_fallback_to_unretrieved_preference_when_candidate_set_empty():
    assets = {"unretrieved": _asset("unretrieved")}
    result, decisions = enforce_assignments(
        [{"id": "S1"}], assets, {"S1": "unretrieved"}, ["unretrieved"],
        candidate_ids_by_scene={"S1": []},
    )
    assert result == {}
    assert decisions[0]["asset_id"] == ""
    assert decisions[0]["status"] == "REJECT"


def test_reserved_preference_is_not_reintroduced_ahead_of_retrieved_alternative():
    assets = {"reserved": _asset("reserved"), "eligible": _asset("eligible")}
    result, _ = enforce_assignments(
        [{"id": "S1"}], assets, {"S1": "reserved"}, ["reserved", "eligible"],
        candidate_ids_by_scene={"S1": ["reserved", "eligible"]},
        reserved_asset_ids_by_scene={"S1": ["reserved"]},
    )
    assert result == {"S1": "eligible"}

def test_retrieved_reserved_candidate_can_be_reused_only_after_unique_options_are_exhausted():
    assets = {"coffee": _asset("coffee")}
    result, decisions = enforce_assignments(
        [{"id": "S1"}, {"id": "S2"}],
        assets,
        {"S1": "coffee"},
        ["coffee"],
        candidate_ids_by_scene={"S1": ["coffee"], "S2": ["coffee"]},
        reserved_asset_ids_by_scene={"S2": ["coffee"]},
    )

    assert result == {"S1": "coffee", "S2": "coffee"}
    assert decisions[1]["status"] == "ACCEPT"
    assert "允许" in decisions[1]["reason"]
