"""Production-path coverage for explicit UNMATCHED composition output and export blocking."""
from types import SimpleNamespace

from video_director import director_agent as agent


def _style_contract():
    return SimpleNamespace(
        transition_budget=0,
        style_id="test",
        reason="test",
        subtitle_font_size=None,
        bgm_volume=1.0,
    )


def test_empty_local_match_reaches_composition_as_unmatched(monkeypatch, tmp_path):
    project_root = tmp_path / "composer"
    monkeypatch.setattr(agent.config, "project_dir", lambda project_id: project_root / project_id)
    monkeypatch.setattr(agent.style_mod, "apply_to_ir", lambda *args, **kwargs: None)

    state = {
        "project_id": "unmatched-source-contract",
        "narration_scenes": [
            {"id": "S01", "text": "没有可用的本地镜头", "start": 0.0, "duration": 5.0},
        ],
        "assets": {},
        "asset_order": [],
        "assignments": {},
        "unmatched_reasons": {"S01": "NO_POSITIVE_RETRIEVAL_CANDIDATE"},
        "constraints": {"visual_source": "local"},
        "style_contract": _style_contract(),
    }

    result = agent._tool_composition(
        {"match_materials_to_script": True, "width": 640, "height": 360, "fps": 24},
        state,
    )

    assert result["ok"] is True
    layer = state["ir"].scenes[0].layers[0]
    assert layer.type.value == "unmatched"
    assert layer.asset_id is None
    assert layer.text == "没有可用的本地镜头"
    assert layer.unmatched_reason == "NO_POSITIVE_RETRIEVAL_CANDIDATE"


def test_final_render_is_blocked_before_renderer_for_unmatched(monkeypatch, tmp_path):
    from video_director.models import CompositionIR, Layer, LayerType, ProjectSpec, SceneIR

    project_root = tmp_path / "composer"
    monkeypatch.setattr(agent.config, "project_dir", lambda project_id: project_root / project_id)

    ir = CompositionIR(
        project=ProjectSpec(width=640, height=360, fps=24, duration=5.0),
        scenes=[SceneIR(
            id="S01",
            start=0.0,
            duration=5.0,
            text="需要补素材的镜头",
            layers=[Layer(
                type=LayerType.unmatched,
                duration=5.0,
                text="需要补素材的镜头",
                unmatched_reason="NO_CANDIDATE",
            )],
        )],
    )
    monkeypatch.setattr(
        agent.renderer,
        "render_composition",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("renderer must not run")),
    )

    result = agent._tool_render(
        {"confirm_mode": "direct"},
        {"project_id": "unmatched-render-guard", "ir": ir},
    )

    assert result["ok"] is False
    assert result["status"] == "MISSING_REQUIREMENT"
    assert result["error"] == "UNMATCHED_SLOTS_PRESENT"
    assert result["result"]["unmatched_slots"][0]["reason"] == "NO_CANDIDATE"
    assert not (project_root / "unmatched-render-guard" / "render" / "final_agent").exists()


def test_draft_preview_skips_legacy_ffmpeg_when_unmatched_exists(monkeypatch):
    from video_director import confirm
    from video_director.models import CompositionIR, Layer, LayerType, ProjectSpec, SceneIR

    ir = CompositionIR(
        project=ProjectSpec(width=640, height=360, fps=24, duration=2.0),
        scenes=[SceneIR(
            id="S01",
            start=0.0,
            duration=2.0,
            text="待补镜头",
            layers=[Layer(
                type=LayerType.unmatched,
                duration=2.0,
                text="待补镜头",
                unmatched_reason="NO_CANDIDATE",
            )],
        )],
    )
    monkeypatch.setattr(
        confirm,
        "render_draft",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("legacy draft renderer must not run")),
    )

    result = agent._tool_preview({}, {
        "project_id": "unmatched-preview-guard",
        "ir": ir,
    })

    assert result["ok"] is True
    assert result["status"] == "SKIPPED"
    assert result["result"]["draft_rendered"] is False
    assert result["result"]["unmatched_slots"][0]["reason"] == "NO_CANDIDATE"



