"""FrameVision availability must fail closed when capability lookup fails."""

from video_director import provider_matrix, vision
from video_director.models import AssetRef


def test_configured_key_does_not_imply_available_when_capability_lookup_fails(
    monkeypatch, tmp_path
):
    def unavailable_matrix(*args, **kwargs):
        raise RuntimeError("provider capability registry unavailable")

    monkeypatch.setattr(provider_matrix, "state", unavailable_matrix)
    provider = vision.FrameVisionProvider(
        api_key="configured-test-key",
        base_url="https://vision.example.test/v1",
        model="vision-model",
    )

    assert provider.available() is False

    analyze_calls = []

    def must_not_analyze(*args, **kwargs):
        analyze_calls.append((args, kwargs))
        raise AssertionError("unverified provider must not enter analysis")

    monkeypatch.setattr(provider, "analyze", must_not_analyze)
    asset = AssetRef(
        id="offline-asset",
        type="video",
        file=str(tmp_path / "offline.mp4"),
        duration=5.0,
    )
    result = vision.analyze_assets(
        {"offline-asset": asset},
        tmp_path / "analysis",
        vision_provider=provider,
    )

    assert result["offline-asset"].description is None
    assert analyze_calls == []
