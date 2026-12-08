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
