"""Contract tests for the explicitly opt-in Marengo Legacy provider."""

import pytest

from video_director import provider_matrix
from video_director import visual_qa


def _legacy_config(*, enabled=False, api_key="test-key"):
    return {
        "api_key": api_key,
        "base_url": "https://api.twelvelabs.io",
        "model": "marengo3.5",
        "opt_in_enabled": enabled,
    }


def test_saved_legacy_credentials_do_not_enable_marengo_by_themselves():
    state = provider_matrix.state(
        "semantic_rerank", "visual.semantic_retrieve",
        _legacy_config(enabled=False),
    )

    assert state.status == provider_matrix.MISSING
    assert state.configured is False
    assert "未显式启用" in state.reason


def test_marengo_requires_explicit_opt_in_and_complete_configuration():
    state = provider_matrix.state(
        "semantic_rerank", "visual.semantic_retrieve",
        _legacy_config(enabled=True),
    )

    assert state.status == provider_matrix.READY
    assert state.configured is True
    assert state.is_paid is True
    assert state.requires_confirmation is True


def test_marengo_opt_in_without_api_key_remains_missing():
    state = provider_matrix.state(
        "semantic_rerank", "visual.semantic_retrieve",
        _legacy_config(enabled=True, api_key=""),
    )

    assert state.status == provider_matrix.MISSING
    assert state.configured is False


def test_marengo_request_is_blocked_before_network_when_opt_in_is_false(monkeypatch):
    monkeypatch.setattr(
        visual_qa.model_config,
        "get_role_config",
        lambda role: _legacy_config(enabled=False) if role == "semantic_rerank" else {},
    )
    network_calls = []
    monkeypatch.setattr(
        visual_qa,
        "_post_json",
        lambda *args, **kwargs: network_calls.append((args, kwargs)),
    )

    with pytest.raises(visual_qa.VisualAnalysisError) as exc:
        visual_qa.marengo_embed_text("测试检索")

    assert exc.value.code == "PROVIDER_MISSING"
    assert network_calls == []
