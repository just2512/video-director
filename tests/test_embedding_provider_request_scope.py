"""Request-scope regression tests for frame and native-video Provider results."""
import pytest

from video_director.embedding_provider import encode_frame_aggregate, encode_native_video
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


MISMATCHED_REQUEST_SCOPES = [
    pytest.param("wrong-asset", 1000, 3000, id="asset-id"),
    pytest.param("asset-1", 900, 3000, id="segment-start"),
    pytest.param("asset-1", 1000, 2500, id="segment-end"),
]


class _FrameScopeMismatchProvider:
    def __init__(self, returned_asset_id, returned_start_ms, returned_end_ms):
        self.meta = _meta()
        self.returned_asset_id = returned_asset_id
        self.returned_start_ms = returned_start_ms
        self.returned_end_ms = returned_end_ms

    def fingerprint(self):
        return self.meta

    def encode_frames(
        self,
        image_paths,
        timestamps_ms,
        *,
        asset_id,
        segment_start_ms,
        segment_end_ms,
    ):
        return SegmentEmbedding(
            asset_id=self.returned_asset_id,
            segment_start_ms=self.returned_start_ms,
            segment_end_ms=self.returned_end_ms,
            kind="frame_aggregate",
            frames=(FrameEmbedding(1500, (1.0, 0.0)),),
            meta=self.meta,
        )


class _NativeVideoScopeMismatchProvider:
    def __init__(self, returned_asset_id, returned_start_ms, returned_end_ms):
        self.meta = _meta()
        self.returned_asset_id = returned_asset_id
        self.returned_start_ms = returned_start_ms
        self.returned_end_ms = returned_end_ms

    def fingerprint(self):
        return self.meta

    def encode_video(
        self,
        video_path,
        *,
        asset_id,
        segment_start_ms,
        segment_end_ms,
    ):
        return SegmentEmbedding(
            asset_id=self.returned_asset_id,
            segment_start_ms=self.returned_start_ms,
            segment_end_ms=self.returned_end_ms,
            kind="native_video",
            frames=(FrameEmbedding(1500, (1.0, 0.0)),),
            meta=self.meta,
        )


@pytest.mark.parametrize(
    ("returned_asset_id", "returned_start_ms", "returned_end_ms"),
    MISMATCHED_REQUEST_SCOPES,
)
def test_frame_aggregate_rejects_result_outside_requested_asset_or_time_scope(
    tmp_path, returned_asset_id, returned_start_ms, returned_end_ms
):
    provider = _FrameScopeMismatchProvider(
        returned_asset_id, returned_start_ms, returned_end_ms
    )

    with pytest.raises(ValueError, match="asset or segment bounds"):
        encode_frame_aggregate(
            provider,
            [tmp_path / "frame.jpg"],
            [1500],
            asset_id="asset-1",
            segment_start_ms=1000,
            segment_end_ms=3000,
        )


@pytest.mark.parametrize(
    ("returned_asset_id", "returned_start_ms", "returned_end_ms"),
    MISMATCHED_REQUEST_SCOPES,
)
def test_native_video_rejects_result_outside_requested_asset_or_time_scope(
    tmp_path, returned_asset_id, returned_start_ms, returned_end_ms
):
    provider = _NativeVideoScopeMismatchProvider(
        returned_asset_id, returned_start_ms, returned_end_ms
    )

    with pytest.raises(ValueError, match="asset or segment bounds"):
        encode_native_video(
            provider,
            tmp_path / "source.mp4",
            asset_id="asset-1",
            segment_start_ms=1000,
            segment_end_ms=3000,
        )
