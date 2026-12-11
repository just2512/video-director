# -*- coding: utf-8 -*-
"""Tests for sanitised, status-preserving multi-project embedding report aggregation."""
from __future__ import annotations

import json

import pytest

from tools.compare_embedding_reports import ReportError, aggregate_report_entries


def _report(dataset_sha: str, ranks: list[int], hard: list[bool], model_id: str = "OFA-Sys/chinese-clip-rn50"):
    count = len(ranks)
    per_query = []
    for index, (rank, is_hard) in enumerate(zip(ranks, hard)):
        per_query.append({
            "query_id": f"Q{index + 1}",
            "query_type": "surface_texture" if index == 0 else "unclassified",
            "best_relevant_rank": rank,
            "hard_negative_top1": is_hard,
            "ndcg_at_k": {"5": 0.9 if rank == 1 else 0.6},
            "top1_score": 0.5,
            "top1_top2_margin": 0.01,
        })
    hit = {
        str(k): sum(rank <= k for rank in ranks) / count
        for k in (1, 5)
    }
    reciprocal = sum(1 / rank for rank in ranks) / count
    hard_count = sum(hard)
    return {
        "schema_version": 1,
        "embedding_kind": "frame_aggregate",
        "model": {
            "id": model_id,
            "revision": "rev-1",
            "checkpoint_sha256": "a" * 64,
            "preprocess_version": "p1",
            "sampling_policy": "three-frame-mean",
            "dtype": "float32",
            "embedding_dimension": 1024,
            "normalized": True,
        },
        "model_fingerprint": {
            "input_mode": "frame_aggregate",
            "dtype": "float32",
            "embedding_dimension": 1024,
            "normalized": True,
            "preprocess_version": "p1",
            "sampling_policy": "three-frame-mean",
            "instruction_sha256": "b" * 64,
        },
        "dataset": {
            "sha256": dataset_sha,
            "query_count": count,
            "asset_count": 4,
            "frame_count": 12,
            "segments": [],
        },
        "retrieval": {
            "summary": {
                "query_count": count,
                "asset_count": 4,
                "mrr": reciprocal,
                "hit_rate_at_k": hit,
                "ndcg_at_k": {
                    "5": sum(q["ndcg_at_k"]["5"] for q in per_query) / count
                },
                "hard_negative_top1_count": hard_count,
                "rejection_metrics": {"status": "NOT_EVALUATED"},
            },
            "per_query": per_query,
        },
    }


def _write_report(tmp_path, name, data):
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_aggregates_projects_with_macro_and_query_weighted_metrics(tmp_path):
    digest_a = "1" * 64
    digest_b = "2" * 64
    reports = [
        {
            "project_id": "pyramid",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "pyramid.json", _report(digest_a, [1, 2], [False, True])),
        },
        {
            "project_id": "changyuchun",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "changyuchun.json", _report(digest_b, [1, 1, 2, 3], [False, False, True, False])),
        },
    ]
    result = aggregate_report_entries(reports)
    aggregate = result["model_aggregates"][0]

    assert result["project_count"] == 2
    assert aggregate["project_count"] == 2
    assert aggregate["query_count"] == 6
    assert aggregate["project_macro_mean"]["mrr"] == pytest.approx((0.75 + (1 + 1 + 0.5 + 1 / 3) / 4) / 2)
    assert aggregate["query_weighted_mean"]["mrr"] == pytest.approx((0.75 * 2 + (1 + 1 + 0.5 + 1 / 3)) / 6)
    assert aggregate["cross_project_generalization_status"] == "UNKNOWN"
    assert aggregate["rejection_reliability_status"] == "MISSING"
    assert aggregate["query_type_coverage_status"] == "MISSING"
    # The fixture now supplies every inference-identity field, including
    # the actual input mode. Its aggregate is exact even though model admission,
    # rejection reliability and cross-project generalization remain unqualified.
    assert aggregate["aggregation_status"] == "EXACT_FINGERPRINT_MATCH"
    assert aggregate["fingerprint_status"] == "PASS"


