# -*- coding: utf-8 -*-
"""Offline Chinese-CLIP RN50 provider for the existing embedding contract.

Weights are never downloaded. The checkpoint must already exist locally and
match the revision-bound SHA-256 used by the project's CPU benchmark.
"""
from __future__ import annotations

import hashlib
import os
import socket
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Sequence

from .segment_embedding import EmbeddingMeta, FrameEmbedding, SegmentEmbedding

MODEL_ID = "OFA-Sys/chinese-clip-rn50"
MODEL_REVISION = "b6105b749b09abbca05625f362e2c91920e9e816"
EXPECTED_WEIGHTS_SHA256 = "b196ee3ee528b70be1158ab1aafb1d2f1c801ad2d9ffb3bae31b0d305f82fc88"
MODEL_NAME = "RN50"
DIMENSION = 1024
CONTEXT_LENGTH = 52
PREPROCESS_VERSION = "cnclip-rn50-rgb224-bicubic-rgb-totensor-normalize-v1"
SAMPLING_POLICY = "ffmpeg-shot-index-midpoint-keyframe-v1"
SHOT_SPLIT_VERSION = "ffmpeg-scene-select-v1"
DEFAULT_CHECKPOINT = Path(r"D:\models\chinese-clip\clip_cn_rn50.pt")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def _network_disabled() -> Iterable[None]:
    """Fail closed if the model loader attempts an implicit weight download."""
    original = (
        socket.socket.connect,
        socket.socket.connect_ex,
        socket.create_connection,
        socket.socket.sendto,
    )

    def deny(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("Chinese-CLIP provider is offline; model downloads are disabled")

    socket.socket.connect = deny
    socket.socket.connect_ex = deny
    socket.create_connection = deny
    socket.socket.sendto = deny
    try:
        yield
    finally:
        (
            socket.socket.connect,
            socket.socket.connect_ex,
            socket.create_connection,
            socket.socket.sendto,
        ) = original


def _normalize(values: Sequence[Any]) -> tuple[float, ...]:
    vector = tuple(float(value) for value in values)
    if len(vector) != DIMENSION:
        raise ValueError(f"Chinese-CLIP RN50 must return {DIMENSION} dimensions, got {len(vector)}")
    if not all(__import__("math").isfinite(value) for value in vector):
        raise ValueError("Chinese-CLIP RN50 returned non-finite embedding values")
    scale = max(abs(value) for value in vector)
    if scale == 0.0:
        raise ValueError("Chinese-CLIP RN50 returned a zero embedding")
    scaled = tuple(value / scale for value in vector)
    norm = sum(value * value for value in scaled) ** 0.5
    if norm <= 1e-12:
        raise ValueError("Chinese-CLIP RN50 returned a zero embedding")
    return tuple(value / norm for value in scaled)


def _to_vector(output: Any) -> tuple[float, ...]:
    value = output
    for method in ("detach", "float", "cpu", "tolist"):
        function = getattr(value, method, None)
        if callable(function):
            value = function()
    while isinstance(value, (list, tuple)) and len(value) == 1 and isinstance(value[0], (list, tuple)):
        value = value[0]
    if not isinstance(value, (list, tuple)):
        raise ValueError("Chinese-CLIP RN50 returned an unsupported tensor shape")
    return _normalize(value)


class ChineseClipRN50Provider:
    """One local Chinese-CLIP text/image pair, CPU-only and frame_aggregate."""

    def __init__(self, checkpoint_path: str | Path, *, threads: int = 8) -> None:
        checkpoint = Path(checkpoint_path).expanduser().resolve()
        if checkpoint.name != "clip_cn_rn50.pt" or not checkpoint.is_file():
            raise FileNotFoundError(
                "Chinese-CLIP RN50 checkpoint must already exist as clip_cn_rn50.pt"
            )
        actual_sha = _sha256_file(checkpoint)
        if actual_sha != EXPECTED_WEIGHTS_SHA256:
            raise ValueError(
                "Chinese-CLIP RN50 checkpoint SHA-256 mismatch; refusing to load unverified weights"
            )

        import torch
        import cn_clip.clip as clip

        torch.set_num_threads(max(1, int(threads)))
        with _network_disabled():
            model, preprocess = clip.load_from_name(
                MODEL_NAME, device="cpu", download_root=str(checkpoint.parent)
            )
        model.eval()
        self._torch = torch
        self._clip = clip
        self._model = model
        self._preprocess = preprocess
        self._weights_sha256 = actual_sha
        self._dtype = str(next(model.parameters()).dtype).replace("torch.", "")
        if self._dtype != "float32":
            raise ValueError(f"Chinese-CLIP RN50 expected float32 weights, got {self._dtype}")

    def fingerprint(self) -> EmbeddingMeta:
        return EmbeddingMeta(
            provider="cn-clip",
            model_id=MODEL_ID,
            model_version=MODEL_REVISION,
            weights_sha256=self._weights_sha256,
            dimension=DIMENSION,
            normalized=True,
            dtype=self._dtype,
            preprocess_version=PREPROCESS_VERSION,
            sampling_policy=SAMPLING_POLICY,
            shot_split_version=SHOT_SPLIT_VERSION,
        )

    def encode_text(self, text: str) -> tuple[float, ...]:
        value = str(text or "").strip()
        if not value:
            raise ValueError("embedding query text must not be empty")
        tokenizer = getattr(self._clip, "_tokenizer", None)
        tokenize = getattr(tokenizer, "tokenize", None)
        if not callable(tokenize):
            raise RuntimeError("Chinese-CLIP tokenizer API is unavailable")
        token_count = len(tokenize(value))
        if token_count > CONTEXT_LENGTH - 2:
            raise ValueError(
                f"Chinese-CLIP RN50 text limit is {CONTEXT_LENGTH - 2} content tokens; "
                "query rejected without silent truncation"
            )
        tokens = self._clip.tokenize([value], context_length=CONTEXT_LENGTH).to("cpu")
        with self._torch.inference_mode():
            encoded = self._model.encode_text(tokens)
        return _to_vector(encoded)

    def encode_frames(
        self,
        image_paths: Sequence[Path],
        timestamps_ms: Sequence[int],
        *,
        asset_id: str,
        segment_start_ms: int,
        segment_end_ms: int,
    ) -> SegmentEmbedding:
        from PIL import Image

        paths = tuple(Path(path) for path in image_paths)
        timestamps = tuple(timestamps_ms)
        if not paths or len(paths) != len(timestamps):
            raise ValueError("frame paths and timestamps must have the same non-empty length")
        frames = []
        for path, timestamp in zip(paths, timestamps):
            if not path.is_file():
                raise FileNotFoundError(f"shot-index keyframe is missing: {path}")
            with Image.open(path) as image:
                tensor = self._preprocess(image.convert("RGB")).unsqueeze(0).to("cpu")
            with self._torch.inference_mode():
                encoded = self._model.encode_image(tensor)
            frames.append(FrameEmbedding(int(timestamp), _to_vector(encoded)))
        return SegmentEmbedding(
            asset_id=str(asset_id),
            segment_start_ms=int(segment_start_ms),
            segment_end_ms=int(segment_end_ms),
            kind="frame_aggregate",
            frames=tuple(frames),
            meta=self.fingerprint(),
        )


def configured_checkpoint_path() -> Path:
    configured = os.environ.get("VIDEO_DIRECTOR_CHINESE_CLIP_CHECKPOINT", "").strip()
    return Path(configured).expanduser() if configured else DEFAULT_CHECKPOINT
