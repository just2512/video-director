"""P0' pipeline integration: keep structured matcher reasons through Film IR."""
from video_director import pipeline
from video_director.models import AssetRef, LayerType


def test_pipeline_preserves_structured_unmatched_reason_in_composition_ir(monkeypatch):
    scenes = [
        {"id": "S01", "start": 0.0, "duration": 4.0, "text": "coffee close-up"},
        {"id": "S02", "start": 4.0, "duration": 4.0, "text": "a brass key"},
    ]
    assets = {
        "asset-coffee": AssetRef(
            id="asset-coffee",
            type="video",
            file="/tmp/coffee.mp4",
            duration=4.0,
        )
    }

    def fake_match_assets(
        requested_scenes, requested_assets, llm_call=None, *, match_results_out=None,
        **_kwargs,
    ):
        assert requested_scenes == scenes
        assert requested_assets is assets
        assert callable(match_results_out.append)
        match_results_out.extend([
            {
                "scene_id": "S01",
                "status": "MATCHED",
                "asset_id": "asset-coffee",
                "reason": "EVIDENCE_BACKED_CANDIDATE_ASSIGNED",
            },
            {
                "scene_id": "S02",
                "status": "UNMATCHED",
                "asset_id": "",
                "reason": "NO_POSITIVE_RETRIEVAL_CANDIDATE",
            },
        ])
        return {"S01": "asset-coffee"}

    monkeypatch.setattr(pipeline.matcher_mod, "match_assets", fake_match_assets)

    assignments, unmatched_reasons = pipeline._match_assets_with_unmatched_reasons(
        scenes, assets, None,
    )
    planner = pipeline.planner_mod.ContentMatchPlanner(
        assignments, unmatched_reasons=unmatched_reasons,
    )
    ir = planner.plan(
        scenes=scenes,
        assets=assets,
        asset_order=["asset-coffee"],
        width=1080,
        height=1920,
        fps=30,
    )

    unmatched = ir.scenes[1].layers
    assert len(unmatched) == 1
    assert unmatched[0].type == LayerType.unmatched
    assert unmatched[0].unmatched_reason == "NO_POSITIVE_RETRIEVAL_CANDIDATE"


def test_pipeline_runs_filename_retrieval_without_asset_descriptions_or_llm():
    scenes = [
        {"id": "S01", "start": 0.0, "duration": 4.0, "text": "咖啡特写"},
    ]
    assets = {
        "asset-coffee": AssetRef(
            id="asset-coffee",
            type="video",
            file="/tmp/咖啡特写.mp4",
            description="",
            keywords=[],
            duration=4.0,
        )
    }

    assert pipeline._should_run_content_matcher(True, scenes) is True
    assignments, unmatched_reasons = pipeline._match_assets_with_unmatched_reasons(
        scenes, assets, None,
    )

    assert assignments == {"S01": "asset-coffee"}
    assert unmatched_reasons == {}


def test_pipeline_does_not_run_content_matcher_when_disabled():
    scenes = [{"id": "S01", "start": 0.0, "duration": 4.0, "text": "咖啡特写"}]
    assert pipeline._should_run_content_matcher(False, scenes) is False
    assert pipeline._should_run_content_matcher(True, []) is False


def test_pending_storyboard_persists_unmatched_reason_from_composition_ir():
    scenes = [
        {"id": "S01", "start": 0.0, "duration": 4.0, "text": "咖啡特写"},
        {"id": "S02", "start": 4.0, "duration": 4.0, "text": "不存在的素材"},
    ]
    assets = {
        "asset-coffee": AssetRef(
            id="asset-coffee",
            type="video",
            file="/tmp/咖啡特写.mp4",
            duration=4.0,
        )
    }
    planner = pipeline.planner_mod.ContentMatchPlanner(
        {"S01": "asset-coffee"},
        unmatched_reasons={"S02": "NO_POSITIVE_RETRIEVAL_CANDIDATE"},
    )
    ir = planner.plan(scenes=scenes, assets=assets, asset_order=["asset-coffee"])
    storyboard = {
        "scenes": [
            {"scene_id": "S01", "assets_used": [{"asset_id": "asset-coffee"}]},
            {"scene_id": "S02", "assets_used": []},
        ]
    }

    result = pipeline._record_unmatched_reasons_in_storyboard(storyboard, ir)

    assert result["scenes"][1]["unmatched_reason"] == "NO_POSITIVE_RETRIEVAL_CANDIDATE"
    assert "unmatched_reason" not in result["scenes"][0]


