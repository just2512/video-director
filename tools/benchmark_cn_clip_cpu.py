#!/usr/bin/env python3
"""Offline CPU benchmark for the personal-use Chinese-CLIP RN50 candidate.

Dataset JSON:
{
  "assets": [
    {"asset_id": "frame-001", "image": "frames/frame-001.jpg"}
  ],
  "queries": [
    {
      "query_id": "shot-001",
      "text": "一名男子推开木门走进昏暗房间",
      "relevant_asset_ids": ["frame-001"],
      "hard_negative_asset_ids": ["frame-002"],
      "keyword_baseline_ranked_asset_ids": ["frame-001", "frame-002"]
    }
  ]
}

Image paths are relative to the dataset file. The report omits query text and
absolute paths. Model weights must already exist locally; network connections
are blocked while loading and running inference.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import math
import os
import platform
import socket
import statistics
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Sequence

EXPECTED_RN50_SHA256 = "b196ee3ee528b70be1158ab1aafb1d2f1c801ad2d9ffb3bae31b0d305f82fc88"
MODEL_ID = "OFA-Sys/chinese-clip-rn50"
MODEL_REVISION = "b6105b749b09abbca05625f362e2c91920e9e816"
MODEL_NAME = "RN50"
CONTEXT_LENGTH = 52
IMAGE_RESOLUTION = 224
RN50_PREPROCESS_VERSION = "cnclip-rn50-rgb224-bicubic-rgb-totensor-normalize-v1"
# The verified RN50 path encodes the supplied text directly without an instruction prefix.
RN50_PROMPT_INSTRUCTION = "none"
RN50_SAMPLING_POLICY = "dataset-explicit-timestamps-all-frames-v1"

QUERY_TYPES = ("surface_texture", "action", "spatial_relation", "object_state", "other")
REQUIRED_QUERY_TYPES = ("surface_texture", "action", "spatial_relation", "object_state")


def validate_query_type(value: Any) -> str:
    """Validate one primary semantic distinction category; legacy data is unclassified."""
    if value is None:
        return "unclassified"
    if not isinstance(value, str) or value not in QUERY_TYPES:
        allowed = ", ".join(QUERY_TYPES)
        raise ValueError(f"query_type must be one of: {allowed}")
    return value


def validate_query_asset_labels(
    query: dict[str, Any],
) -> tuple[set[str], set[str]]:
    """Validate and return disjoint positive and hard-negative asset labels."""
    raw_relevant = query.get("relevant_asset_ids", [])
    raw_hard_negatives = query.get("hard_negative_asset_ids", [])
    if not isinstance(raw_relevant, list) or not isinstance(raw_hard_negatives, list):
        raise ValueError(
            "relevant_asset_ids and hard_negative_asset_ids must be arrays of non-empty strings"
        )
    if any(
        not isinstance(value, str) or not value.strip()
        for value in raw_relevant + raw_hard_negatives
    ):
        raise ValueError(
            "relevant_asset_ids and hard_negative_asset_ids must be arrays of non-empty strings"
        )
    if (
        len(raw_relevant) != len(set(raw_relevant))
        or len(raw_hard_negatives) != len(set(raw_hard_negatives))
    ):
        raise ValueError("relevant and hard-negative asset labels must not contain duplicates")
    relevant = set(raw_relevant)
    hard_negatives = set(raw_hard_negatives)
    overlap = relevant & hard_negatives
    if overlap:
        raise ValueError(
            f"query {query.get('query_id', '<unknown>')} labels assets as both relevant and hard-negative: "
            + ", ".join(sorted(overlap))
        )
    return relevant, hard_negatives


def _summarize_query_type_groups(
    rows: Sequence[dict[str, Any]],
    top_ks: Sequence[int],
) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row["query_type"], []).append(row)

    summary: dict[str, dict[str, Any]] = {}
    for query_type, items in sorted(grouped.items()):
        count = len(items)
        summary[query_type] = {
            "query_count": count,
            "hit_rate_at_k": {
                str(k): sum(
                    1 for row in items
                    if row["best_relevant_rank"] is not None
                    and row["best_relevant_rank"] <= k
                ) / count
                for k in top_ks
            },
            "hit_rate_at_k_semantics": "query_fraction_with_at_least_one_relevant_asset_in_top_k",
            "ndcg_at_k": {
                str(k): sum(row["ndcg_at_k"][str(k)] for row in items) / count
                for k in top_ks
            },
            "mrr": sum(
                1.0 / row["best_relevant_rank"]
                if row["best_relevant_rank"] else 0.0
                for row in items
            ) / count,
            "hard_negative_top1_rate": sum(
                1 for row in items if row["hard_negative_top1"]
            ) / count,
        }
    return summary


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_sampling_manifest_sha256(assets: Sequence[dict[str, Any]]) -> str:
    """Fingerprint the exact ordered asset/frame/timestamp manifest without paths."""
    manifest = [
        {
            "asset_id": str(asset["asset_id"]),
            "frames": [
                {"timestamp_ms": int(frame["timestamp_ms"])}
                for frame in asset["_resolved_frames"]
            ],
        }
        for asset in assets
    ]
    encoded = json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_model_fingerprint(
    *,
    checkpoint_sha256: str,
    preprocess_version: str,
    sampling_policy: str,
    prompt_instruction: str | None,
    dtype: str | None,
    embedding_dimension: int | None,
    normalized: bool | None,
) -> dict[str, Any]:
    """Describe only verified RN50 execution identity; never infer version IDs."""
    if embedding_dimension is not None and (
        isinstance(embedding_dimension, bool)
        or not isinstance(embedding_dimension, int)
        or embedding_dimension < 1
    ):
        raise ValueError("embedding_dimension must be a positive integer")
    if normalized is not None and not isinstance(normalized, bool):
        raise ValueError("normalized must be a boolean or None")
    values = {
        "model_revision": MODEL_REVISION,
        "weights_sha256": checkpoint_sha256,
        "input_mode": "frame_aggregate",
        "prompt_instruction": prompt_instruction.strip() or None,
        "dtype": dtype,
        "embedding_dimension": embedding_dimension,
        "normalized": normalized,
        "preprocess_version": preprocess_version.strip() or None,
        "sampling_policy": sampling_policy.strip() or None,
    }
    required = ("model_revision", "weights_sha256", "input_mode", "prompt_instruction",
                "dtype", "embedding_dimension", "normalized",
                "preprocess_version", "sampling_policy")
    missing = [field for field in required if not values[field]]
    return {
        **values,
        "missing_required_fields": missing,
        "status": "COMPLETE" if not missing else "INCOMPLETE",
    }


def normalize_vector(vector: Sequence[float]) -> list[float]:
    values = [float(value) for value in vector]
    if not values or not all(math.isfinite(value) for value in values):
        raise ValueError("embedding must contain finite numeric values")
    norm = math.sqrt(sum(value * value for value in values))
    if norm <= 1e-12:
        raise ValueError("embedding norm is zero")
    return [value / norm for value in values]


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right):
        raise ValueError("embedding dimensions do not match")
    a = normalize_vector(left)
    b = normalize_vector(right)
    return sum(x * y for x, y in zip(a, b))


def aggregate_frame_vectors(vectors: Sequence[Sequence[float]]) -> list[float]:
    """Mean-pool frame embeddings and L2-normalize the segment representation."""
    if not vectors:
        raise ValueError("a segment must contain at least one frame embedding")
    normalized = [normalize_vector(vector) for vector in vectors]
    dimensions = {len(vector) for vector in normalized}
    if len(dimensions) != 1:
        raise ValueError("frame embedding dimensions do not match")
    dimension = next(iter(dimensions))
    mean_vector = [
        sum(vector[index] for vector in normalized) / len(normalized)
        for index in range(dimension)
    ]
    return normalize_vector(mean_vector)


def tokenize_queries(
    clip_module: Any,
    texts: Sequence[str],
    *,
    context_length: int = CONTEXT_LENGTH,
) -> Any:
    """Reject over-limit narration before the official tokenizer can truncate it."""
    if context_length < 3:
        raise ValueError("context_length must leave room for CLS, content and SEP")
    tokenizer = getattr(clip_module, "_tokenizer", None)
    if tokenizer is None or not callable(getattr(tokenizer, "tokenize", None)):
        raise RuntimeError("Chinese-CLIP tokenizer API is unavailable; cannot verify text length")
    max_content_tokens = context_length - 2
    over_limit: list[str] = []
    for index, text in enumerate(texts):
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"query at index {index} has empty text")
        token_count = len(tokenizer.tokenize(text))
        if token_count > max_content_tokens:
            over_limit.append(f"index={index}:tokens={token_count}")
    if over_limit:
        raise ValueError(
            f"RN50 text limit is {max_content_tokens} content tokens; "
            "over-limit queries were rejected without truncation: "
            + ", ".join(over_limit)
            + ". Prepare traceable short-query compression or split the narration into separate retrieval intents."
        )
    return clip_module.tokenize(texts, context_length=context_length)


def _reciprocal_rank(ranked_ids: Sequence[str], relevant_ids: set[str]) -> float:
    for position, asset_id in enumerate(ranked_ids, start=1):
        if asset_id in relevant_ids:
            return 1.0 / position
    return 0.0


def _validated_relevance_grades(
    query: dict[str, Any],
    known_ids: set[str],
    relevant_ids: set[str],
) -> dict[str, int]:
    """Return 0..3 graded relevance, defaulting legacy binary labels to grade 1."""
    raw = query.get("relevance_grades")
    if raw is None:
        return {asset_id: int(asset_id in relevant_ids) for asset_id in known_ids}
    if not isinstance(raw, dict):
        raise ValueError("relevance_grades must be an object mapping asset_id to integer grade")
    grades: dict[str, int] = {asset_id: 0 for asset_id in known_ids}
    for asset_id, grade in raw.items():
        if not isinstance(asset_id, str) or asset_id not in known_ids:
            raise ValueError(f"relevance_grades references unknown asset: {asset_id!r}")
        if isinstance(grade, bool) or not isinstance(grade, int) or not 0 <= grade <= 3:
            raise ValueError("relevance_grades values must be integer grades from 0 to 3")
        grades[asset_id] = grade
    positive_grade_ids = {asset_id for asset_id, grade in grades.items() if grade > 0}
    if positive_grade_ids != relevant_ids:
        raise ValueError(
            "positive relevance_grades must exactly match relevant_asset_ids"
        )
    return grades


def _ndcg_at_k(ranked_ids: Sequence[str], grades: dict[str, int], k: int) -> float:
    def gain(grade: int, position: int) -> float:
        return ((2 ** grade) - 1) / math.log2(position + 1)

    dcg = sum(gain(grades.get(asset_id, 0), position)
              for position, asset_id in enumerate(ranked_ids[:k], start=1))
    ideal_grades = sorted(grades.values(), reverse=True)[:k]
    idcg = sum(gain(grade, position)
               for position, grade in enumerate(ideal_grades, start=1))
    return dcg / idcg if idcg > 0 else 0.0


def evaluate_retrieval(
    asset_ids: Sequence[str],
    image_vectors: Sequence[Sequence[float]],
    queries: Sequence[dict[str, Any]],
    text_vectors: Sequence[Sequence[float]],
    top_ks: Sequence[int] = (1, 5, 10),
    *,
    min_top1_score: float | None = None,
    min_margin: float | None = None,
) -> dict[str, Any]:
    """Evaluate text-to-image retrieval with positive and hard-negative labels."""
    if len(asset_ids) != len(image_vectors) or not asset_ids:
        raise ValueError("asset ids and image vectors must be non-empty and aligned")
    if min_top1_score is not None and (
        not math.isfinite(min_top1_score) or not -1.0 <= min_top1_score <= 1.0
    ):
        raise ValueError("min_top1_score must be finite and within [-1, 1]")
    if min_margin is not None and (
        not math.isfinite(min_margin) or not 0.0 <= min_margin <= 2.0
    ):
        raise ValueError("min_margin must be finite and within [0, 2]")
    if len(queries) != len(text_vectors) or not queries:
        raise ValueError("queries and text vectors must be non-empty and aligned")
    if len(set(asset_ids)) != len(asset_ids):
        raise ValueError("asset ids must be unique")

    known_ids = set(asset_ids)
    normalized_images = [normalize_vector(vector) for vector in image_vectors]
    dimensions = {len(vector) for vector in normalized_images}
    if len(dimensions) != 1:
        raise ValueError("image embedding dimensions do not match")
    dimension = next(iter(dimensions))
    if any(len(vector) != dimension for vector in text_vectors):
        raise ValueError("text and image embedding dimensions do not match")

    ks = sorted({max(1, min(int(k), len(asset_ids))) for k in top_ks})
    per_query: list[dict[str, Any]] = []
    hit_rate_hits = {k: 0 for k in ks}
    ndcg_scores = {k: [] for k in ks}
    reciprocal_ranks: list[float] = []
    hard_negative_top1 = 0
    empty_relevance = 0
    rejection_enabled = min_top1_score is not None or min_margin is not None
    rejection_counts = {"accepted": 0, "correct_accept": 0, "false_accept": 0, "false_reject": 0, "correct_reject": 0}

    for query, raw_text_vector in zip(queries, text_vectors):
        query_type = validate_query_type(query.get("query_type"))
        text_vector = normalize_vector(raw_text_vector)
        relevant, hard_negatives = validate_query_asset_labels(query)
        unknown = (relevant | hard_negatives) - known_ids
        if unknown:
            raise ValueError(
                f"query {query.get('query_id', '<unknown>')} references unknown assets: "
                + ", ".join(sorted(unknown))
            )
        relevance_grades = _validated_relevance_grades(query, known_ids, relevant)
        ranked = sorted(
            (
                (asset_id, sum(a * b for a, b in zip(text_vector, image_vector)))
                for asset_id, image_vector in zip(asset_ids, normalized_images)
            ),
            key=lambda item: (-item[1], item[0]),
        )
        ranked_ids = [item[0] for item in ranked]
        best_rank = next(
            (index for index, asset_id in enumerate(ranked_ids, start=1) if asset_id in relevant),
            None,
        )
        rr = 1.0 / best_rank if best_rank else 0.0
        reciprocal_ranks.append(rr)
        if not relevant:
            empty_relevance += 1
        for k in ks:
            if any(asset_id in relevant for asset_id in ranked_ids[:k]):
                hit_rate_hits[k] += 1
            ndcg_scores[k].append(_ndcg_at_k(ranked_ids, relevance_grades, k))
        top1_is_hard_negative = bool(ranked_ids and ranked_ids[0] in hard_negatives)
        hard_negative_top1 += int(top1_is_hard_negative)
        margin = ranked[0][1] - ranked[1][1] if len(ranked) > 1 else None
        accepted: bool | None = None
        if rejection_enabled:
            accepted = (
                (min_top1_score is None or ranked[0][1] >= min_top1_score)
                and (min_margin is None or (margin is not None and margin >= min_margin))
            )
            expected_match = bool(relevant)
            correct_top1 = bool(ranked_ids and ranked_ids[0] in relevant)
            if accepted:
                rejection_counts["accepted"] += 1
                rejection_counts["correct_accept" if correct_top1 else "false_accept"] += 1
            else:
                rejection_counts["false_reject" if expected_match else "correct_reject"] += 1

        detail = {
            "query_id": str(query.get("query_id", "")),
            "query_type": query_type,
            "top1_asset_id": ranked_ids[0] if ranked_ids else None,
            "top1_score": ranked[0][1] if ranked else None,
            "top2_asset_id": ranked_ids[1] if len(ranked_ids) > 1 else None,
            "top2_score": ranked[1][1] if len(ranked) > 1 else None,
            "top1_top2_margin": margin,
            "best_relevant_rank": best_rank,
            "hard_negative_top1": top1_is_hard_negative,
            "accepted_by_threshold": accepted,
            "top10_asset_ids": ranked_ids[:10],
            "ndcg_at_k": {str(k): ndcg_scores[k][-1] for k in ks},
            "ranking": [
                {
                    "asset_id": asset_id,
                    "score": score,
                    "relevance_grade": relevance_grades[asset_id],
                    "hard_negative": asset_id in hard_negatives,
                }
                for asset_id, score in ranked
            ],
        }
        per_query.append(detail)

    total = len(queries)
    summary: dict[str, Any] = {
        "query_count": total,
        "asset_count": len(asset_ids),
        "embedding_dimension": dimension,
        "hit_rate_at_k": {str(k): hit_rate_hits[k] / total for k in ks},
        "hit_rate_at_k_semantics": "query_fraction_with_at_least_one_relevant_asset_in_top_k",
        "ndcg_at_k": {str(k): sum(ndcg_scores[k]) / total for k in ks},
        "mrr": sum(reciprocal_ranks) / total,
        "hard_negative_top1_count": hard_negative_top1,
        "hard_negative_top1_rate": hard_negative_top1 / total,
        "queries_without_positive_labels": empty_relevance,
        "by_query_type": _summarize_query_type_groups(per_query, ks),
        "query_type_coverage": {
            "required_types": list(REQUIRED_QUERY_TYPES),
            "observed_types": sorted({
                row["query_type"] for row in per_query
                if row["query_type"] != "unclassified"
            }),
            "missing_required_types": [
                query_type for query_type in REQUIRED_QUERY_TYPES
                if not any(row["query_type"] == query_type for row in per_query)
            ],
        },
        "rejection_metrics": (
            {
                "status": "EVALUATED_EXPLORATORY_THRESHOLD",
                "min_top1_score": min_top1_score,
                "min_margin": min_margin,
                **rejection_counts,
            }
            if rejection_enabled else {"status": "NOT_EVALUATED"}
        ),
    }

    baseline_queries = []
    for query in queries:
        if "keyword_baseline_ranked_asset_ids" not in query:
            continue
        baseline_ids = query["keyword_baseline_ranked_asset_ids"]
        if (
            not isinstance(baseline_ids, list)
            or any(not isinstance(value, str) or not value for value in baseline_ids)
        ):
            raise ValueError("keyword_baseline_ranked_asset_ids must be an array of non-empty strings")
        if len(baseline_ids) != len(set(baseline_ids)):
            raise ValueError("keyword baseline rankings must not contain duplicate asset ids")
        unknown_baseline = set(baseline_ids) - known_ids
        if unknown_baseline:
            raise ValueError(
                f"query {query.get('query_id', '<unknown>')} keyword baseline references unknown assets: "
                + ", ".join(sorted(unknown_baseline))
            )
        baseline_queries.append(query)
    if baseline_queries:
        baseline_rr: list[float] = []
        baseline_hit_rate_hits = {k: 0 for k in ks}
        baseline_ndcg = {k: [] for k in ks}
        baseline_per_query: list[dict[str, Any]] = []
        for query in baseline_queries:
            ranked_ids = [str(value) for value in query["keyword_baseline_ranked_asset_ids"]]
            relevant = set(query.get("relevant_asset_ids") or [])
            hard_negatives = set(query.get("hard_negative_asset_ids") or [])
            grades = _validated_relevance_grades(query, known_ids, relevant)
            best_rank = next(
                (index for index, asset_id in enumerate(ranked_ids, start=1) if asset_id in relevant),
                None,
            )
            baseline_rr.append(1.0 / best_rank if best_rank else 0.0)
            query_ndcg: dict[str, float] = {}
            for k in ks:
                if any(value in relevant for value in ranked_ids[:k]):
                    baseline_hit_rate_hits[k] += 1
                score = _ndcg_at_k(ranked_ids, grades, k)
                baseline_ndcg[k].append(score)
                query_ndcg[str(k)] = score
            baseline_per_query.append({
                "query_type": validate_query_type(query.get("query_type")),
                "best_relevant_rank": best_rank,
                "hard_negative_top1": bool(ranked_ids and ranked_ids[0] in hard_negatives),
                "ndcg_at_k": query_ndcg,
            })
        baseline_total = len(baseline_queries)
        summary["keyword_baseline"] = {
            "query_count": baseline_total,
            "hit_rate_at_k": {str(k): baseline_hit_rate_hits[k] / baseline_total for k in ks},
            "hit_rate_at_k_semantics": "query_fraction_with_at_least_one_relevant_asset_in_top_k",
            "ndcg_at_k": {str(k): sum(baseline_ndcg[k]) / baseline_total for k in ks},
            "mrr": sum(baseline_rr) / baseline_total,
            "by_query_type": _summarize_query_type_groups(baseline_per_query, ks),
        }

    return {"summary": summary, "per_query": per_query}


def latency_summary(samples_ms: Sequence[float]) -> dict[str, float | int | None]:
    values = [float(value) for value in samples_ms]
    if not values:
        return {"count": 0, "mean_ms": None, "median_ms": None, "p95_ms": None}
    ordered = sorted(values)
    p95_index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return {
        "count": len(values),
        "mean_ms": statistics.fmean(values),
        "median_ms": statistics.median(values),
        "p95_ms": ordered[p95_index],
    }


def process_memory_mb() -> dict[str, float | None]:
    """Return current and peak resident working-set measurements."""
    if os.name == "nt":
        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        psapi = ctypes.WinDLL("psapi")
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), ctypes.c_ulong
        ]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        ok = psapi.GetProcessMemoryInfo(
            kernel32.GetCurrentProcess(),
            ctypes.byref(counters),
            counters.cb,
        )
        if not ok:
            raise OSError("GetProcessMemoryInfo failed")
        return {
            "rss_mb": counters.WorkingSetSize / (1024 * 1024),
            "peak_rss_mb": counters.PeakWorkingSetSize / (1024 * 1024),
        }

    status = Path("/proc/self/status")
    if status.is_file():
        values: dict[str, float] = {}
        for line in status.read_text(encoding="utf-8").splitlines():
            if line.startswith(("VmRSS:", "VmHWM:")):
                key, raw = line.split(":", 1)
                values[key] = float(raw.strip().split()[0]) / 1024.0
        if "VmRSS" in values:
            return {"rss_mb": values["VmRSS"], "peak_rss_mb": values.get("VmHWM")}

    try:
        import psutil  # type: ignore
        info = psutil.Process().memory_info()
        return {"rss_mb": info.rss / (1024 * 1024), "peak_rss_mb": None}
    except Exception as exc:
        raise RuntimeError("no supported process memory API is available") from exc


@contextmanager
def block_network() -> Iterable[None]:
    """Fail closed if model loading or inference attempts an outbound socket."""
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_create_connection = socket.create_connection
    original_sendto = socket.socket.sendto

    def deny(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("network access is disabled during the local benchmark")

    socket.socket.connect = deny  # type: ignore[assignment]
    socket.socket.connect_ex = deny  # type: ignore[assignment]
    socket.create_connection = deny  # type: ignore[assignment]
    socket.socket.sendto = deny  # type: ignore[assignment]
    try:
        yield
    finally:
        socket.socket.connect = original_connect  # type: ignore[assignment]
        socket.socket.connect_ex = original_connect_ex  # type: ignore[assignment]
        socket.create_connection = original_create_connection  # type: ignore[assignment]
        socket.socket.sendto = original_sendto  # type: ignore[assignment]


def load_dataset(path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    assets = payload.get("assets")
    queries = payload.get("queries")
    if not isinstance(assets, list) or not assets:
        raise ValueError("dataset.assets must be a non-empty array")
    if not isinstance(queries, list) or not queries:
        raise ValueError("dataset.queries must be a non-empty array")

    seen: set[str] = set()
    for asset in assets:
        if not isinstance(asset, dict):
            raise ValueError("each asset must be an object")
        asset_id = str(asset.get("asset_id", ""))
        if not asset_id or asset_id in seen:
            raise ValueError("each asset needs a unique non-empty asset_id")
        seen.add(asset_id)
        raw_frames = asset.get("frames")
        if raw_frames is None and isinstance(asset.get("image"), str):
            raw_frames = [{"timestamp_ms": 0, "image": asset["image"]}]
        if not isinstance(raw_frames, list) or not raw_frames:
            raise ValueError(f"asset {asset_id} needs image or a non-empty frames array")
        resolved_frames: list[dict[str, Any]] = []
        previous_timestamp = -1
        for frame in raw_frames:
            if not isinstance(frame, dict) or not isinstance(frame.get("image"), str):
                raise ValueError(f"asset {asset_id} frames need image paths")
            timestamp = frame.get("timestamp_ms", 0)
            if isinstance(timestamp, bool) or not isinstance(timestamp, int):
                raise ValueError(f"asset {asset_id} frame timestamp_ms must be an integer")
            if timestamp < 0 or timestamp <= previous_timestamp:
                raise ValueError(f"asset {asset_id} frame timestamps must be non-negative and strictly increasing")
            previous_timestamp = timestamp
            image_path = (path.parent / frame["image"]).resolve()
            if not image_path.is_file():
                raise FileNotFoundError(f"image file not found for asset {asset_id}: {image_path}")
            resolved_frames.append({"timestamp_ms": int(timestamp), "image_path": image_path})
        asset["_resolved_frames"] = resolved_frames

    query_ids: set[str] = set()
    for query in queries:
        if not isinstance(query, dict):
            raise ValueError("each query must be an object")
        query_id = str(query.get("query_id", ""))
        text = query.get("text")
        if not query_id or query_id in query_ids or not isinstance(text, str) or not text.strip():
            raise ValueError("each query needs a unique query_id and non-empty text")
        query_ids.add(query_id)
        validate_query_type(query.get("query_type"))
        relevant, hard_negatives = validate_query_asset_labels(query)
        unknown = (relevant | hard_negatives) - seen
        if unknown:
            raise ValueError(f"query {query_id} references unknown asset ids: {sorted(unknown)}")
    return assets, queries

def _batches(items: Sequence[Any], batch_size: int) -> Iterable[Sequence[Any]]:
    for start in range(0, len(items), batch_size):
        yield items[start : start + batch_size]


def _encode_batched(
    model: Any,
    tensors: Sequence[Any],
    method_name: str,
    batch_size: int,
    torch: Any,
) -> tuple[list[list[float]], list[float]]:
    vectors: list[list[float]] = []
    timings_ms: list[float] = []
    method = getattr(model, method_name)
    for batch in _batches(tensors, batch_size):
        inputs = torch.stack(list(batch))
        started = time.perf_counter()
        with torch.inference_mode():
            encoded = method(inputs.to("cpu"))
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        timings_ms.extend([elapsed_ms / len(batch)] * len(batch))
        encoded = encoded.detach().float().cpu()
        for row in encoded:
            vectors.append(normalize_vector(row.tolist()))
    return vectors, timings_ms


def run(args: argparse.Namespace) -> dict[str, Any]:
    checkpoint = Path(args.checkpoint).expanduser().resolve()
    if not checkpoint.is_file():
        raise FileNotFoundError(
            "checkpoint must already exist locally; downloads are not performed by this tool"
        )
    if checkpoint.name != "clip_cn_rn50.pt":
        raise ValueError("RN50 checkpoint filename must be clip_cn_rn50.pt")
    actual_sha256 = sha256_file(checkpoint)
    expected = args.expected_sha256.lower()
    if actual_sha256 != expected:
        raise ValueError(
            f"checkpoint SHA-256 mismatch: expected {expected}, got {actual_sha256}"
        )

    dataset_path = Path(args.dataset).expanduser().resolve()
    assets, queries = load_dataset(dataset_path)
    frame_rows = [
        {"asset_id": str(asset["asset_id"]), **frame}
        for asset in assets
        for frame in asset["_resolved_frames"]
    ]
    image_paths = [row["image_path"] for row in frame_rows]
    query_texts = [item["text"] for item in queries]

    memory: dict[str, Any] = {"before_model_load": process_memory_mb()}
    import_started = time.perf_counter()
    with block_network():
        import torch
        import cn_clip.clip as clip
        from PIL import Image
        torch.set_num_threads(args.threads)
        model, preprocess = clip.load_from_name(
            MODEL_NAME, device="cpu", download_root=str(checkpoint.parent)
        )
        model.eval()
        model_dtype = str(next(model.parameters()).dtype).replace("torch.", "")
    load_seconds = time.perf_counter() - import_started
    memory["after_model_load"] = process_memory_mb()

    preprocess_ms: list[float] = []
    image_tensors = []
    for image_path in image_paths:
        started = time.perf_counter()
        with Image.open(image_path) as image:
            tensor = preprocess(image.convert("RGB"))
        preprocess_ms.append((time.perf_counter() - started) * 1000.0)
        image_tensors.append(tensor)

    tokenize_samples_ms: list[float] = []
    token_started = time.perf_counter()
    encoded_tokens = tokenize_queries(
        clip, query_texts, context_length=CONTEXT_LENGTH
    )
    token_elapsed_ms = (time.perf_counter() - token_started) * 1000.0
    tokenize_samples_ms = [token_elapsed_ms / len(query_texts)] * len(query_texts)
    token_tensors = [encoded_tokens[index] for index in range(len(query_texts))]

    with block_network():
        with torch.inference_mode():
            warm_started = time.perf_counter()
            model.encode_image(torch.stack(image_tensors[:1]).to("cpu"))
            model.encode_text(token_tensors[0].unsqueeze(0).to("cpu"))
            warmup_seconds = time.perf_counter() - warm_started

    memory["after_preprocess_and_warmup"] = process_memory_mb()
    frame_vectors: list[list[float]] = []
    text_vectors: list[list[float]] = []
    image_encode_samples: list[float] = []
    text_encode_samples: list[float] = []
    aggregate_samples: list[float] = []
    memory["repeat_snapshots"] = []

    for repeat_index in range(args.repeats):
        with block_network():
            current_frames, frame_times = _encode_batched(
                model, image_tensors, "encode_image", args.batch_size, torch
            )
            current_texts, text_times = _encode_batched(
                model, token_tensors, "encode_text", args.batch_size, torch
            )
        frame_vectors, text_vectors = current_frames, current_texts
        image_encode_samples.extend(frame_times)
        text_encode_samples.extend(text_times)
        memory["repeat_snapshots"].append(
            {"repeat": repeat_index + 1, **process_memory_mb()}
        )

    aggregate_started = time.perf_counter()
    frame_offset = 0
    segment_vectors: list[list[float]] = []
    segment_manifest: list[dict[str, Any]] = []
    for asset in assets:
        resolved_frames = asset["_resolved_frames"]
        segment_frame_vectors = frame_vectors[frame_offset:frame_offset + len(resolved_frames)]
        frame_offset += len(resolved_frames)
        segment_vectors.append(aggregate_frame_vectors(segment_frame_vectors))
        segment_manifest.append({
            "asset_id": str(asset["asset_id"]),
            "frame_count": len(resolved_frames),
            "timestamps_ms": [frame["timestamp_ms"] for frame in resolved_frames],
        })
    aggregate_seconds = time.perf_counter() - aggregate_started

    asset_ids = [str(item["asset_id"]) for item in assets]
    retrieval = evaluate_retrieval(
        asset_ids, segment_vectors, queries, text_vectors, top_ks=(1, 5, 10),
        min_top1_score=args.min_top1_score, min_margin=args.min_margin,
    )
    report = {
        "schema_version": 1,
        "model_fingerprint": build_model_fingerprint(
            checkpoint_sha256=actual_sha256,
            preprocess_version=(getattr(args, "preprocess_version", "") or RN50_PREPROCESS_VERSION),
            sampling_policy=(getattr(args, "sampling_policy", "") or RN50_SAMPLING_POLICY),
            prompt_instruction=RN50_PROMPT_INSTRUCTION,
            dtype=model_dtype,
            embedding_dimension=retrieval["summary"].get("embedding_dimension"),
            normalized=True,
        ),
        "model": {
            "id": MODEL_ID,
            "revision": MODEL_REVISION,
            "architecture": MODEL_NAME,
            "parameter_count": 77_000_000,
            "image_resolution": IMAGE_RESOLUTION,
            "context_length": CONTEXT_LENGTH,
            "checkpoint_file": checkpoint.name,
            "checkpoint_size_bytes": checkpoint.stat().st_size,
            "checkpoint_sha256": actual_sha256,
            "weights_downloaded_by_tool": False,
        },
        "runtime": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "cpu_model": platform.processor() or None,
            "logical_cpu_count": os.cpu_count(),
            "torch": torch.__version__,
            "device": "cpu",
            "torch_threads": args.threads,
            "batch_size": args.batch_size,
            "repeats": args.repeats,
            "python_socket_connections_blocked_during_model_load_and_inference": True,
        },
        "dataset": {
            "sha256": sha256_file(dataset_path),
            "sampling_manifest_sha256": build_sampling_manifest_sha256(assets),
            "segment_count": len(assets),
            "frame_count": len(frame_rows),
            "query_count": len(queries),
            "image_paths_and_query_text_omitted": True,
            "segments": segment_manifest,
        },
        "performance": {
            "model_load_seconds_including_imports": load_seconds,
            "warmup_seconds": warmup_seconds,
            "image_preprocess_ms_per_frame": latency_summary(preprocess_ms),
            "text_tokenize_ms_per_query": latency_summary(tokenize_samples_ms),
            "image_encode_ms_per_frame": latency_summary(image_encode_samples),
            "text_encode_ms_per_query": latency_summary(text_encode_samples),
            "frame_aggregate_policy": "mean_then_l2_normalize",
            "frame_aggregate_ms_per_segment_total": aggregate_seconds * 1000.0,
            "frame_aggregate_ms_per_segment": aggregate_seconds * 1000.0 / len(assets),
            "frames_per_second": (
                len(frame_rows) * args.repeats / (sum(image_encode_samples) / 1000.0)
                if sum(image_encode_samples) > 0 else None
            ),
            "queries_per_second": (
                len(queries) * args.repeats / (sum(text_encode_samples) / 1000.0)
                if sum(text_encode_samples) > 0 else None
            ),
            "memory": memory,
        },
        "retrieval": retrieval,
    }
    output_path = Path(args.output).expanduser().resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return report

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", required=True, help="local clip_cn_rn50.pt path")
    parser.add_argument("--dataset", required=True, help="local JSON dataset path")
    parser.add_argument("--output", default="cn-clip-rn50-cpu-report.json")
    parser.add_argument("--expected-sha256", default=EXPECTED_RN50_SHA256)
    parser.add_argument(
        "--preprocess-version", default=RN50_PREPROCESS_VERSION,
        help="verified Chinese-CLIP RN50 image-transform recipe identifier",
    )
    parser.add_argument(
        "--sampling-policy", default=RN50_SAMPLING_POLICY,
        help="all dataset-provided frames are consumed in strict timestamp order",
    )
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--threads", type=int, default=max(1, min(os.cpu_count() or 1, 8)))
    parser.add_argument("--min-top1-score", type=float, default=None)
    parser.add_argument("--min-margin", type=float, default=None)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.batch_size < 1 or args.repeats < 1 or args.threads < 1:
        raise SystemExit("batch-size, repeats and threads must be positive integers")
    report = run(args)
    print(json.dumps({
        "model": report["model"],
        "dataset": report["dataset"],
        "performance": report["performance"],
        "retrieval": report["retrieval"]["summary"],
        "output": str(Path(args.output).expanduser().resolve()),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
