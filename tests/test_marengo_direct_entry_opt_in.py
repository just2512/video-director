"""Direct-entry opt-in guards for the paid Marengo Legacy provider."""

from video_director import model_config, visual_qa


def _save_legacy_key_without_opt_in(monkeypatch, tmp_path):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    for name in (
        "VD_SEMANTIC_RERANK_API_KEY",
        "VD_SEMANTIC_RERANK_BASE_URL",
        "VD_SEMANTIC_RERANK_MODEL",
        "VD_SEMANTIC_RERANK_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)

    # Use the real persisted-config path: a legacy saved credential must not
    # imply consent to call the paid provider.
    monkeypatch.setattr(model_config, "_cache", None)
    model_config.save_all({
        "semantic_rerank": {
            "api_key": "saved-legacy-key",
            "base_url": "https://api.twelvelabs.io",
            "model": "marengo3.5",
            "opt_in_enabled": False,
        },
    })
    monkeypatch.setattr(model_config, "_cache", None)


def test_text_embedding_entry_rejects_saved_key_without_opt_in_before_network(
    monkeypatch, tmp_path
):
    _save_legacy_key_without_opt_in(monkeypatch, tmp_path)
    outbound_attempts = []

    def reject_outbound(*args, **kwargs):
        outbound_attempts.append((args, kwargs))
        raise AssertionError("Marengo text embedding attempted outbound access without opt-in")

    monkeypatch.setattr(visual_qa.urllib.request, "urlopen", reject_outbound)
    try:
        visual_qa.marengo_embed_text("咖啡特写")
    except visual_qa.VisualAnalysisError as exc:
        assert exc.code == "PROVIDER_MISSING"
        assert "未显式启用" in str(exc)
    else:
        raise AssertionError("Saved Marengo key without opt-in must be rejected")

    assert outbound_attempts == []


def test_video_embedding_entry_rejects_saved_key_before_media_probe_or_network(
    monkeypatch, tmp_path
):
    _save_legacy_key_without_opt_in(monkeypatch, tmp_path)
    outbound_attempts = []
    probe_attempts = []

    def reject_outbound(*args, **kwargs):
        outbound_attempts.append((args, kwargs))
        raise AssertionError("Marengo video embedding attempted outbound access without opt-in")

    def reject_probe(*args, **kwargs):
        probe_attempts.append((args, kwargs))
        raise AssertionError("Marengo video embedding probed media before opt-in")

    monkeypatch.setattr(visual_qa.urllib.request, "urlopen", reject_outbound)
    monkeypatch.setattr("video_director.prober.probe_media", reject_probe)

    try:
        # The path intentionally does not exist: the opt-in gate must run
        # before file access, probing, cache lookup or provider transport.
        visual_qa.marengo_embed_video(str(tmp_path / "missing.mp4"))
    except visual_qa.VisualAnalysisError as exc:
        assert exc.code == "PROVIDER_MISSING"
        assert "未显式启用" in str(exc)
    else:
        raise AssertionError("Saved Marengo key without opt-in must be rejected")

    assert probe_attempts == []
    assert outbound_attempts == []
