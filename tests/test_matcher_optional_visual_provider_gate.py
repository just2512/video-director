"""Optional visual providers must be reachable without enabling paid Marengo."""

from types import SimpleNamespace

import pytest

from video_director import matcher, provider_matrix
from video_director.models import AssetRef


@pytest.mark.parametrize(
    ("ready_role", "ready_operation"),
    [
        ("vision", "vision.frame_analyze"),
        ("visual_qa", "visual.qa"),
    ],
)
def test_match_chain_runs_visual_qa_when_only_optional_visual_provider_is_ready(
    monkeypatch, tmp_path, ready_role, ready_operation,
):
    """FrameVision/Pegasus availability must not depend on Marengo readiness."""
    media = tmp_path / "coffee.mp4"
    media.write_bytes(b"test media")
    asset = AssetRef(
        id="coffee",
        type="video",
        file=str(media),
        duration=8.0,
        keywords=["咖啡特写"],
    )

    def provider_state(role, operation):
        status = (
            provider_matrix.READY
            if (role, operation) == (ready_role, ready_operation)
            else provider_matrix.MISSING
        )
        return SimpleNamespace(status=status)

    monkeypatch.setattr(provider_matrix, "state", provider_state)
    calls = []

    def fake_verify(scene_id, scene_text, candidates, *, max_qa=3):
        calls.append((scene_id, scene_text, candidates, max_qa))
        return {"verdicts": [{"verdict": "SUPPORTING"}]}

    monkeypatch.setattr(
        "video_director.visual_qa.verify_scene_candidates", fake_verify,
    )
    verdicts = {}
    assignments = matcher.match_assets(
        [{"id": "S01", "text": "咖啡特写"}],
        {"coffee": asset},
        semantic_verdicts_out=verdicts,
    )

    assert assignments == {"S01": "coffee"}
    assert len(calls) == 1
    assert calls[0][0] == "S01"
    assert verdicts == {"S01": "SUPPORTING"}


def test_match_chain_skips_optional_visual_qa_when_all_providers_are_missing(
    monkeypatch, tmp_path,
):
    media = tmp_path / "coffee.mp4"
    media.write_bytes(b"test media")
    asset = AssetRef(
        id="coffee",
        type="video",
        file=str(media),
        duration=8.0,
        keywords=["咖啡特写"],
    )
    monkeypatch.setattr(
        provider_matrix,
        "state",
        lambda role, operation: SimpleNamespace(status=provider_matrix.MISSING),
    )

    def unexpected_verify(*args, **kwargs):
        raise AssertionError("未配置可选 Provider 时不应启动视觉审核")

    monkeypatch.setattr(
        "video_director.visual_qa.verify_scene_candidates", unexpected_verify,
    )
    verdicts = {}
    assignments = matcher.match_assets(
        [{"id": "S01", "text": "咖啡特写"}],
        {"coffee": asset},
        semantic_verdicts_out=verdicts,
    )

    assert assignments == {"S01": "coffee"}
    assert verdicts == {}