def test_refuses_model_comparison_when_project_dataset_hashes_differ(tmp_path):
    reports = [
        {
            "project_id": "pyramid",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "rn50.json", _report("1" * 64, [1], [False])),
        },
        {
            "project_id": "pyramid",
            "model_label": "Gemma",
            "path": _write_report(tmp_path, "gemma.json", _report("2" * 64, [1], [False], model_id="google/embeddinggemma-2")),
        },
    ]
    with pytest.raises(ReportError, match="different dataset"):
        aggregate_report_entries(reports)


def test_rejects_summary_that_disagrees_with_per_query_ranks(tmp_path):
    data = _report("1" * 64, [1, 2], [False, True])
    data["retrieval"]["summary"]["mrr"] = 0.99
    reports = [{"project_id": "p", "model_label": "RN50", "path": _write_report(tmp_path, "bad.json", data)}]
    with pytest.raises(ReportError, match="mrr disagrees"):
        aggregate_report_entries(reports)


def test_output_does_not_copy_input_paths_query_ids_or_query_text(tmp_path):
    report_path = _write_report(tmp_path, "secret-local-report.json", _report("1" * 64, [1], [False]))
    result = aggregate_report_entries([
        {"project_id": "pyramid", "model_label": "RN50", "path": report_path}
    ])
    serialized = json.dumps(result)
    assert str(tmp_path) not in serialized
    assert "Q1" not in serialized
    assert "query_id" not in serialized
    assert "NOT_EVALUATED" in serialized
    assert result["qualification"]["model_admission_status"] == "BLOCKED"
    assert result["qualification"]["cross_project_generalization_status"] == "UNKNOWN"


def test_does_not_merge_different_weight_fingerprints_under_one_model_label(tmp_path):
    reports = [
        {
            "project_id": "p1",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "one.json", _report("1" * 64, [1], [False])),
        },
        {
            "project_id": "p2",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "two.json", _report("2" * 64, [1], [False])),
        },
    ]
    data = _report("2" * 64, [1], [False])
    data["model"]["checkpoint_sha256"] = "b" * 64
    reports[1]["path"] = _write_report(tmp_path, "two-different-model.json", data)
    result = aggregate_report_entries(reports)
    assert len(result["model_aggregates"]) == 2



@pytest.mark.parametrize(
    ("field", "different_value"),
    [
        ("revision", "rev-2"),
        ("preprocess_version", "p2"),
        ("sampling_policy", "five-frame-max"),
    ],
)
def test_does_not_merge_reports_with_different_inference_fingerprints(
    tmp_path, field, different_value
):
    first = _report("1" * 64, [1, 2], [False, True])
    second = _report("2" * 64, [1, 2], [False, True])
    second["model"][field] = different_value
    second["model_fingerprint"][field] = different_value

    result = aggregate_report_entries([
        {
            "project_id": "project-a",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "first.json", first),
        },
        {
            "project_id": "project-b",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "second.json", second),
        },
    ])

    # Known revision/preprocess/sampling changes are different inference
    # configurations and must never contribute to one aggregate metric.
    assert len(result["model_aggregates"]) == 2
    assert {
        aggregate[field]
        for aggregate in result["model_aggregates"]
    } == {first["model"][field], second["model"][field]}


@pytest.mark.parametrize(
    ("field", "different_value"),
    [
        ("dtype", "float16"),
        ("embedding_dimension", 768),
        ("normalized", False),
    ],
)
def test_does_not_merge_reports_with_different_vector_representations(
    tmp_path, field, different_value
):
    first = _report("1" * 64, [1, 2], [False, True])
    second = _report("2" * 64, [1, 2], [False, True])
    second["model"][field] = different_value
    second["model_fingerprint"][field] = different_value

    result = aggregate_report_entries([
        {
            "project_id": "project-a",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "first.json", first),
        },
        {
            "project_id": "project-b",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "second.json", second),
        },
    ])

    assert len(result["model_aggregates"]) == 2
    assert {
        aggregate[field]
        for aggregate in result["model_aggregates"]
    } == {first["model_fingerprint"][field], different_value}
    if field == "normalized":
        status_by_value = {
            aggregate["normalized"]: aggregate["fingerprint_status"]
            for aggregate in result["model_aggregates"]
        }
        assert status_by_value == {True: "PASS", False: "MISSING"}


