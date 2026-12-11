#!/usr/bin/env python3
"""Offline local-embedding benchmark for EmbeddingGemma 2, SigLIP 2 and Qwen3-VL-Embedding.

All model files, images and videos must already exist locally. No model or
runtime dependency is downloaded by this tool. CI uses fake adapters only.

Input modes:
- frame_aggregate: encode each image independently, then mean-pool and L2-normalize.
- native_video: pass each local video file directly to a model video encoder.
  This mode is supported only by Qwen3-VL-Embedding.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
from importlib import metadata as importlib_metadata
import json
import logging
import math
import os
import platform
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Sequence

if __package__:
    from .benchmark_cn_clip_cpu import (
        aggregate_frame_vectors,
        block_network,
        evaluate_retrieval,
        normalize_vector,
        process_memory_mb,
        validate_query_asset_labels,
        validate_query_type,
    )
else:
    from benchmark_cn_clip_cpu import (
        aggregate_frame_vectors,
        block_network,
        evaluate_retrieval,
        normalize_vector,
        process_memory_mb,
        validate_query_asset_labels,
        validate_query_type,
    )

EMBEDDINGGEMMA2_MAX_TEXT_TOKENS = 8192


MODEL_SOURCES = {
    "embeddinggemma2": "google/embeddinggemma-2",
    "siglip2": "google/siglip2-base-patch16-224",
    "qwen3-vl": "Qwen/Qwen3-VL-Embedding-2B",
}
DEFAULT_QUERY_INSTRUCTION = (
    "Retrieve video segments that visually match the user's shot requirement."
)
PREPROCESS_VERSIONS = {
    # The local model-directory SHA-256 in each report binds the exact processor/config files.
    "siglip2": "siglip2-transformers-auto-processor-v1",
    "embeddinggemma2": "embeddinggemma2-sentence-transformers-text-vision-v1",
    "qwen3-vl": "qwen3-vl-official-multimodal-processor-v1",
}
FRAME_AGGREGATE_SAMPLING_POLICY = "dataset-explicit-timestamps-all-frames-v1"


def resolve_sampling_policy(args: argparse.Namespace) -> str:
    """Return the declared policy or the exact sampling contract used by this runner."""
    declared = getattr(args, "sampling_policy", "")
    if isinstance(declared, str) and declared.strip():
        return declared.strip()
    if args.input_mode == "frame_aggregate":
        return FRAME_AGGREGATE_SAMPLING_POLICY
    fps = format(float(args.fps), ".12g")
    return f"qwen3-vl-native-video-fps-{fps}-max-frames-{int(args.max_frames)}-v1"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def package_version(distribution: str) -> str | None:
    try:
        return importlib_metadata.version(distribution)
    except importlib_metadata.PackageNotFoundError:
        return None


def sha256_directory(path: Path) -> str:
    """Fingerprint every regular model file by relative path and file digest."""
    root = path.resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"model path must be an existing local directory: {root}")
    digest = hashlib.sha256()
    files = sorted(
        item for item in root.rglob("*")
        if item.is_file() and not item.is_symlink()
    )
    if not files:
        raise ValueError(f"model directory contains no regular files: {root}")
    for item in files:
        relative = item.relative_to(root).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(bytes.fromhex(sha256_file(item)))
    return digest.hexdigest()


def resolve_local_file(dataset_dir: Path, raw_path: Any, *, field: str) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError(f"{field} must be a non-empty local path")
    lowered = raw_path.strip().lower()
    if lowered.startswith(("http://", "https://", "file://", "s3://")):
        raise ValueError(f"{field} must be a local path; URLs are not accepted")
    resolved = (dataset_dir / raw_path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"{field} does not exist locally: {resolved}")
    return resolved


def load_dataset(
    path: Path, input_mode: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    assets = payload.get("assets")
    queries = payload.get("queries")
    if not isinstance(assets, list) or not assets:
        raise ValueError("dataset.assets must be a non-empty array")
    if not isinstance(queries, list) or not queries:
        raise ValueError("dataset.queries must be a non-empty array")

    known_ids: set[str] = set()
    for asset in assets:
        if not isinstance(asset, dict):
            raise ValueError("each asset must be an object")
        asset_id = asset.get("asset_id")
        if not isinstance(asset_id, str) or not asset_id.strip() or asset_id in known_ids:
            raise ValueError("each asset needs a unique non-empty asset_id")
        known_ids.add(asset_id)

        if input_mode == "native_video":
            asset["_resolved_video"] = resolve_local_file(
                path.parent, asset.get("video"), field=f"asset {asset_id} video"
            )
            continue

        raw_frames = asset.get("frames")
        if raw_frames is None and "image" in asset:
            raw_frames = [{"timestamp_ms": 0, "image": asset["image"]}]
        if not isinstance(raw_frames, list) or not raw_frames:
            raise ValueError(f"asset {asset_id} needs image or a non-empty frames array")
        resolved_frames: list[dict[str, Any]] = []
        previous_timestamp = -1
        for frame in raw_frames:
            if not isinstance(frame, dict):
                raise ValueError(f"asset {asset_id} frames must be objects")
            timestamp = frame.get("timestamp_ms", 0)
            if isinstance(timestamp, bool) or not isinstance(timestamp, int):
                raise ValueError(f"asset {asset_id} timestamp_ms must be an integer")
            if timestamp < 0 or timestamp <= previous_timestamp:
                raise ValueError(
                    f"asset {asset_id} frame timestamps must be non-negative and strictly increasing"
                )
            previous_timestamp = timestamp
            resolved_frames.append({
                "timestamp_ms": timestamp,
                "image_path": resolve_local_file(
                    path.parent, frame.get("image"), field=f"asset {asset_id} frame image"
                ),
            })
        asset["_resolved_frames"] = resolved_frames

    seen_query_ids: set[str] = set()
    for query in queries:
        if not isinstance(query, dict):
            raise ValueError("each query must be an object")
        query_id = query.get("query_id")
        text = query.get("text")
        if (
            not isinstance(query_id, str) or not query_id.strip()
            or query_id in seen_query_ids
            or not isinstance(text, str) or not text.strip()
        ):
            raise ValueError("each query needs a unique query_id and non-empty text")
        seen_query_ids.add(query_id)
        validate_query_type(query.get("query_type"))
        relevant, hard_negatives = validate_query_asset_labels(query)
        unknown = (relevant | hard_negatives) - known_ids
        if unknown:
            raise ValueError(f"query {query_id} references unknown assets: {sorted(unknown)}")
    return assets, queries


def validate_mode(model_name: str, input_mode: str) -> None:
    if model_name not in MODEL_SOURCES:
        raise ValueError(f"unsupported model: {model_name}")
    if input_mode not in {"frame_aggregate", "native_video"}:
        raise ValueError(f"unsupported input mode: {input_mode}")
    if input_mode == "native_video" and model_name != "qwen3-vl":
        raise ValueError("native_video is supported only by the Qwen3-VL video input adapter")


def _rows_to_vectors(output: Any) -> list[list[float]]:
    if hasattr(output, "pooler_output"):
        output = output.pooler_output
    elif isinstance(output, tuple) and output:
        output = output[0]
    if hasattr(output, "detach"):
        output = output.detach().float().cpu().tolist()
    elif hasattr(output, "tolist"):
        output = output.tolist()
    if not isinstance(output, list):
        raise TypeError("embedding adapter must return a 2D list or tensor")
    if output and isinstance(output[0], (int, float)):
        output = [output]
    return [normalize_vector(row) for row in output]


def _batched(items: Sequence[Any], batch_size: int):
    for start in range(0, len(items), batch_size):
        yield items[start : start + batch_size]


def _loaded_parameter_dtype(model) -> str | None:
    """Return the dtype of an actually loaded model parameter, never a CLI default."""
    parameters = getattr(model, "parameters", None)
    if not callable(parameters):
        return None
    try:
        parameter = next(iter(parameters()))
    except (StopIteration, TypeError):
        return None
    dtype = getattr(parameter, "dtype", None)
    return str(dtype).removeprefix("torch.") if dtype is not None else None


class Siglip2Adapter:
    """Transformers adapter using one local SigLIP 2 text/image model pair."""

    def __init__(self, model_path: Path, batch_size: int, threads: int):
        import torch
        from transformers import AutoModel, AutoProcessor

        torch.set_num_threads(threads)
        with block_network():
            self.processor = AutoProcessor.from_pretrained(
                str(model_path), local_files_only=True
            )
            self.model = AutoModel.from_pretrained(
                str(model_path), local_files_only=True
            )
        self.model.to("cpu").eval()
        self.model_dtype = _loaded_parameter_dtype(self.model)
        self.torch = torch
        self.batch_size = batch_size
        text_config = getattr(self.model.config, "text_config", None)
        self.max_text_tokens = (
            getattr(text_config, "max_position_embeddings", None)
            or getattr(self.model.config, "max_position_embeddings", None)
        )
        if not isinstance(self.max_text_tokens, int) or self.max_text_tokens < 2:
            raise RuntimeError("SigLIP 2 tokenizer maximum length is unavailable in model config")
        self.model_info = {
            "model_id": MODEL_SOURCES["siglip2"],
            "architecture": "SigLIP2 base patch16 224",
            "runtime": "transformers",
            "dtype": self.model_dtype,
            "max_text_tokens": self.max_text_tokens,
            "input_modes": ["frame_aggregate"],
            "preprocess_version": PREPROCESS_VERSIONS["siglip2"],
        }

    def encode_texts(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        tokenizer = self.processor.tokenizer
        for batch in _batched(texts, self.batch_size):
            tokenized = tokenizer(
                list(batch), add_special_tokens=True, padding=False, truncation=False
            )
            lengths = [len(row) for row in tokenized["input_ids"]]
            if any(length > self.max_text_tokens for length in lengths):
                raise ValueError(
                    f"SigLIP 2 text limit is {self.max_text_tokens} tokens; "
                    "over-limit query rejected without truncation"
                )
            inputs = self.processor(
                text=list(batch), padding=True, truncation=False, return_tensors="pt"
            )
            with self.torch.inference_mode():
                features = self.model.get_text_features(
                    input_ids=inputs["input_ids"].to("cpu"),
                    attention_mask=inputs.get("attention_mask").to("cpu")
                    if inputs.get("attention_mask") is not None else None,
                )
            vectors.extend(_rows_to_vectors(features))
        return vectors

    def encode_images(self, image_paths: Sequence[Path]) -> list[list[float]]:
        from PIL import Image

        vectors: list[list[float]] = []
        for batch_paths in _batched(image_paths, self.batch_size):
            images = []
            for image_path in batch_paths:
                with Image.open(image_path) as image:
                    images.append(image.convert("RGB").copy())
            inputs = self.processor(images=images, return_tensors="pt")
            image_inputs = {
                "pixel_values": inputs["pixel_values"].to("cpu")
            }
            for key in ("pixel_attention_mask", "spatial_shapes"):
                if inputs.get(key) is not None:
                    image_inputs[key] = inputs[key].to("cpu")
            with self.torch.inference_mode():
                features = self.model.get_image_features(**image_inputs)
            vectors.extend(_rows_to_vectors(features))
        return vectors


class EmbeddingGemma2Adapter:
    """Sentence-Transformers adapter for EmbeddingGemma 2 text+vision on CPU.

    The audio encoder is explicitly disabled. Image inputs are encoded in the
    shared text/vision space. Video files are not reported as native_video:
    this adapter uses the project's timestamped frame_aggregate input contract.
    """

    def __init__(self, model_path: Path, batch_size: int, threads: int):
        import torch
        from sentence_transformers import SentenceTransformer

        torch.set_num_threads(threads)
        with block_network():
            self.model = SentenceTransformer(
                str(model_path),
                device="cpu",
                model_kwargs={
                    "torch_dtype": torch.float32,
                    "local_files_only": True,
                },
                config_kwargs={"audio_config": None},
            )

        self.torch = torch
        self.model_dtype = _loaded_parameter_dtype(self.model)
        self.batch_size = batch_size
        self.query_prompt_name = "SearchQuery"
        prompts = getattr(self.model, "prompts", None)
        if not isinstance(prompts, dict) or not isinstance(
            prompts.get(self.query_prompt_name), str
        ):
            raise RuntimeError(
                "EmbeddingGemma 2 checkpoint must expose its SearchQuery prompt"
            )
        self.query_prompt = prompts[self.query_prompt_name]

        try:
            first_module = self.model[0]
        except (TypeError, IndexError, KeyError) as exc:
            raise RuntimeError(
                "EmbeddingGemma 2 SentenceTransformer has no first tokenizer module"
            ) from exc
        self.tokenizer = getattr(first_module, "tokenizer", None)
        if self.tokenizer is None:
            raise RuntimeError("EmbeddingGemma 2 tokenizer is unavailable")

        declared_max_tokens = getattr(self.model, "max_seq_length", None)
        if isinstance(declared_max_tokens, bool) or not isinstance(
            declared_max_tokens, (int, float)
        ) or not math.isfinite(declared_max_tokens) or declared_max_tokens < 8:
            raise RuntimeError(
                "EmbeddingGemma 2 SentenceTransformer max_seq_length is unavailable or invalid"
            )
        # SentenceTransformers 6.3 currently reports 1e30 for this checkpoint,
        # although the supported shared text context is 8192 tokens. Cap both
        # the adapter preflight and SentenceTransformer's actual tokenizer path.
        self.max_text_tokens = min(
            int(declared_max_tokens), EMBEDDINGGEMMA2_MAX_TEXT_TOKENS
        )
        self.model.max_seq_length = self.max_text_tokens
        self.tokenizer.model_max_length = self.max_text_tokens
        get_dimension = getattr(self.model, "get_embedding_dimension", None)
        if not callable(get_dimension):
            get_dimension = getattr(self.model, "get_sentence_embedding_dimension", None)
        if not callable(get_dimension):
            raise RuntimeError("EmbeddingGemma 2 embedding dimension API is unavailable")
        dimension = get_dimension()
        if dimension != 768:
            raise RuntimeError(
                f"EmbeddingGemma 2 native output dimension must be 768, got {dimension!r}"
            )

        self.model_info = {
            "model_id": MODEL_SOURCES["embeddinggemma2"],
            "architecture": "EmbeddingGemma 2 text+vision (audio encoder disabled)",
            "runtime": "sentence-transformers",
            "dtype": self.model_dtype,
            "max_text_tokens": self.max_text_tokens,
            "embedding_dimension": dimension,
            "query_prompt_name": self.query_prompt_name,
            "image_prompt": None,
            "active_encoders": {"text": True, "vision": True, "audio": False},
            "input_modes": ["frame_aggregate"],
            "video_semantics": (
                "This adapter scores timestamped image frames and mean-aggregates "
                "them; it does not claim native_video temporal encoding."
            ),
            "preprocess_version": PREPROCESS_VERSIONS["embeddinggemma2"],
        }

    def _validate_query_lengths(self, texts: Sequence[str]) -> None:
        prompted = [self.query_prompt + text for text in texts]
        encoded = self.tokenizer(
            prompted,
            add_special_tokens=True,
            padding=False,
            truncation=False,
        )
        input_ids = encoded.get("input_ids")
        if not isinstance(input_ids, list) or len(input_ids) != len(texts):
            raise RuntimeError(
                "EmbeddingGemma 2 tokenizer returned an unexpected batch shape"
            )
        if input_ids and isinstance(input_ids[0], int):
            lengths = [len(input_ids)]
        else:
            lengths = [len(row) for row in input_ids]
        too_long = [
            length for length in lengths if length > self.max_text_tokens
        ]
        if too_long:
            raise ValueError(
                f"EmbeddingGemma 2 SearchQuery exceeds "
                f"max_seq_length={self.max_text_tokens}; rejected without truncation"
            )

    def encode_texts(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for batch in _batched(texts, self.batch_size):
            self._validate_query_lengths(batch)
            encoded = self.model.encode(
                list(batch),
                prompt_name=self.query_prompt_name,
                batch_size=self.batch_size,
                convert_to_numpy=True,
                normalize_embeddings=True,
                show_progress_bar=False,
            )
            vectors.extend(_rows_to_vectors(encoded))
        return vectors

    def encode_images(self, image_paths: Sequence[Path]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for batch in _batched(image_paths, self.batch_size):
            encoded = self.model.encode(
                [{"image": str(path)} for path in batch],
                batch_size=self.batch_size,
                convert_to_numpy=True,
                normalize_embeddings=True,
                show_progress_bar=False,
            )
            vectors.extend(_rows_to_vectors(encoded))
        return vectors


class Qwen3VLAdapter:
    """Adapter for the official local Qwen3-VL-Embedding implementation."""

    def __init__(
        self,
        model_path: Path,
        code_root: Path,
        *,
        batch_size: int,
        max_length: int,
        fps: float,
        max_frames: int,
        instruction: str,
        threads: int,
        dtype: str,
    ):
        import torch

        module_file = code_root / "src" / "models" / "qwen3_vl_embedding.py"
        if not module_file.is_file():
            raise FileNotFoundError(
                "qwen-code-root must contain src/models/qwen3_vl_embedding.py"
            )
        # Load the exact requested source file under a private module name; do not
        # accidentally resolve an unrelated top-level package named "src".
        sys.path.insert(0, str(code_root))
        module_name = "video_director_qwen3_vl_embedding"
        spec = importlib.util.spec_from_file_location(module_name, module_file)
        if spec is None or spec.loader is None:
            sys.path.remove(str(code_root))
            raise RuntimeError("could not create an import spec for the local Qwen source")
        embedding_module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = embedding_module
        self._module_logger = logging.getLogger(module_name)
        try:
            spec.loader.exec_module(embedding_module)
        except Exception as exc:
            sys.modules.pop(module_name, None)
            raise RuntimeError(
                "failed to import the local Qwen3-VL-Embedding source; install its "
                "runtime dependencies in the local environment first"
            ) from exc
        finally:
            try:
                sys.path.remove(str(code_root))
            except ValueError:
                pass

        embedder_class = getattr(embedding_module, "Qwen3VLEmbedder", None)
        if embedder_class is None:
            raise RuntimeError("Qwen source does not expose Qwen3VLEmbedder")

        # The upstream wrapper chooses CUDA whenever torch.cuda.is_available().
        # Force the constructor onto CPU for a comparable CPU-only benchmark.
        dtype_map = {"float32": torch.float32, "bfloat16": torch.bfloat16}
        if dtype not in dtype_map:
            raise ValueError(f"unsupported Qwen CPU dtype: {dtype}")
        torch.set_num_threads(threads)
        original_cuda_available = torch.cuda.is_available
        torch.cuda.is_available = lambda: False
        try:
            with block_network():
                self.embedder = embedder_class(
                    model_name_or_path=str(model_path),
                    max_length=max_length,
                    fps=fps,
                    max_frames=max_frames,
                    torch_dtype=dtype_map[dtype],
                    local_files_only=True,
                )
        finally:
            torch.cuda.is_available = original_cuda_available

        self.torch = torch
        self.batch_size = batch_size
        self.instruction = instruction
        self.max_length = max_length
        self.fps = fps
        self.max_frames = max_frames
        self.dtype = dtype
        self.model_dtype = _loaded_parameter_dtype(self.embedder)
        self.model_info = {
            "model_id": MODEL_SOURCES["qwen3-vl"],
            "architecture": "Qwen3-VL-Embedding-2B",
            "runtime": "official Qwen3-VL-Embedding Transformers wrapper",
            "max_text_tokens": max_length,
            "dtype": self.model_dtype,
            "instruction": instruction,
            "input_modes": ["frame_aggregate", "native_video"],
            "model_source_commit": self._source_commit(code_root),
            "preprocess_version": PREPROCESS_VERSIONS["qwen3-vl"],
        }

    @staticmethod
    def _source_commit(code_root: Path) -> str | None:
        try:
            result = subprocess.run(
                ["git", "-C", str(code_root), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True, timeout=5,
            )
            return result.stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            return None

    def _check_text_limit(self, text: str) -> None:
        conversation = self.embedder.format_model_input(
            text=text, instruction=self.instruction
        )
        token_ids = self.embedder.processor.apply_chat_template(
            conversation, add_generation_prompt=True, tokenize=True
        )
        if len(token_ids) > self.max_length:
            raise ValueError(
                f"Qwen3-VL text input exceeds configured max_length={self.max_length}; "
                "rejected before the upstream wrapper can truncate it"
            )

    def _process(self, inputs: list[dict[str, Any]]) -> Any:
        """Reject upstream multimodal preprocessing fallbacks instead of scoring NULL input."""
        logged_errors: list[logging.LogRecord] = []

        class CaptureErrors(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                if record.levelno >= logging.ERROR:
                    logged_errors.append(record)

        handler = CaptureErrors()
        logger = getattr(self, "_module_logger", logging.getLogger(__name__))
        logger.addHandler(handler)
        try:
            result = self.embedder.process(inputs)
        finally:
            logger.removeHandler(handler)
            handler.close()
        if logged_errors:
            raise RuntimeError(
                "Qwen multimodal preprocessing logged an error; refusing to score "
                "the upstream NULL-text fallback"
            )
        return result

    def encode_texts(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for batch in _batched(texts, self.batch_size):
            for text in batch:
                self._check_text_limit(text)
            inputs = [
                {"text": text, "instruction": self.instruction}
                for text in batch
            ]
            with self.torch.inference_mode(), block_network():
                result = self._process(inputs)
            vectors.extend(_rows_to_vectors(result))
        return vectors

    def encode_images(self, image_paths: Sequence[Path]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for batch in _batched(image_paths, self.batch_size):
            inputs = [
                {"image": str(image_path), "instruction": self.instruction}
                for image_path in batch
            ]
            with self.torch.inference_mode(), block_network():
                result = self._process(inputs)
            vectors.extend(_rows_to_vectors(result))
        return vectors

    def encode_videos(
        self, video_paths: Sequence[Path], *, fps: float, max_frames: int
    ) -> list[list[float]]:
        vectors: list[list[float]] = []
        for batch in _batched(video_paths, self.batch_size):
            inputs = [{
                "video": str(video_path),
                "fps": fps,
                "max_frames": max_frames,
                "instruction": self.instruction,
            } for video_path in batch]
            with self.torch.inference_mode(), block_network():
                result = self._process(inputs)
            vectors.extend(_rows_to_vectors(result))
        return vectors


def create_adapter(args: argparse.Namespace):
    validate_mode(args.model, args.input_mode)
    model_path = Path(args.model_path).expanduser().resolve()
    if not model_path.is_dir():
        raise NotADirectoryError(f"model-path must be an existing local directory: {model_path}")
    if args.model == "siglip2":
        return Siglip2Adapter(model_path, args.batch_size, args.threads)
    if args.model == "embeddinggemma2":
        return EmbeddingGemma2Adapter(model_path, args.batch_size, args.threads)
    if not args.qwen_code_root:
        raise ValueError("--qwen-code-root is required for qwen3-vl")
    return Qwen3VLAdapter(
        model_path,
        Path(args.qwen_code_root).expanduser().resolve(),
        batch_size=args.batch_size,
        max_length=args.max_length,
        fps=args.fps,
        max_frames=args.max_frames,
        instruction=args.instruction,
        threads=args.threads,
        dtype=args.dtype,
    )


def run_benchmark(
    args: argparse.Namespace,
    *,
    adapter_factory=create_adapter,
) -> dict[str, Any]:
    validate_mode(args.model, args.input_mode)
    if args.batch_size < 1 or args.repeats < 1 or args.threads < 1:
        raise ValueError("batch-size, repeats and threads must be positive integers")
    if args.fps <= 0 or args.max_frames < 1 or args.max_length < 8:
        raise ValueError("fps, max-frames and max-length must be positive and usable")

    model_path = Path(args.model_path).expanduser().resolve()
    model_sha256 = sha256_directory(model_path)
    dataset_path = Path(args.dataset).expanduser().resolve()
    assets, queries = load_dataset(dataset_path, args.input_mode)
    output_path = Path(args.output).expanduser().resolve()
    protected_inputs = {dataset_path}
    for asset in assets:
        if args.input_mode == "native_video":
            protected_inputs.add(asset["_resolved_video"].resolve())
        else:
            protected_inputs.update(
                frame["image_path"].resolve() for frame in asset["_resolved_frames"]
            )
    if output_path in protected_inputs:
        raise ValueError("output must not overwrite the dataset or any source media asset")
    # Path resolution catches symlinks, but not hard links: two distinct paths
    # can still name the same file content. Since the benchmark writes its
    # report in place, refuse an existing multiply-linked target rather than
    # risk truncating a dataset, source asset, or model file through an alias.
    try:
        output_stat = output_path.stat()
    except FileNotFoundError:
        output_stat = None
    except OSError as exc:
        raise ValueError(f"cannot safely inspect existing output path: {exc}") from exc
    if (
        output_stat is not None
        and output_path.is_file()
        and getattr(output_stat, "st_nlink", 1) > 1
    ):
        raise ValueError("output must not overwrite an existing file with multiple hard links")
    try:
        output_path.relative_to(model_path)
    except ValueError:
        pass
    else:
        raise ValueError("output must not be placed inside the local model directory")
    query_texts = [item["text"] for item in queries]

    memory: dict[str, Any] = {"before_model_load": process_memory_mb()}
    load_started = time.perf_counter()
    with block_network():
        adapter = adapter_factory(args)
    load_seconds = time.perf_counter() - load_started
    torch_module = getattr(adapter, "torch", None)
    if torch_module is not None:
        torch_module.set_num_threads(args.threads)
    memory["after_model_load"] = process_memory_mb()

    # Warm-up is deliberately local and excluded from measured repetitions.
    with block_network():
        adapter.encode_texts(query_texts[:1])
        if args.input_mode == "native_video":
            adapter.encode_videos(
                [assets[0]["_resolved_video"]],
                fps=args.fps,
                max_frames=args.max_frames,
            )
        else:
            adapter.encode_images([assets[0]["_resolved_frames"][0]["image_path"]])
    memory["after_warmup"] = process_memory_mb()

    text_vectors: list[list[float]] = []
    segment_vectors: list[list[float]] = []
    text_samples_ms: list[float] = []
    visual_samples_ms: list[float] = []
    aggregate_samples_ms: list[float] = []
    repeat_memory: list[dict[str, Any]] = []

    for repeat in range(args.repeats):
        started = time.perf_counter()
        with block_network():
            current_texts = adapter.encode_texts(query_texts)
        elapsed = (time.perf_counter() - started) * 1000.0
        text_samples_ms.extend([elapsed / len(query_texts)] * len(query_texts))
        text_vectors = current_texts

        if args.input_mode == "native_video":
            video_paths = [asset["_resolved_video"] for asset in assets]
            started = time.perf_counter()
            with block_network():
                current_segments = adapter.encode_videos(
                    video_paths, fps=args.fps, max_frames=args.max_frames
                )
            elapsed = (time.perf_counter() - started) * 1000.0
            visual_samples_ms.extend([elapsed / len(video_paths)] * len(video_paths))
            segment_vectors = current_segments
        else:
            frame_rows = [
                frame for asset in assets for frame in asset["_resolved_frames"]
            ]
            image_paths = [frame["image_path"] for frame in frame_rows]
            started = time.perf_counter()
            with block_network():
                frame_vectors = adapter.encode_images(image_paths)
            elapsed = (time.perf_counter() - started) * 1000.0
            visual_samples_ms.extend([elapsed / len(image_paths)] * len(image_paths))

            aggregate_started = time.perf_counter()
            offset = 0
            current_segments = []
            for asset in assets:
                count = len(asset["_resolved_frames"])
                current_segments.append(
                    aggregate_frame_vectors(frame_vectors[offset : offset + count])
                )
                offset += count
            aggregate_samples_ms.append(
                (time.perf_counter() - aggregate_started) * 1000.0 / len(assets)
            )
            segment_vectors = current_segments
        repeat_memory.append({"repeat": repeat + 1, **process_memory_mb()})

    asset_ids = [asset["asset_id"] for asset in assets]
    retrieval = evaluate_retrieval(
        asset_ids,
        segment_vectors,
        queries,
        text_vectors,
        top_ks=(1, 5, 10),
    )
    if args.input_mode == "native_video":
        manifest = [
            {
                "asset_id": asset["asset_id"],
                "kind": "native_video",
                "fps": args.fps,
                "max_frames": args.max_frames,
            }
            for asset in assets
        ]
    else:
        manifest = [
            {
                "asset_id": asset["asset_id"],
                "kind": "frame_aggregate",
                "frame_count": len(asset["_resolved_frames"]),
                "timestamps_ms": [
                    frame["timestamp_ms"] for frame in asset["_resolved_frames"]
                ],
            }
            for asset in assets
        ]

    preprocess_version = (
        getattr(args, "preprocess_version", "")
        or adapter.model_info.get("preprocess_version")
    )
    sampling_policy = resolve_sampling_policy(args)
    embedding_dimension = len(segment_vectors[0]) if segment_vectors else None
    vectors_normalized = bool(segment_vectors and text_vectors) and all(
        math.isclose(
            math.sqrt(sum(float(value) * float(value) for value in vector)),
            1.0,
            rel_tol=0.0,
            abs_tol=1e-5,
        )
        for vector in (*segment_vectors, *text_vectors)
    )

    report = {
        "schema_version": 1,
        "embedding_kind": args.input_mode,
        "aggregation_policy": (
            "mean_then_l2_normalize" if args.input_mode == "frame_aggregate" else None
        ),
        "model": {
            **adapter.model_info,
            "source": MODEL_SOURCES[args.model],
            "local_model_directory_sha256": model_sha256,
            "model_revision": args.model_revision or None,
            "weights_downloaded_by_tool": False,
            "model_directory": "omitted",
        },
        "model_fingerprint": {
            "model_revision": args.model_revision or None,
            "weights_or_directory_sha256": model_sha256,
            "input_mode": args.input_mode,
            "dtype": adapter.model_info.get("dtype"),
            "embedding_dimension": embedding_dimension,
            "normalized": vectors_normalized,
            "preprocess_version": preprocess_version or None,
            "sampling_policy": sampling_policy or None,
            "instruction_sha256": hashlib.sha256(
                str(args.instruction).encode("utf-8")
            ).hexdigest(),
            "missing_required_fields": [
                field for field, value in (
                    ("model_revision", args.model_revision or None),
                    ("dtype", adapter.model_info.get("dtype")),
                    ("embedding_dimension", embedding_dimension),
                    ("normalized", vectors_normalized),
                    ("preprocess_version", preprocess_version or None),
                    ("sampling_policy", sampling_policy or None),
                ) if not value
            ],
            "status": (
                "COMPLETE" if all((
                    args.model_revision,
                    adapter.model_info.get("dtype"),
                    embedding_dimension,
                    vectors_normalized,
                    preprocess_version,
                    sampling_policy,
                )) else "INCOMPLETE"
            ),
        },
        "runtime": {
            "python": platform.python_version(),
            "torch": getattr(getattr(adapter, "torch", None), "__version__", None),
            "transformers": package_version("transformers"),
            "pillow": package_version("Pillow"),
            "platform": platform.platform(),
            "cpu_model": platform.processor() or None,
            "logical_cpu_count": os.cpu_count(),
            "device": "cpu",
            "torch_threads": args.threads,
            "batch_size": args.batch_size,
            "repeats": args.repeats,
            "network_policy": "Python socket connections blocked during load and inference",
        },
        "dataset": {
            "sha256": sha256_file(dataset_path),
            "asset_count": len(assets),
            "query_count": len(queries),
            "query_texts_and_absolute_paths_omitted": True,
            "assets": manifest,
        },
        "performance": {
            "model_load_seconds_including_imports": load_seconds,
            "text_encode_ms_per_query": {
                "mean": sum(text_samples_ms) / len(text_samples_ms),
                "samples": len(text_samples_ms),
            },
            "visual_encode_ms_per_asset_or_frame": {
                "mean": sum(visual_samples_ms) / len(visual_samples_ms),
                "samples": len(visual_samples_ms),
            },
            "frame_aggregate_ms_per_segment": (
                sum(aggregate_samples_ms) / len(aggregate_samples_ms)
                if aggregate_samples_ms else None
            ),
            "memory": {
                **memory,
                "repeat_snapshots": repeat_memory,
                "after_repeats": process_memory_mb(),
            },
        },
        "retrieval": retrieval,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=sorted(MODEL_SOURCES), required=True)
    parser.add_argument(
        "--input-mode", choices=("frame_aggregate", "native_video"),
        default="frame_aggregate",
    )
    parser.add_argument("--model-path", required=True, help="existing local model directory")
    parser.add_argument("--model-revision", default="", help="local model revision identifier")
    parser.add_argument(
        "--preprocess-version", default="",
        help="explicit version override; otherwise use the adapter's versioned local processor contract",
    )
    parser.add_argument(
        "--sampling-policy", default="",
        help="explicit version override; otherwise derive from frame-manifest or Qwen FPS/max-frames inputs",
    )
    parser.add_argument("--dataset", required=True, help="local JSON dataset")
    parser.add_argument("--output", default="local-embedding-report.json")
    parser.add_argument("--qwen-code-root", default="", help="local Qwen3-VL-Embedding source checkout")
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--threads", type=int, default=max(1, min(os.cpu_count() or 1, 8)))
    parser.add_argument("--fps", type=float, default=1.0)
    parser.add_argument("--max-frames", type=int, default=16)
    parser.add_argument("--max-length", type=int, default=8192)
    parser.add_argument(
        "--dtype", choices=("float32", "bfloat16"), default="float32",
        help="Qwen CPU weight dtype; bfloat16 lowers RAM use when CPU kernels support it",
    )
    parser.add_argument("--instruction", default=DEFAULT_QUERY_INSTRUCTION)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    report = run_benchmark(args)
    print(json.dumps({
        "model": report["model"],
        "embedding_kind": report["embedding_kind"],
        "dataset": report["dataset"],
        "performance": report["performance"],
        "retrieval": report["retrieval"]["summary"],
        "output": str(Path(args.output).expanduser().resolve()),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
