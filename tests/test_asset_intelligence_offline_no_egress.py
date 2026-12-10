"""Offline no-egress regression for non-empty Asset Intelligence inputs.

This is a gate test, not a proof that every production render entry point is
offline-safe. It exercises the real asset-analysis and matcher functions with
a non-empty video asset and scene while every configured cloud key is absent.
"""

import socket
import urllib.request

from video_director import matcher, model_config, provider_matrix, vision, visual_qa
from video_director.models import AssetRef


def test_nonempty_asset_analysis_and_matching_stay_offline_without_keys(
    monkeypatch, tmp_path
):
    storage = tmp_path / "isolated-storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    for name in (
        "VD_SEMANTIC_RERANK_API_KEY",
        "VD_SEMANTIC_RERANK_BASE_URL",
        "VD_SEMANTIC_RERANK_MODEL",
        "VD_VISUAL_QA_API_KEY",
        "VD_VISUAL_QA_BASE_URL",
        "VD_VISUAL_QA_MODEL",
        "VD_VISION_API_KEY",
        "VD_VISION_BASE_URL",
        "VD_VISION_MODEL",
        "COMPOSER_VISION_API_KEY",
        "COMPOSER_VISION_BASE_URL",
        "COMPOSER_VISION_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)

    # Isolate model configuration from any cache populated by another test.
    monkeypatch.setattr(model_config, "_cache", None)

    outbound_attempts = []

    def reject_outbound(*args, **kwargs):
        outbound_attempts.append((args, kwargs))
        raise AssertionError("offline baseline attempted outbound network access")

    monkeypatch.setattr(socket.socket, "connect", reject_outbound)
    monkeypatch.setattr(socket.socket, "connect_ex", reject_outbound)
    monkeypatch.setattr(socket, "create_connection", reject_outbound)
    monkeypatch.setattr(urllib.request, "urlopen", reject_outbound)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", reject_outbound)

    process_attempts = []

    def reject_process_launch(*args, **kwargs):
        process_attempts.append((args, kwargs))
        raise AssertionError("offline asset analysis must not launch FFmpeg or subprocesses")

    # The offline contract includes local process isolation: no available
    # cloud provider means vision analysis must not even start FFmpeg to
    # extract frames that cannot be sent to a configured provider.
    monkeypatch.setattr(vision.subprocess, "run", reject_process_launch)
    monkeypatch.setattr(vision.subprocess, "Popen", reject_process_launch)

    semantic_state = provider_matrix.state(
        "semantic_rerank", "visual.semantic_retrieve"
    )
    visual_qa_state = provider_matrix.state("visual_qa", "visual.qa")
    frame_provider = vision.FrameVisionProvider()

    assert semantic_state.status == provider_matrix.MISSING
    assert visual_qa_state.status == provider_matrix.MISSING
    assert frame_provider.available() is False

    # Keep the input non-empty but deliberately omit a cloud key. With no
    # available provider this must not invoke ffmpeg or transmit the source.
    asset = AssetRef(
        id="coffee",
        type="video",
        file=str(tmp_path / "coffee_咖啡特写.mp4"),
        duration=8.0,
        keywords=["咖啡特写"],
    )
    analyzed = vision.analyze_assets(
        {"coffee": asset},
        tmp_path / "analysis",
        vision_provider=frame_provider,
    )
    assert set(analyzed) == {"coffee"}
    assert analyzed["coffee"].description is None

    # A positive deterministic metadata candidate remains usable offline.
    # Any attempt to enter the optional semantic-QA branch is a test failure.
    semantic_qa_calls = []

    def reject_semantic_qa(*args, **kwargs):
        semantic_qa_calls.append((args, kwargs))
        raise AssertionError("Marengo/visual QA must not run without explicit setup")

    monkeypatch.setattr(visual_qa, "verify_scene_candidates", reject_semantic_qa)
    match_results = []
    assignments = matcher.match_assets(
        [{"id": "S01", "text": "咖啡特写"}],
        analyzed,
        match_results_out=match_results,
    )

    assert assignments == {"S01": "coffee"}
    assert match_results[0]["status"] == "MATCHED"
    assert match_results[0]["asset_id"] == "coffee"
    assert semantic_qa_calls == []
    assert outbound_attempts == []
    assert process_attempts == []