def test_invalid_explicit_vector_dimension_is_not_masked_by_legacy_fallback(tmp_path):
    data = _report("1" * 64, [1], [False])
    data["model_fingerprint"]["embedding_dimension"] = 0
    data["model"]["embedding_dimension"] = 1024
    data["retrieval"]["summary"]["embedding_dimension"] = 1024
    reports = [{
        "project_id": "project-a",
        "model_label": "RN50",
        "path": _write_report(tmp_path, "invalid-explicit-dimension.json", data),
    }]

    with pytest.raises(ReportError, match="embedding_dimension must be a positive integer"):
        aggregate_report_entries(reports)


def test_missing_vector_representation_fields_keep_aggregate_exploratory(tmp_path):
    data = _report("1" * 64, [1], [False])
    for field in ("dtype", "embedding_dimension", "normalized"):
        data["model_fingerprint"].pop(field)
        data["model"].pop(field)
    result = aggregate_report_entries([{
        "project_id": "project-a",
        "model_label": "RN50",
        "path": _write_report(tmp_path, "missing-vector-fingerprint.json", data),
    }])
    aggregate = result["model_aggregates"][0]
    assert aggregate["fingerprint_status"] == "MISSING"
    assert aggregate["aggregation_status"] == "EXPLORATORY_ONLY"
    assert set(aggregate["missing_fingerprint_fields"]) >= {
        "dtype", "embedding_dimension", "normalized"
    }


def test_does_not_merge_reports_with_different_query_instruction_identity(tmp_path):
    first = _report("1" * 64, [1, 2], [False, True])
    second = _report("2" * 64, [1, 2], [False, True])
    second["model_fingerprint"]["instruction_sha256"] = "c" * 64

    result = aggregate_report_entries([
        {
            "project_id": "project-a",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "first-instruction.json", first),
        },
        {
            "project_id": "project-b",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "second-instruction.json", second),
        },
    ])

    assert len(result["model_aggregates"]) == 2
    assert {row["instruction_sha256"] for row in result["model_aggregates"]} == {
        "b" * 64, "c" * 64,
    }


def test_missing_query_instruction_identity_keeps_aggregate_exploratory(tmp_path):
    data = _report("1" * 64, [1], [False])
    data["model_fingerprint"].pop("instruction_sha256")
    result = aggregate_report_entries([{
        "project_id": "project-a",
        "model_label": "RN50",
        "path": _write_report(tmp_path, "missing-instruction-identity.json", data),
    }])
    aggregate = result["model_aggregates"][0]
    assert aggregate["fingerprint_status"] == "MISSING"
    assert "prompt_instruction_identity" in aggregate["missing_fingerprint_fields"]


def test_does_not_merge_different_input_modes_under_one_model_identity(tmp_path):
    frame_report = _report("1" * 64, [1, 2], [False, True])
    native_report = _report("2" * 64, [1, 2], [False, True])
    frame_report["embedding_kind"] = "frame_aggregate"
    native_report["embedding_kind"] = "native_video"

    result = aggregate_report_entries([
        {
            "project_id": "frame-project",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "frame-report.json", frame_report),
        },
        {
            "project_id": "native-project",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "native-report.json", native_report),
        },
    ])

    assert len(result["model_aggregates"]) == 2
    assert {
        tuple(aggregate["project_ids"])
        for aggregate in result["model_aggregates"]
    } == {("frame-project",), ("native-project",)}
    assert all(aggregate["project_count"] == 1 for aggregate in result["model_aggregates"])


