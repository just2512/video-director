#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Aggregate local Asset Intelligence benchmark reports without upgrading gates.

The output is an evidence summary only. It never declares model admission,
reliable rejection, or cross-project generalization as PASS.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any


REQUIRED_QUERY_TYPES = (
    "surface_texture",
    "action",
    "spatial_relation",
    "object_state",
)
DEFAULT_K = (1, 5, 10)


class ReportError(ValueError):
    """Input reports are inconsistent or do not meet the report contract."""


def _finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ReportError(f"{field} must be numeric")
    value = float(value)
    if not math.isfinite(value):
        raise ReportError(f"{field} must be finite")
    return value


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReportError(f"{field} must be a non-empty string")
    return value.strip()


def _model_identity(report: dict[str, Any], model_label: str, project_id: str) -> dict[str, Any]:
    model = report.get("model") or {}
    fingerprint = report.get("model_fingerprint") or {}
    if not isinstance(fingerprint, dict):
        raise ReportError(f"{project_id}/{model_label}: model_fingerprint must be an object")
    retrieval_summary = (report.get("retrieval") or {}).get("summary") or {}
    model_id = model.get("id") or model.get("model_id") or fingerprint.get("model_id")
    weights_sha256 = (
        fingerprint.get("weights_sha256")
        or fingerprint.get("weights_or_directory_sha256")
        or model.get("checkpoint_sha256")
        or model.get("local_model_directory_sha256")
        or model.get("weights_sha256")
    )
    revision = fingerprint.get("model_revision") or model.get("revision") or model.get("model_revision")
    preprocess_version = (
        fingerprint.get("preprocess_version")
        or model.get("preprocess_version")
        or report.get("preprocess_version")
    )
    sampling_policy = (
        fingerprint.get("sampling_policy")
        or model.get("sampling_policy")
        or report.get("sampling_policy")
    )
    dtype = fingerprint["dtype"] if "dtype" in fingerprint else model.get("dtype")
    if "embedding_dimension" in fingerprint:
        embedding_dimension = fingerprint["embedding_dimension"]
    elif "embedding_dimension" in model:
        embedding_dimension = model["embedding_dimension"]
    else:
        embedding_dimension = retrieval_summary.get("embedding_dimension")
    normalized = (
        fingerprint.get("normalized")
        if "normalized" in fingerprint else model.get("normalized")
    )
    prompt_instruction = (
        fingerprint.get("prompt_instruction") or model.get("prompt_instruction")
    )
    instruction_sha256 = (
        fingerprint.get("instruction_sha256") or model.get("instruction_sha256")
    )

    # Model input_modes lists supported capabilities, not the mode used by
    # this report. Only report-level or fingerprint/observed dataset evidence
    # can identify the actual inference mode.
    if report.get("embedding_kind") or fingerprint.get("input_mode"):
        input_mode = str(report.get("embedding_kind") or fingerprint.get("input_mode"))
    else:
        assets = (report.get("dataset") or {}).get("assets") or (report.get("dataset") or {}).get("segments") or []
        kinds = {
            str(asset.get("kind"))
            for asset in assets
            if isinstance(asset, dict) and asset.get("kind")
        }
        if kinds:
            input_mode = ",".join(sorted(kinds))
        elif any(isinstance(asset, dict) and asset.get("frames") for asset in assets):
            input_mode = "frame_aggregate"
        else:
            input_mode = None

    missing = []
    for name, value in (
        ("model_id", model_id),
        ("weights_sha256", weights_sha256),
        ("revision", revision),
        ("preprocess_version", preprocess_version),
        ("sampling_policy", sampling_policy),
        ("input_mode", input_mode),
        ("dtype", dtype),
        ("embedding_dimension", embedding_dimension),
        ("normalized", normalized),
    ):
        if value in (None, "") or (name == "normalized" and value is not True):
            missing.append(name)
    if not (
        (isinstance(prompt_instruction, str) and bool(prompt_instruction.strip()))
        or (isinstance(instruction_sha256, str) and bool(instruction_sha256.strip()))
    ):
        missing.append("prompt_instruction_identity")

    if weights_sha256 is not None and (
        not isinstance(weights_sha256, str)
        or not re.fullmatch(r"[0-9a-fA-F]{64}", weights_sha256)
    ):
        raise ReportError(f"{model_label}: weights/model-directory SHA-256 is malformed")
    for field_name, value in (
        ("model_id", model_id),
        ("revision", revision),
        ("preprocess_version", preprocess_version),
        ("sampling_policy", sampling_policy),
        ("dtype", dtype),
        ("prompt_instruction", prompt_instruction),
    ):
        if value is not None and not isinstance(value, str):
            raise ReportError(f"{model_label}: {field_name} must be a string when present")
    if embedding_dimension is not None and (
        isinstance(embedding_dimension, bool)
        or not isinstance(embedding_dimension, int)
        or embedding_dimension < 1
    ):
        raise ReportError(f"{model_label}: embedding_dimension must be a positive integer")
    if normalized is not None and not isinstance(normalized, bool):
        raise ReportError(f"{model_label}: normalized must be boolean when present")
    if instruction_sha256 is not None and (
        not isinstance(instruction_sha256, str)
        or not re.fullmatch(r"[0-9a-fA-F]{64}", instruction_sha256)
    ):
        raise ReportError(f"{model_label}: instruction_sha256 must be a SHA-256 digest")

    # Every known field that changes the vector space or query transform is
    # part of the grouping key. Missing fields stay explicit and never become
    # proof that two reports used the same inference configuration.
    known_identity = {
        "model_label": model_label,
        "model_id": model_id,
        "weights_sha256": weights_sha256,
        "input_mode": input_mode,
        "input_mode_scope_project_id": project_id if input_mode is None else None,
        # Any incomplete inference identity is project-scoped: missing fields
        # cannot prove two projects used the same vector space.
        "identity_scope_project_id": project_id if missing else None,
        "revision": revision,
        "preprocess_version": preprocess_version,
        "sampling_policy": sampling_policy,
        "dtype": dtype,
        "embedding_dimension": embedding_dimension,
        "normalized": normalized,
        "prompt_instruction": prompt_instruction,
        "instruction_sha256": instruction_sha256,
    }
    identity_key = hashlib.sha256(
        json.dumps(known_identity, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return {
        **known_identity,
        "identity_key": identity_key,
        "fingerprint_status": "PASS" if not missing else "MISSING",
        "missing_fingerprint_fields": missing,
    }


def _parse_report(report: dict[str, Any], project_id: str, model_label: str) -> dict[str, Any]:
    if not isinstance(report, dict):
        raise ReportError(f"{project_id}/{model_label}: report root must be an object")
    dataset = report.get("dataset") or {}
    dataset_sha = _required_text(dataset.get("sha256"), f"{project_id}/{model_label}: dataset.sha256")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", dataset_sha):
        raise ReportError(f"{project_id}/{model_label}: dataset.sha256 must be a SHA-256 digest")

    retrieval = report.get("retrieval") or {}
    summary = retrieval.get("summary") or {}
    per_query = retrieval.get("per_query")
    if not isinstance(per_query, list) or not per_query:
        raise ReportError(f"{project_id}/{model_label}: retrieval.per_query must be a non-empty array")

    query_count_value = summary.get("query_count", dataset.get("query_count", len(per_query)))
    if isinstance(query_count_value, bool) or not isinstance(query_count_value, int) or query_count_value < 1:
        raise ReportError(f"{project_id}/{model_label}: query_count must be a positive integer")
    query_count = query_count_value
    if query_count != len(per_query):
        raise ReportError(
            f"{project_id}/{model_label}: query_count={query_count} does not match per_query length={len(per_query)}"
        )

    ranks: list[int | None] = []
    reciprocal_ranks: list[float] = []
    hard_negative_flags: list[bool] = []
    query_types: Counter[str] = Counter()
    per_query_ndcg: dict[str, list[float]] = defaultdict(list)

    for index, item in enumerate(per_query):
        if not isinstance(item, dict):
            raise ReportError(f"{project_id}/{model_label}: per_query[{index}] must be an object")
        rank = item.get("best_relevant_rank")
        if rank is None:
            normalized_rank = None
            reciprocal_ranks.append(0.0)
        else:
            if isinstance(rank, bool) or not isinstance(rank, int) or rank < 1:
                raise ReportError(f"{project_id}/{model_label}: per_query[{index}].best_relevant_rank is invalid")
            normalized_rank = rank
            reciprocal_ranks.append(1.0 / rank)
        ranks.append(normalized_rank)

        flag = item.get("hard_negative_top1")
        if not isinstance(flag, bool):
            raise ReportError(f"{project_id}/{model_label}: per_query[{index}].hard_negative_top1 must be boolean")
        hard_negative_flags.append(flag)

        query_type = item.get("query_type") or "unclassified"
        if not isinstance(query_type, str) or not query_type.strip():
            query_type = "unclassified"
        query_types[query_type.strip()] += 1

        ndcg_values = item.get("ndcg_at_k") or {}
        if isinstance(ndcg_values, dict):
            for key, value in ndcg_values.items():
                per_query_ndcg[str(key)].append(_finite_number(value, f"per_query[{index}].ndcg_at_k[{key}]"))

    mrr = sum(reciprocal_ranks) / query_count
    reported_mrr = summary.get("mrr")
    if reported_mrr is not None and not math.isclose(
        mrr, _finite_number(reported_mrr, f"{project_id}/{model_label}: summary.mrr"), rel_tol=0, abs_tol=1e-5
    ):
        raise ReportError(f"{project_id}/{model_label}: summary.mrr disagrees with per-query ranks")

    hit_rate: dict[str, float] = {}
    reported_hit = summary.get("hit_rate_at_k") or {}
    keys = sorted({str(k) for k in reported_hit} | {str(k) for k in per_query_ndcg}, key=lambda x: int(x))
    if not keys:
        keys = [str(k) for k in DEFAULT_K]
    for key in keys:
        k = int(key)
        computed = sum(rank is not None and rank <= k for rank in ranks) / query_count
        if key in reported_hit:
            supplied = _finite_number(reported_hit[key], f"{project_id}/{model_label}: hit_rate_at_k[{key}]")
            if not math.isclose(computed, supplied, rel_tol=0, abs_tol=1e-5):
                raise ReportError(f"{project_id}/{model_label}: HitRate@{key} disagrees with per-query ranks")
        hit_rate[key] = computed

    ndcg: dict[str, float] = {}
    reported_ndcg = summary.get("ndcg_at_k") or {}
    for key, values in per_query_ndcg.items():
        ndcg[key] = sum(values) / len(values)
        if key in reported_ndcg:
            supplied = _finite_number(reported_ndcg[key], f"{project_id}/{model_label}: ndcg_at_k[{key}]")
            if not math.isclose(ndcg[key], supplied, rel_tol=0, abs_tol=1e-5):
                raise ReportError(f"{project_id}/{model_label}: nDCG@{key} disagrees with per-query values")
    for key, value in reported_ndcg.items():
        ndcg.setdefault(str(key), _finite_number(value, f"{project_id}/{model_label}: ndcg_at_k[{key}]"))

    hard_negative_count = sum(hard_negative_flags)
    reported_hard_count = summary.get("hard_negative_top1_count")
    if reported_hard_count is not None:
        if isinstance(reported_hard_count, bool) or not isinstance(reported_hard_count, int):
            raise ReportError(f"{project_id}/{model_label}: hard-negative count must be an integer")
        if reported_hard_count != hard_negative_count:
            raise ReportError(f"{project_id}/{model_label}: hard-negative count disagrees with per-query labels")

    missing_query_types = sorted(set(REQUIRED_QUERY_TYPES) - set(query_types))
    rejection = summary.get("rejection_metrics") or {}
    rejection_status = str(rejection.get("status") or "MISSING").upper()

    assets = dataset.get("assets") or dataset.get("segments") or []
    frame_count = dataset.get("frame_count")
    if frame_count is None and assets:
        frame_count = sum(
            int(asset.get("frame_count", len(asset.get("frames") or [])))
            for asset in assets if isinstance(asset, dict)
        )

    return {
        "project_id": project_id,
        "model_label": model_label,
        "dataset_sha256": dataset_sha,
        "query_count": query_count,
        "asset_count": summary.get("asset_count", dataset.get("asset_count", len(assets) or None)),
        "frame_count": frame_count,
        "model": _model_identity(report, model_label, project_id),
        "metrics": {
            "mrr": mrr,
            "hit_rate_at_k": hit_rate,
            "ndcg_at_k": ndcg,
            "hard_negative_top1_count": hard_negative_count,
            "hard_negative_top1_rate": hard_negative_count / query_count,
        },
        "query_type_counts": dict(sorted(query_types.items())),
        "missing_required_query_types": missing_query_types,
        "query_type_coverage_status": "PASS" if not missing_query_types else "MISSING",
        "rejection_metrics_status": rejection_status,
        "rejection_reliability_status": (
            "MISSING" if rejection_status in {"NOT_EVALUATED", "MISSING"} else "UNKNOWN"
        ),
    }


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _aggregate_model(rows: list[dict[str, Any]]) -> dict[str, Any]:
    query_total = sum(row["query_count"] for row in rows)
    metric_names = {"mrr"}
    metric_names.update(
        f"hit@{key}" for row in rows for key in row["metrics"]["hit_rate_at_k"]
    )
    metric_names.update(
        f"ndcg@{key}" for row in rows for key in row["metrics"]["ndcg_at_k"]
    )

    macro: dict[str, float | None] = {}
    weighted: dict[str, float | None] = {}
    metric_coverage: dict[str, dict[str, Any]] = {}
    for metric in sorted(metric_names):
        values: list[tuple[float, int, str]] = []
        for row in rows:
            if metric == "mrr":
                value = row["metrics"]["mrr"]
            elif metric.startswith("ndcg@"):
                value = row["metrics"]["ndcg_at_k"].get(metric.split("@", 1)[1])
            elif metric.startswith("hit@"):
                value = row["metrics"]["hit_rate_at_k"].get(metric.split("@", 1)[1])
            else:
                raise ReportError(f"unsupported aggregate metric: {metric}")
            if value is not None:
                values.append((float(value), row["query_count"], row["project_id"]))
        macro[metric] = _mean([value for value, _, _ in values])
        denominator = sum(count for _, count, _ in values)
        weighted[metric] = (
            sum(value * count for value, count, _ in values) / denominator
            if denominator else None
        )
        included_projects = {project_id for _, _, project_id in values}
        metric_coverage[metric] = {
            "projects_with_metric": len(included_projects),
            "total_projects": len(rows),
            "queries_with_metric": denominator,
            "missing_project_ids": sorted(
                row["project_id"] for row in rows if row["project_id"] not in included_projects
            ),
        }

    hard_negative_count = sum(row["metrics"]["hard_negative_top1_count"] for row in rows)
    all_types = Counter()
    for row in rows:
        all_types.update(row["query_type_counts"])

    missing_types = sorted(set(REQUIRED_QUERY_TYPES) - set(all_types))
    rejection_statuses = sorted({row["rejection_metrics_status"] for row in rows})
    fingerprint_missing = sorted({
        field for row in rows for field in row["model"]["missing_fingerprint_fields"]
    })

    return {
        "model_label": rows[0]["model_label"],
        "model_id": rows[0]["model"]["model_id"],
        "input_mode": rows[0]["model"]["input_mode"],
        "input_mode_scope_project_id": rows[0]["model"]["input_mode_scope_project_id"],
        "identity_scope_project_id": rows[0]["model"]["identity_scope_project_id"],
        "weights_sha256": rows[0]["model"]["weights_sha256"],
        "revision": rows[0]["model"]["revision"],
        "preprocess_version": rows[0]["model"]["preprocess_version"],
        "sampling_policy": rows[0]["model"]["sampling_policy"],
        "dtype": rows[0]["model"]["dtype"],
        "embedding_dimension": rows[0]["model"]["embedding_dimension"],
        "normalized": rows[0]["model"]["normalized"],
        "prompt_instruction": rows[0]["model"]["prompt_instruction"],
        "instruction_sha256": rows[0]["model"]["instruction_sha256"],
        "known_identity_key": rows[0]["model"]["identity_key"],
        "fingerprint_status": "PASS" if not fingerprint_missing else "MISSING",
        "aggregation_status": (
            "EXACT_FINGERPRINT_MATCH" if not fingerprint_missing else "EXPLORATORY_ONLY"
        ),
        "aggregation_basis": (
            "model label + model ID + weight SHA-256 + actual input mode + revision + "
            "preprocess/sampling + dtype + vector dimension + normalization + instruction identity; "
            "any incomplete inference identity is project-isolated and listed above"
        ),
        "missing_fingerprint_fields": fingerprint_missing,
        "project_count": len(rows),
        "query_count": query_total,
        "project_ids": sorted(row["project_id"] for row in rows),
        "project_macro_mean": macro,
        "query_weighted_mean": weighted,
        "metric_coverage": metric_coverage,
        "hard_negative_top1_count": hard_negative_count,
        "hard_negative_top1_rate": hard_negative_count / query_total if query_total else None,
        "query_type_counts": dict(sorted(all_types.items())),
        "missing_required_query_types": missing_types,
        "query_type_coverage_status": "PASS" if not missing_types else "MISSING",
        "source_rejection_metrics_statuses": rejection_statuses,
        "rejection_reliability_status": (
            "MISSING" if all(status in {"NOT_EVALUATED", "MISSING"} for status in rejection_statuses) else "UNKNOWN"
        ),
        # This report is descriptive, not a model qualification gate.
        "cross_project_generalization_status": "UNKNOWN",
    }


def aggregate_report_entries(entries: list[dict[str, Any]]) -> dict[str, Any]:
    if not entries:
        raise ReportError("manifest must contain at least one report entry")

    parsed: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for entry in entries:
        project_id = _required_text(entry.get("project_id"), "manifest project_id")
        model_label = _required_text(entry.get("model_label"), "manifest model_label")
        path = _required_text(entry.get("path"), f"{project_id}/{model_label}: manifest path")
        pair = (project_id, model_label)
        if pair in seen_pairs:
            raise ReportError(f"duplicate manifest entry: {project_id}/{model_label}")
        seen_pairs.add(pair)
        try:
            report = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ReportError(f"cannot read report for {project_id}/{model_label}: {exc}") from exc
        parsed.append(_parse_report(report, project_id, model_label))

    # A model comparison within one project is valid only when every model used
    # exactly the same labelled dataset.
    project_datasets: dict[str, set[str]] = defaultdict(set)
    for row in parsed:
        project_datasets[row["project_id"]].add(row["dataset_sha256"])
    mismatched = {project: values for project, values in project_datasets.items() if len(values) != 1}
    if mismatched:
        raise ReportError("model reports within a project use different dataset SHA-256 values")

    # Never combine the same human-facing model label if its known weights change.
    by_model_identity: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in parsed:
        by_model_identity[row["model"]["identity_key"]].append(row)

    project_results = []
    for project_id in sorted(project_datasets):
        rows = sorted(
            (row for row in parsed if row["project_id"] == project_id),
            key=lambda item: item["model_label"],
        )
        project_results.append({
            "project_id": project_id,
            "dataset_sha256": next(iter(project_datasets[project_id])),
            "query_count": rows[0]["query_count"],
            "asset_count": rows[0]["asset_count"],
            "frame_count": rows[0]["frame_count"],
            "models": [
                {
                    "model_label": row["model_label"],
                    "model_id": row["model"]["model_id"],
                    "input_mode": row["model"]["input_mode"],
                    "weights_sha256": row["model"]["weights_sha256"],
                    "revision": row["model"]["revision"],
                    "fingerprint_status": row["model"]["fingerprint_status"],
                    "missing_fingerprint_fields": row["model"]["missing_fingerprint_fields"],
                    "metrics": row["metrics"],
                    "query_type_counts": row["query_type_counts"],
                    "missing_required_query_types": row["missing_required_query_types"],
                    "query_type_coverage_status": row["query_type_coverage_status"],
                    "rejection_metrics_status": row["rejection_metrics_status"],
                    "rejection_reliability_status": row["rejection_reliability_status"],
                }
                for row in rows
            ],
        })

    model_aggregates = [
        _aggregate_model(sorted(rows, key=lambda item: item["project_id"]))
        for _, rows in sorted(by_model_identity.items())
    ]
    return {
        "schema_version": 1,
        "report_count": len(parsed),
        "project_count": len(project_results),
        "projects": project_results,
        "model_aggregates": model_aggregates,
        "qualification": {
            "model_admission_status": "BLOCKED",
            "rejection_reliability_status": (
                "MISSING"
                if all(row["rejection_metrics_status"] in {"NOT_EVALUATED", "MISSING"} for row in parsed)
                else "UNKNOWN"
            ),
            "cross_project_generalization_status": "UNKNOWN",
            "query_type_coverage_status": (
                "PASS" if all(not row["missing_required_query_types"] for row in parsed) else "MISSING"
            ),
            "note": (
                "Evidence aggregation only. This tool never upgrades model admission, "
                "rejection reliability, or cross-project generalization to PASS."
            ),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, help="Local JSON manifest containing project_id/model_label/path entries")
    parser.add_argument("--output", required=True, help="Output JSON path; no source report paths or query text are copied")
    args = parser.parse_args(argv)

    try:
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or not isinstance(manifest.get("reports"), list):
            raise ReportError("manifest must be an object with a reports array")
        result = aggregate_report_entries(manifest["reports"])
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (OSError, json.JSONDecodeError, ReportError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    print(
        f"REPORT_AGGREGATION=COMPLETE projects={result['project_count']} "
        f"reports={result['report_count']} output={output}"
    )
    qualification = result["qualification"]
    print(
        "QUALIFICATION "
        f"model_admission={qualification['model_admission_status']} "
        f"rejection={qualification['rejection_reliability_status']} "
        f"generalization={qualification['cross_project_generalization_status']} "
        f"query_types={qualification['query_type_coverage_status']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
