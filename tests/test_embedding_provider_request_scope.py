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



class _FrameTimestampMismatchProvider:
    def __init__(self):
        self.meta = _meta()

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
            asset_id=asset_id,
            segment_start_ms=segment_start_ms,
            segment_end_ms=segment_end_ms,
            kind="frame_aggregate",
            frames=(FrameEmbedding(1600, (1.0, 0.0)),),
            meta=self.meta,
        )


class _NeverCalledFrameProvider:
    def fingerprint(self):
        return _meta()

    def encode_frames(self, *args, **kwargs):
        raise AssertionError("provider must not run for an invalid frame request")


def test_frame_aggregate_rejects_provider_timestamps_that_do_not_match_requested_frames(
    tmp_path,
):
    with pytest.raises(ValueError, match="do not match the requested frame timestamps"):
        encode_frame_aggregate(
            _FrameTimestampMismatchProvider(),
            [tmp_path / "frame.jpg"],
            [1500],
            asset_id="asset-1",
            segment_start_ms=1000,
            segment_end_ms=3000,
        )


@pytest.mark.parametrize(
    ("image_count", "timestamps", "message"),
    [
        (0, (), "same non-empty length"),
        (2, (1500,), "same non-empty length"),
        (2, (1500, 1500), "strictly increasing"),
        (1, (999,), "within the segment bounds"),
        (1, (True,), "within the segment bounds"),
    ],
)
def test_frame_aggregate_rejects_invalid_frame_request_before_provider_call(
    tmp_path, image_count, timestamps, message
):
    image_paths = [tmp_path / f"frame-{index}.jpg" for index in range(image_count)]

    with pytest.raises(ValueError, match=message):
        encode_frame_aggregate(
            _NeverCalledFrameProvider(),
            image_paths,
            timestamps,
            asset_id="asset-1",
            segment_start_ms=1000,
            segment_end_ms=3000,
        )
