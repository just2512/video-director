from video_director.matcher import retrieve_candidates
from video_director.models import AssetRef


def test_scalar_constraints_are_preserved_as_single_terms():
    assets = {
        "coffee": AssetRef(
            id="coffee", type="video", file="/tmp/coffee.mp4",
            keywords=["咖啡特写"], duration=4.0,
        )
    }
    candidates = retrieve_candidates(
        {
            "id": "S1",
            "text": "咖啡特写",
            "must_show": "咖啡杯",
            "must_not_show": "酒瓶",
        },
        assets,
    )
    assert len(candidates) == 1
    constraints = candidates[0].provenance["constraints"]
    assert constraints["must_show"] == ["咖啡杯"]
    assert constraints["must_not_show"] == ["酒瓶"]
    assert constraints["evaluation"] == "NOT_EVALUATED_BY_DETERMINISTIC_METADATA_RETRIEVER"


def test_constraint_arrays_keep_order_and_ignore_empty_or_non_text_values():
    assets = {
        "coffee": AssetRef(
            id="coffee", type="video", file="/tmp/coffee.mp4",
            keywords=["咖啡特写"], duration=4.0,
        )
    }
    candidates = retrieve_candidates(
        {
            "id": "S1",
            "text": "咖啡特写",
            "must_show": ["咖啡杯", "", None, "咖啡豆"],
            "must_not_show": ("酒瓶", "烟头"),
        },
        assets,
    )
    constraints = candidates[0].provenance["constraints"]
    assert constraints["must_show"] == ["咖啡杯", "咖啡豆"]
    assert constraints["must_not_show"] == ["酒瓶", "烟头"]