def test_material_match_wrapper_captures_ranked_and_rejected_candidate_evidence(monkeypatch):
    candidate_evidence = [{
        "scene_id": "S01",
        "candidates": [{
            "asset_id": "asset-coffee",
            "score": 4.5,
            "score_components": {
                "keyword_overlap": 2.0,
                "filename_metadata_overlap": 2.5,
            },
            "score_component_status": {
                "keyword_overlap": "EVALUATED",
                "filename_metadata_overlap": "EVALUATED",
                "embedding": "NOT_INTEGRATED",
                "ocr": "NOT_INTEGRATED",
                "asr": "NOT_INTEGRATED",
            },
            "provenance": {
                "source": "deterministic",
                "index_version": "filename-metadata-v1",
                "evidence": ["filename_stem", "asset_keywords"],
            },
        }],
        "rejected_candidates": [{
            "asset_id": "asset-wine",
            "status": "REJECTED",
            "reason": "MUST_NOT_SHOW_METADATA_CONFLICT",
            "evidence": [{
                "constraint": "酒瓶",
                "source": "filename_stem",
                "reason": "EXACT_METADATA_MATCH_FOR_MUST_NOT_SHOW",
            }],
        }],
    }]
    match_evidence = [{
        "scene_id": "S01",
        "status": "MATCHED",
        "asset_id": "asset-coffee",
        "reason": "EVIDENCE_BACKED_CANDIDATE_ASSIGNED",
        "candidate_count": 1,
        "candidate_asset_ids": ["asset-coffee"],
        "provenance": "deterministic",
    }]

    def fake_match_assets(
        scenes,
        assets,
        llm_call=None,
        *,
        candidate_results_out=None,
        match_results_out=None,
        **_kwargs,
    ):
        assert scenes == [{"id": "S01", "text": "咖啡特写"}]
        assert "asset-coffee" in assets
        candidate_results_out.extend(candidate_evidence)
        match_results_out.extend(match_evidence)
        return {"S01": "asset-coffee"}

    monkeypatch.setattr(agent.matcher, "match_assets", fake_match_assets)
    assignments, candidates, matches = agent._run_material_match_with_evidence(
        [{"id": "S01", "text": "咖啡特写"}],
        {"asset-coffee": object()},
    )

    assert assignments == {"S01": "asset-coffee"}
    assert candidates == candidate_evidence
    assert candidates[0]["candidates"][0]["score_components"]["keyword_overlap"] == 2.0
    assert candidates[0]["candidates"][0]["provenance"]["source"] == "deterministic"
    assert candidates[0]["rejected_candidates"][0]["reason"] == (
        "MUST_NOT_SHOW_METADATA_CONFLICT"
    )
    assert matches == match_evidence


def test_match_assignment_artifact_persists_actual_retrieval_evidence(tmp_path):
    candidate_evidence = [{
        "scene_id": "S02",
        "candidates": [{
            "asset_id": "asset-bridge",
            "score": 3.0,
            "score_components": {"filename_metadata_overlap": 3.0},
            "score_component_status": {"embedding": "NOT_INTEGRATED"},
            "provenance": {"source": "deterministic", "evidence": ["filename_stem"]},
        }],
    }]
    match_evidence = [{
        "scene_id": "S02",
        "status": "UNMATCHED",
        "asset_id": "",
        "reason": "REUSE_POLICY_NEVER_REUSE_OR_ALLOCATION_REJECTED",
    }]

    payload = agent._match_assignment_evidence_payload(
        {"S01": "asset-coffee"},
        {"S01": "文件名与关键词命中"},
        "plans/source_usage_policy.json",
        candidate_evidence,
        match_evidence,
    )

    import json
    artifact_path = tmp_path / "assets" / "match_assignments.json"
    agent._json_file(artifact_path, payload)
    decoded = json.loads(artifact_path.read_text(encoding="utf-8"))
    assert decoded["assignments"] == {"S01": "asset-coffee"}
    assert decoded["retrieval_candidates"] == candidate_evidence
    assert decoded["match_results"] == match_evidence
    assert decoded["retrieval_candidates"][0]["candidates"][0]["score_components"][
        "filename_metadata_overlap"
    ] == 3.0