def test_resume_replays_confirmed_asset_and_unmatched_reason_without_sequential_fallback():
    scenes = [
        {"id": "S01", "start": 0.0, "duration": 4.0, "text": "咖啡特写"},
        {"id": "S02", "start": 4.0, "duration": 4.0, "text": "不存在的素材"},
    ]
    assets = {
        "asset-coffee": AssetRef(
            id="asset-coffee",
            type="video",
            file="/tmp/咖啡特写.mp4",
            duration=4.0,
        )
    }
    storyboard = {
        "scenes": [
            {
                "scene_id": "S01",
                "assets_used": [{"asset_id": "asset-coffee"}],
            },
            {
                "scene_id": "S02",
                "assets_used": [],
                "unmatched_reason": "NO_POSITIVE_RETRIEVAL_CANDIDATE",
            },
        ]
    }

    planner = pipeline._content_match_planner_from_storyboard(
        storyboard, assets, scene_ids=["S01", "S02"],
    )
    ir = planner.plan(scenes=scenes, assets=assets, asset_order=["asset-coffee"])

    assert ir.scenes[0].layers[0].asset_id == "asset-coffee"
    assert ir.scenes[1].layers[0].type == LayerType.unmatched
    assert ir.scenes[1].layers[0].unmatched_reason == "NO_POSITIVE_RETRIEVAL_CANDIDATE"


def test_resume_maps_storyboard_order_to_regenerated_scene_ids_after_reorder():
    scenes = [
        {"id": "S01", "start": 0.0, "duration": 4.0, "text": "先显示未匹配"},
        {"id": "S02", "start": 4.0, "duration": 4.0, "text": "再显示咖啡"},
    ]
    assets = {
        "asset-coffee": AssetRef(
            id="asset-coffee",
            type="video",
            file="/tmp/咖啡特写.mp4",
            duration=4.0,
        )
    }
    storyboard = {
        "scenes": [
            {
                "scene_id": "S02",
                "assets_used": [],
                "unmatched_reason": "NO_POSITIVE_RETRIEVAL_CANDIDATE",
            },
            {
                "scene_id": "S01",
                "assets_used": [{"asset_id": "asset-coffee"}],
            },
        ]
    }

    planner = pipeline._content_match_planner_from_storyboard(
        storyboard, assets, scene_ids=["S01", "S02"],
    )
    ir = planner.plan(scenes=scenes, assets=assets, asset_order=["asset-coffee"])

    assert ir.scenes[0].layers[0].type == LayerType.unmatched
    assert ir.scenes[0].layers[0].unmatched_reason == "NO_POSITIVE_RETRIEVAL_CANDIDATE"
    assert ir.scenes[1].layers[0].asset_id == "asset-coffee"


def test_resume_legacy_storyboard_without_reason_stays_explicitly_unmatched():
    scenes = [{"id": "S01", "start": 0.0, "duration": 4.0, "text": "无素材"}]
    planner = pipeline._content_match_planner_from_storyboard(
        {"scenes": [{"scene_id": "S01", "assets_used": []}]},
        {},
    )
    ir = planner.plan(scenes=scenes, assets={}, asset_order=[])

    assert ir.scenes[0].layers[0].type == LayerType.unmatched
    assert ir.scenes[0].layers[0].unmatched_reason == "NO_CANDIDATE"
