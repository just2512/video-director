from dataclasses import replace
from pathlib import Path

import pytest

from video_director.segment_embedding import model_pair_compatible

from video_director.chinese_clip_rn50_provider import (
    CONTEXT_LENGTH,
    DIMENSION,
    EXPECTED_WEIGHTS_SHA256,
    MODEL_REVISION,
    PREPROCESS_VERSION,
    SAMPLING_POLICY,
    SHOT_SPLIT_VERSION,
    ChineseClipRN50Provider,
    _normalize,
    _to_vector,
)


def test_rn50_provider_identity_is_fixed_to_the_verified_checkpoint():
    assert DIMENSION == 1024
    assert len(EXPECTED_WEIGHTS_SHA256) == 64
    assert MODEL_REVISION == "b6105b749b09abbca05625f362e2c91920e9e816"


def test_rn50_provider_fingerprint_covers_verified_inference_contract():
    provider = ChineseClipRN50Provider.__new__(ChineseClipRN50Provider)
    provider._weights_sha256 = EXPECTED_WEIGHTS_SHA256
    provider._dtype = "float32"

    fingerprint = provider.fingerprint().fingerprint()

    assert fingerprint["provider"] == "cn-clip"
    assert fingerprint["model_id"] == "OFA-Sys/chinese-clip-rn50"
    assert fingerprint["model_version"] == MODEL_REVISION
    assert fingerprint["weights_sha256"] == EXPECTED_WEIGHTS_SHA256
    assert fingerprint["dimension"] == DIMENSION
    assert fingerprint["normalized"] is True
    assert fingerprint["dtype"] == "float32"
    assert fingerprint["preprocess_version"] == PREPROCESS_VERSION
    assert fingerprint["sampling_policy"] == SAMPLING_POLICY
    assert fingerprint["shot_split_version"] == SHOT_SPLIT_VERSION


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("dtype", "float16"),
        ("dimension", 768),
        ("normalized", False),
    ],
)
def test_rn50_model_pair_rejects_incompatible_vector_representations(field, value):
    provider = ChineseClipRN50Provider.__new__(ChineseClipRN50Provider)
    provider._weights_sha256 = EXPECTED_WEIGHTS_SHA256
    provider._dtype = "float32"
    image_meta = provider.fingerprint()

    assert model_pair_compatible(image_meta, image_meta)
    assert not model_pair_compatible(
        image_meta, replace(image_meta, **{field: value})
    )


def test_rn50_vector_normalization_and_dimension_validation():
    vector = _normalize([1.0] * DIMENSION)
    assert len(vector) == DIMENSION
    assert sum(value * value for value in vector) == pytest.approx(1.0)
    with pytest.raises(ValueError, match="1024 dimensions"):
        _normalize([1.0, 0.0])


def test_rn50_tensor_conversion_accepts_single_batch_row():
    class Tensor:
        def detach(self): return self
        def float(self): return self
        def cpu(self): return self
        def tolist(self): return [[1.0] * DIMENSION]

    assert len(_to_vector(Tensor())) == DIMENSION


def test_rn50_text_limit_is_not_silently_truncated():
    provider = ChineseClipRN50Provider.__new__(ChineseClipRN50Provider)
    class Tokenizer:
        @staticmethod
        def tokenize(value):
            return list(range(CONTEXT_LENGTH))
    class Clip:
        _tokenizer = Tokenizer()
    provider._clip = Clip()
    with pytest.raises(ValueError, match="rejected without silent truncation"):
        provider.encode_text("超长查询")


def test_rn50_provider_rejects_missing_checkpoint_before_importing_runtime(tmp_path):
    with pytest.raises(FileNotFoundError, match="already exist"):
        ChineseClipRN50Provider(tmp_path / "clip_cn_rn50.pt")
