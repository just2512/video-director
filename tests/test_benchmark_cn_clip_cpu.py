from __future__ import annotations

import pytest

from tools.benchmark_cn_clip_cpu import (
    cosine_similarity,
    evaluate_retrieval,
    latency_summary,
    normalize_vector,
)


def test_normalize_and_cosine_similarity_are_finite_and_dimension_safe():
    assert normalize_vector([3.0, 4.0]) == pytest.approx([0.6, 0.8])
    assert cosine_similarity([1.0, 0.0], [0.5, 0.5]) == pytest.approx(2 ** -0.5)
    with pytest.raises(ValueError, match="dimensions"):
        cosine_similarity([1.0, 0.0], [1.0])


def test_zero_or_non_finite_embedding_is_rejected():
    with pytest.raises(ValueError, match="zero"):
        normalize_vector([0.0, 0.0])
    with pytest.raises(ValueError, match="finite"):
        normalize_vector([1.0, float("nan")])


def test_retrieval_reports_rank_margin_hard_negatives_and_keyword_baseline():
    result = evaluate_retrieval(
        asset_ids=["a", "b", "c"],
        image_vectors=[[1.0, 0.0], [0.0, 1.0], [-1.0, 0.0]],
        queries=[{
            "query_id": "q1",
            "relevant_asset_ids": ["a"],
            "hard_negative_asset_ids": ["b"],
            "keyword_baseline_ranked_asset_ids": ["b", "a", "c"],
        }],
        text_vectors=[[0.9, 0.1]],
        top_ks=(1, 2, 5),
    )
    summary = result["summary"]
    query = result["per_query"][0]
    assert summary["recall_at_k"] == {"1": 1.0, "2": 1.0, "3": 1.0}
    assert summary["mrr"] == 1.0
    assert summary["hard_negative_top1_count"] == 0
    assert query["top1_asset_id"] == "a"
    assert query["best_relevant_rank"] == 1
    assert query["top1_top2_margin"] > 0
    assert summary["keyword_baseline"]["recall_at_k"]["1"] == 0.0
    assert summary["keyword_baseline"]["mrr"] == 0.5


def test_empty_positive_labels_are_reported_and_hard_negative_hit_is_counted():
    result = evaluate_retrieval(
        asset_ids=["a", "b"],
        image_vectors=[[1.0, 0.0], [0.0, 1.0]],
        queries=[{
            "query_id": "q-empty",
            "relevant_asset_ids": [],
            "hard_negative_asset_ids": ["a"],
        }],
        text_vectors=[[1.0, 0.0]],
    )
    assert result["summary"]["queries_without_positive_labels"] == 1
    assert result["summary"]["mrr"] == 0.0
    assert result["summary"]["hard_negative_top1_count"] == 1


def test_retrieval_rejects_vector_dimension_mismatch_and_unknown_labels():
    with pytest.raises(ValueError, match="dimensions"):
        evaluate_retrieval(
            ["a"], [[1.0, 0.0]], [{"query_id": "q"}], [[1.0, 0.0, 0.0]]
        )
    with pytest.raises(ValueError, match="unknown assets"):
        evaluate_retrieval(
            ["a"], [[1.0, 0.0]],
            [{"query_id": "q", "relevant_asset_ids": ["missing"]}],
            [[1.0, 0.0]],
        )


def test_latency_summary_uses_per_sample_percentile():
    result = latency_summary([1.0, 2.0, 3.0, 4.0, 100.0])
    assert result["count"] == 5
    assert result["mean_ms"] == pytest.approx(22.0)
    assert result["median_ms"] == 3.0
    assert result["p95_ms"] == 100.0