def test_metric_coverage_exposes_when_ndcg_exists_for_only_one_project(tmp_path):
    complete = _report("1" * 64, [1, 2], [False, True])
    partial = _report("2" * 64, [1, 2], [False, True])
    partial["retrieval"]["summary"].pop("ndcg_at_k")
    for query in partial["retrieval"]["per_query"]:
        query.pop("ndcg_at_k")

    result = aggregate_report_entries([
        {
            "project_id": "pyramid",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "pyramid-report.json", partial),
        },
        {
            "project_id": "changyuchun",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "changyuchun-report.json", complete),
        },
    ])
    aggregate = result["model_aggregates"][0]
    assert aggregate["metric_coverage"]["ndcg@5"] == {
        "projects_with_metric": 1,
        "total_projects": 2,
        "queries_with_metric": 2,
        "missing_project_ids": ["pyramid"],
    }



def test_rejects_boolean_query_count_and_hard_negative_count(tmp_path):
    bad_query_count = _report("1" * 64, [1], [False])
    bad_query_count["retrieval"]["summary"]["query_count"] = True
    with pytest.raises(ReportError, match="query_count"):
        aggregate_report_entries([{
            "project_id": "p",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "bad-query-count.json", bad_query_count),
        }])

    bad_hard_count = _report("1" * 64, [1], [False])
    bad_hard_count["retrieval"]["summary"]["hard_negative_top1_count"] = True
    with pytest.raises(ReportError, match="hard-negative count must be an integer"):
        aggregate_report_entries([{
            "project_id": "p",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "bad-hard-negative-count.json", bad_hard_count),
        }])


def test_does_not_pool_cross_project_metrics_when_actual_input_mode_is_missing(tmp_path):
    first = _report("1" * 64, [1, 2], [False, True])
    # Keep dataset and all known model identity fields identical: only project
    # scope may prevent pooling when the actual input mode is unknown.
    second = _report("1" * 64, [1, 2], [False, True])
    first.pop("embedding_kind")
    second.pop("embedding_kind")
    first["model_fingerprint"].pop("input_mode")
    second["model_fingerprint"].pop("input_mode")

    result = aggregate_report_entries([
        {
            "project_id": "project-a",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "unknown-a.json", first),
        },
        {
            "project_id": "project-b",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "unknown-b.json", second),
        },
    ])

    # A missing mode is not evidence that two reports used the same encoder
    # path. Preserve each project's metrics, but never pool them together.
    assert len(result["model_aggregates"]) == 2
    assert {
        aggregate["input_mode_scope_project_id"]
        for aggregate in result["model_aggregates"]
    } == {"project-a", "project-b"}
    assert all(aggregate["input_mode"] is None for aggregate in result["model_aggregates"])
    assert all(aggregate["fingerprint_status"] == "MISSING" for aggregate in result["model_aggregates"])
    assert all(aggregate["project_count"] == 1 for aggregate in result["model_aggregates"])


def test_does_not_pool_cross_project_metrics_when_any_inference_identity_is_incomplete(tmp_path):
    first = _report("1" * 64, [1, 2], [False, True])
    second = _report("1" * 64, [1, 2], [False, True])
    for report in (first, second):
        report["model_fingerprint"].pop("normalized")
        report["model"].pop("normalized")

    result = aggregate_report_entries([
        {
            "project_id": "project-a",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "incomplete-a.json", first),
        },
        {
            "project_id": "project-b",
            "model_label": "RN50",
            "path": _write_report(tmp_path, "incomplete-b.json", second),
        },
    ])

    assert len(result["model_aggregates"]) == 2
    assert {
        aggregate["identity_scope_project_id"]
        for aggregate in result["model_aggregates"]
    } == {"project-a", "project-b"}
    assert all(aggregate["fingerprint_status"] == "MISSING" for aggregate in result["model_aggregates"])
    assert all(aggregate["aggregation_status"] == "EXPLORATORY_ONLY" for aggregate in result["model_aggregates"])
    assert all(aggregate["project_count"] == 1 for aggregate in result["model_aggregates"])
