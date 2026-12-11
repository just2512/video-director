from pathlib import Path
from types import SimpleNamespace

from video_director.local_embedding_retriever import rank_assets_by_embedding
from video_director.segment_embedding import EmbeddingMeta, FrameEmbedding, SegmentEmbedding
from video_director.models import AssetRef


class FakeProvider:
    def __init__(self):
        self.encode_frame_calls = 0
        self.meta = EmbeddingMeta(
            provider="fake",
            model_id="fake/paired",
            model_version="1",
            weights_sha256="a" * 64,
            dimension=2,
            normalized=True,
            dtype="float32",
            preprocess_version="fake-preprocess-v1",
            sampling_policy="ffmpeg-shot-index-midpoint-keyframe-v1",
            shot_split_version="ffmpeg-scene-select-v1",
        )

    def fingerprint(self):
        return self.meta

    def encode_text(self, text):
        assert text == "咖啡特写"
        return (1.0, 0.0)

    def encode_frames(self, image_paths, timestamps_ms, **kwargs):
        self.encode_frame_calls += 1
        return SegmentEmbedding(
            asset_id=kwargs["asset_id"],
            segment_start_ms=kwargs["segment_start_ms"],
            segment_end_ms=kwargs["segment_end_ms"],
            kind="frame_aggregate",
            frames=(FrameEmbedding(timestamps_ms[0], (1.0, 0.0)),),
            meta=self.meta,
        )


def test_local_retriever_uses_shot_index_and_persistent_embedding_cache(monkeypatch, tmp_path):
    from video_director import shot_index

    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    frame = tmp_path / "frame.jpg"
    frame.write_bytes(b"frame")
    index = SimpleNamespace(
        asset_sha256="b" * 64,
        shots=(SimpleNamespace(
            index=0, start=0.0, end=2.0, keyframe_timestamp=1.0,
            keyframe_path=str(frame),
        ),),
    )
    monkeypatch.setattr(shot_index, "build_shot_index", lambda *a, **k: index)
    from video_director import asset_catalog
    monkeypatch.setattr(asset_catalog, "load_asset_shot_index", lambda *_: None)
    provider = FakeProvider()
    assets = {
        "asset-1": AssetRef(
            id="asset-1", type="video", file=str(source), duration=2.0,
        )
    }

    first = rank_assets_by_embedding(
        "咖啡特写", assets, provider=provider, cache_root=tmp_path,
    )
    second = rank_assets_by_embedding(
        "咖啡特写", assets, provider=provider, cache_root=tmp_path,
    )

    assert first[0]["asset_id"] == "asset-1"
    assert first[0]["score"] == 1.0
    assert first[0]["start"] == 0.0
    assert first[0]["end"] == 2.0
    assert first[0]["provenance"]["input_mode"] == "frame_aggregate"
    assert second == first
    assert provider.encode_frame_calls == 1


def test_local_retriever_skips_non_video_and_missing_sources(tmp_path):
    provider = FakeProvider()
    assets = {
        "image": AssetRef(id="image", type="image", file=str(tmp_path / "image.jpg")),
        "missing": AssetRef(id="missing", type="video", file=str(tmp_path / "missing.mp4")),
    }

    assert rank_assets_by_embedding(
        "咖啡特写", assets, provider=provider, cache_root=tmp_path,
    ) == []
    assert provider.encode_frame_calls == 0


def test_configured_rn50_provider_registers_with_existing_provider_registry(monkeypatch, tmp_path):
    from video_director import embedding_provider, local_embedding_retriever

    checkpoint = tmp_path / "clip_cn_rn50.pt"
    checkpoint.write_bytes(b"already-present-test-checkpoint")

    class FakeRegisteredProvider:
        def __init__(self, path, *, threads):
            self.path = Path(path)
            self.threads = threads

    monkeypatch.setenv("VIDEO_DIRECTOR_CHINESE_CLIP_CHECKPOINT", str(checkpoint))
    monkeypatch.setattr(
        local_embedding_retriever,
        "ChineseClipRN50Provider",
        FakeRegisteredProvider,
        raising=False,
    )
    monkeypatch.setattr(local_embedding_retriever, "_provider_identity", None)
    monkeypatch.setattr(local_embedding_retriever, "_provider_instance", None)
    monkeypatch.setattr(embedding_provider, "_REGISTRY", {})

    provider = local_embedding_retriever.get_configured_provider()

    assert isinstance(provider, FakeRegisteredProvider)
    assert embedding_provider.get_provider("chinese-clip-rn50") is provider
    assert embedding_provider.local_embedder_state("chinese-clip-rn50") == "LOCAL_EMBEDDER_READY"
