# -*- coding: utf-8 -*-
"""Regression tests for actual input-mode identity in aggregated reports."""
from __future__ import annotations

import json

from tools.compare_embedding_reports import aggregate_report_entries


def _report(dataset_sha256: str, embedding_kind: str) -> dict:
    return {
        "schema_version": 1,
        "model": {
            "id": "Qwen/Qwen3-VL-Embedding-2B",
            "revision": "rev-1",
            "checkpoint_sha256": "a" * 64,
            "preprocess_version": "preprocess-v1",
            "sampling_policy": "three-frame-mean",
            # This is the model's capability set, not the mode used below.
            "input_modes": ["frame_aggregate", "native_video"],
        },
        "embedding_kind": embedding_kind,
        "model_fingerprint": {
            "input_mode": embedding_kind,
            "dtype": "float32",
            "embedding_dimension": 1024,
            "normalized": True,
            "preprocess_version": "preprocess-v1",
            "sampling_policy": "three-frame-mean",
            "instruction_sha256": "b" * 64,
        },
        "dataset": {
            "sha256": dataset_sha256,
            "query_count": 1,
            "segments": [],
        },
        "retrieval": {
            "summary": {"query_count": 1},
            "per_query": [
                {
                    "query_id": "q1",
                    "best_relevant_rank": 1,
                    "hard_negative_top1": False,
                }
            ],
        },
    }


def _write_report(tmp_path, name: str, report: dict) -> str:
    path = tmp_path / name
    path.write_text(json.dumps(report), encoding="utf-8")
    return str(path)


def test_actual_embedding_kind_overrides_multi_mode_model_capabilities(tmp_path):
    reports = [
        {
            "project_id": "frame-project",
            "model_label": "Qwen3-VL",
            "path": _write_report(
                tmp_path,
                "frame-report.json",
                _report("1" * 64, "frame_aggregate"),
            ),
        },
        {
            "project_id": "native-project",
            "model_label": "Qwen3-VL",
            "path": _write_report(
                tmp_path,
                "native-report.json",
                _report("2" * 64, "native_video"),
            ),
        },
    ]

    result = aggregate_report_entries(reports)
    aggregates = result["model_aggregates"]

    assert len(aggregates) == 2
    assert {
        tuple(aggregate["project_ids"])
        for aggregate in aggregates
    } == {("frame-project",), ("native-project",)}
    assert all(aggregate["project_count"] == 1 for aggregate in aggregates)
    assert all(aggregate["fingerprint_status"] == "PASS" for aggregate in aggregates)
