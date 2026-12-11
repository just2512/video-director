"""Direct-entry offline regression for the optional Marengo Legacy provider.

The normal matcher path already has no-egress coverage. This test closes the
separate public-function entry path: direct Marengo embedding calls must still
respect the explicit provider opt-in gate before probing media or making HTTP
requests when no key/configuration is present.
"""
import socket
import urllib.request

import pytest

from video_director import model_config, prober, visual_qa


def test_direct_marengo_embedding_entrypoints_are_blocked_without_opt_in(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(tmp_path / "isolated"))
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
    monkeypatch.setattr(model_config, "_cache", None)

    outbound_attempts = []
    post_attempts = []
    probe_attempts = []

    def reject_outbound(*args, **kwargs):
        outbound_attempts.append((args, kwargs))
        raise AssertionError("Marengo direct entry attempted outbound network access")

    def reject_post(*args, **kwargs):
        post_attempts.append((args, kwargs))
        raise AssertionError("Marengo direct entry reached HTTP request construction")

    def reject_probe(*args, **kwargs):
        probe_attempts.append((args, kwargs))
        raise AssertionError("Marengo direct entry probed media before provider gate")

    monkeypatch.setattr(socket.socket, "connect", reject_outbound)
    monkeypatch.setattr(socket.socket, "connect_ex", reject_outbound)
    monkeypatch.setattr(socket, "create_connection", reject_outbound)
    monkeypatch.setattr(urllib.request, "urlopen", reject_outbound)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", reject_outbound)
    monkeypatch.setattr(visual_qa, "_post_json", reject_post)
    monkeypatch.setattr(prober, "probe_media", reject_probe)

    with pytest.raises(visual_qa.VisualAnalysisError) as text_error:
        visual_qa.marengo_embed_text("咖啡特写")
    assert text_error.value.code == "PROVIDER_MISSING"

    # The path deliberately does not exist: provider gating must happen before
    # a local media probe or source-file read.
    with pytest.raises(visual_qa.VisualAnalysisError) as video_error:
        visual_qa.marengo_embed_video(str(tmp_path / "missing-source.mp4"))
    assert video_error.value.code == "PROVIDER_MISSING"

    assert outbound_attempts == []
    assert post_attempts == []
    assert probe_attempts == []
