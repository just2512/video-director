"""Round-trip tests for cache separation between frame and native-video embeddings."""
from video_director.embedding_cache import EmbeddingCache, cache_key
from video_director.segment_embedding import EmbeddingMeta, FrameEmbedding, SegmentEmbedding


def _meta():
    return EmbeddingMeta(
        provider="local",
        model_id="example/paired-encoder",
        model_version="revision-1",
        weights_sha256="a" * 64,
        dimension=2,
        normalized=True,
        dtype="float32",
        preprocess_version="image-preprocess-v1",
        sampling_policy="uniform-4",
        shot_split_version="shot-index-v1",
    )


def test_frame_aggregate_and_native_video_cache_entries_coexist_and_round_trip(tmp_path):
    meta = _meta()
    asset_sha256 = "c" * 64
    frame_segment = SegmentEmbedding(
        asset_id="asset-1",
        segment_start_ms=0,
        segment_end_ms=2000,
        kind="frame_aggregate",
        frames=(
            FrameEmbedding(500, (1.0, 0.0)),
            FrameEmbedding(1500, (0.0, 1.0)),
        ),
        meta=meta,
    )
    native_segment = SegmentEmbedding(
        asset_id="asset-1",
        segment_start_ms=0,
        segment_end_ms=2000,
        kind="native_video",
        frames=(FrameEmbedding(1000, (0.6, 0.8)),),
        meta=meta,
    )

    cache = EmbeddingCache(tmp_path)
    keys = {}
    for segment in (frame_segment, native_segment):
        key = cache_key(
            asset_sha256=asset_sha256,
            segment_start_ms=segment.segment_start_ms,
            segment_end_ms=segment.segment_end_ms,
            kind=segment.kind,
            meta=meta,
        )
        keys[segment.kind] = key
        cache.write(asset_sha256=asset_sha256, key=key, segment=segment)

    assert keys["frame_aggregate"] != keys["native_video"]
    assert (tmp_path / "embedding_cache" / f"{keys['frame_aggregate']}.json").is_file()
    assert (tmp_path / "embedding_cache" / f"{keys['native_video']}.json").is_file()

    restored_frame = cache.read(keys["frame_aggregate"])
    restored_native = cache.read(keys["native_video"])
    assert restored_frame == frame_segment
    assert restored_native == native_segment
    assert restored_frame.kind == "frame_aggregate"
    assert restored_native.kind == "native_video"
