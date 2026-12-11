from __future__ import annotations

import pytest

from tools.benchmark_cn_clip_cpu import (
    build_model_fingerprint,
    cosine_similarity,
    evaluate_retrieval,
    latency_summary,
    normalize_vector,
)


def test_rn50_fingerprint_requires_vector_dimension_and_normalization():
    complete = build_model_fingerprint(
        checkpoint_sha256="a" * 64,
        preprocess_version="cnclip-preprocess-v1",
        sampling_policy="frame-midpoint-v1",
        prompt_instruction="none",
        dtype="float32",
        embedding_dimension=1024,
        normalized=True,
    )
    assert complete["status"] == "COMPLETE"
    assert complete["embedding_dimension"] == 1024
    assert complete["normalized"] is True

    incomplete = build_model_fingerprint(
        checkpoint_sha256="a" * 64,
        preprocess_version="cnclip-preprocess-v1",
        sampling_policy="frame-midpoint-v1",
        prompt_instruction="none",
        dtype="float32",
        embedding_dimension=None,
        normalized=True,
    )
    assert incomplete["status"] == "INCOMPLETE"
    assert "embedding_dimension" in incomplete["missing_required_fields"]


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
    assert summary["hit_rate_at_k"] == {"1": 1.0, "2": 1.0, "3": 1.0}
    assert summary["mrr"] == 1.0
    assert summary["hit_rate_at_k_semantics"] == "query_fraction_with_at_least_one_relevant_asset_in_top_k"
    assert "recall_at_k" not in summary
    assert "query_hit_rate_at_k" not in summary
    assert "recall_at_k" not in summary["keyword_baseline"]
    assert summary["hard_negative_top1_count"] == 0
    assert query["top1_asset_id"] == "a"
    assert query["best_relevant_rank"] == 1
    assert query["top1_top2_margin"] > 0
    assert summary["keyword_baseline"]["hit_rate_at_k"]["1"] == 0.0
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


def test_retrieval_reports_graded_ndcg_and_full_candidate_score_matrix():
    result = evaluate_retrieval(
        asset_ids=["a", "b", "c"],
        image_vectors=[[1.0, 0.0], [0.9, 0.435889894], [0.0, 1.0]],
        queries=[{
            "query_id": "graded",
            "relevant_asset_ids": ["a", "b"],
            "hard_negative_asset_ids": ["c"],
            "relevance_grades": {"a": 1, "b": 3, "c": 0},
            "keyword_baseline_ranked_asset_ids": ["b", "a", "c"],
        }],
        text_vectors=[[1.0, 0.0]],
        top_ks=(1, 2, 3),
    )
    detail = result["per_query"][0]
    assert [item["asset_id"] for item in detail["ranking"]] == ["a", "b", "c"]
    assert [item["relevance_grade"] for item in detail["ranking"]] == [1, 3, 0]
    assert detail["ranking"][0]["hard_negative"] is False
    assert result["summary"]["ndcg_at_k"]["3"] < 1.0
    assert result["summary"]["keyword_baseline"]["ndcg_at_k"]["3"] == pytest.approx(1.0)
    assert detail["ndcg_at_k"]["3"] == pytest.approx(
        result["summary"]["ndcg_at_k"]["3"]
    )


def test_retrieval_defaults_legacy_binary_labels_to_grade_one():
    result = evaluate_retrieval(
        asset_ids=["a", "b"],
        image_vectors=[[1.0, 0.0], [0.0, 1.0]],
        queries=[{"query_id": "binary", "relevant_asset_ids": ["a"]}],
        text_vectors=[[1.0, 0.0]],
        top_ks=(1, 2),
    )
    assert result["summary"]["ndcg_at_k"] == {"1": 1.0, "2": 1.0}
    assert result["per_query"][0]["ranking"][0]["relevance_grade"] == 1


def test_retrieval_rejects_invalid_graded_relevance_truth():
    base = {
        "asset_ids": ["a", "b"],
        "image_vectors": [[1.0, 0.0], [0.0, 1.0]],
        "text_vectors": [[1.0, 0.0]],
    }
    with pytest.raises(ValueError, match="integer grades from 0 to 3"):
        evaluate_retrieval(
            **base,
            queries=[{
                "query_id": "bad-grade",
                "relevant_asset_ids": ["a"],
                "relevance_grades": {"a": True, "b": 0},
            }],
        )
    with pytest.raises(ValueError, match="exactly match"):
        evaluate_retrieval(
            **base,
            queries=[{
                "query_id": "mismatched-truth",
                "relevant_asset_ids": ["a"],
                "relevance_grades": {"a": 0, "b": 1},
            }],
        )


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

def test_frame_aggregation_mean_pools_and_normalizes_vectors():
    from tools.benchmark_cn_clip_cpu import aggregate_frame_vectors

    assert aggregate_frame_vectors([[1.0, 0.0], [0.0, 1.0]]) == pytest.approx(
        [2 ** -0.5, 2 ** -0.5]
    )
    with pytest.raises(ValueError, match="at least one frame"):
        aggregate_frame_vectors([])
    with pytest.raises(ValueError, match="dimensions"):
        aggregate_frame_vectors([[1.0, 0.0], [1.0]])


def test_dataset_loader_preserves_timestamped_frames_and_accepts_single_image(tmp_path):
    import json
    from tools.benchmark_cn_clip_cpu import load_dataset

    (tmp_path / "f1.jpg").write_bytes(b"frame-one")
    (tmp_path / "f2.jpg").write_bytes(b"frame-two")
    dataset = {
        "assets": [
            {"asset_id": "segment-a", "frames": [
                {"timestamp_ms": 500, "image": "f1.jpg"},
                {"timestamp_ms": 1500, "image": "f2.jpg"},
            ]},
            {"asset_id": "segment-b", "image": "f1.jpg"},
        ],
        "queries": [{
            "query_id": "q1",
            "text": "测试画面",
            "relevant_asset_ids": ["segment-a"],
            "hard_negative_asset_ids": ["segment-b"],
        }],
    }
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps(dataset, ensure_ascii=False), encoding="utf-8")
    assets, queries = load_dataset(path)

    assert [frame["timestamp_ms"] for frame in assets[0]["_resolved_frames"]] == [500, 1500]
    assert [frame["image_path"].name for frame in assets[0]["_resolved_frames"]] == ["f1.jpg", "f2.jpg"]
    assert assets[1]["_resolved_frames"][0]["timestamp_ms"] == 0
    assert queries[0]["relevant_asset_ids"] == ["segment-a"]


def test_dataset_loader_rejects_overlapping_relevant_and_hard_negative_labels_before_model_load(tmp_path):
    import json
    from tools.benchmark_cn_clip_cpu import load_dataset

    (tmp_path / "frame.jpg").write_bytes(b"frame")
    dataset = {
        "assets": [
            {"asset_id": "a", "image": "frame.jpg"},
            {"asset_id": "b", "image": "frame.jpg"},
        ],
        "queries": [{
            "query_id": "q1",
            "text": "测试画面",
            "relevant_asset_ids": ["a"],
            "hard_negative_asset_ids": ["a"],
        }],
    }
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps(dataset, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ValueError, match="both relevant and hard-negative"):
        load_dataset(path)


def test_dataset_loader_rejects_out_of_order_frame_timestamps(tmp_path):
    import json
    from tools.benchmark_cn_clip_cpu import load_dataset

    (tmp_path / "f.jpg").write_bytes(b"frame")
    dataset = {
        "assets": [{"asset_id": "segment-a", "frames": [
            {"timestamp_ms": 1500, "image": "f.jpg"},
            {"timestamp_ms": 500, "image": "f.jpg"},
        ]}],
        "queries": [{"query_id": "q1", "text": "测试"}],
    }
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps(dataset), encoding="utf-8")
    with pytest.raises(ValueError, match="timestamps"):
        load_dataset(path)


def test_network_guard_blocks_tcp_and_udp_socket_paths_and_restores_them():
    import socket
    from tools.benchmark_cn_clip_cpu import block_network

    original_connect = socket.socket.connect
    original_sendto = socket.socket.sendto
    with block_network():
        with socket.socket() as client:
            with pytest.raises(RuntimeError, match="network access is disabled"):
                client.connect(("127.0.0.1", 1))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as datagram:
            with pytest.raises(RuntimeError, match="network access is disabled"):
                datagram.sendto(b"blocked", ("127.0.0.1", 9))
    assert socket.socket.connect is original_connect
    assert socket.socket.sendto is original_sendto

def test_optional_score_and_margin_thresholds_report_false_accepts_and_rejects():
    result = evaluate_retrieval(
        asset_ids=["a", "b"],
        image_vectors=[[1.0, 0.0], [0.0, 1.0]],
        queries=[
            {"query_id": "correct", "relevant_asset_ids": ["a"]},
            {"query_id": "false-accept", "relevant_asset_ids": [], "hard_negative_asset_ids": ["b"]},
            {"query_id": "false-reject", "relevant_asset_ids": ["a"], "hard_negative_asset_ids": ["b"]},
            {"query_id": "correct-reject", "relevant_asset_ids": []},
        ],
        text_vectors=[[1.0, 0.0], [0.0, 1.0], [0.8, 0.6], [0.8, 0.6]],
        min_top1_score=0.7,
        min_margin=0.3,
    )
    metrics = result["summary"]["rejection_metrics"]
    assert metrics == {
        "status": "EVALUATED_EXPLORATORY_THRESHOLD",
        "min_top1_score": 0.7,
        "min_margin": 0.3,
        "accepted": 2,
        "correct_accept": 1,
        "false_accept": 1,
        "false_reject": 1,
        "correct_reject": 1,
    }
    assert result["per_query"][0]["accepted_by_threshold"] is True
    assert result["per_query"][2]["accepted_by_threshold"] is False


def test_rejection_threshold_ranges_are_validated():
    with pytest.raises(ValueError, match="min_top1_score"):
        evaluate_retrieval(
            ["a"], [[1.0, 0.0]], [{"query_id": "q"}], [[1.0, 0.0]],
            min_top1_score=1.1,
        )
    with pytest.raises(ValueError, match="min_margin"):
        evaluate_retrieval(
            ["a"], [[1.0, 0.0]], [{"query_id": "q"}], [[1.0, 0.0]],
            min_margin=-0.1,
        )


def test_rejection_metrics_are_not_evaluated_without_explicit_thresholds():
    result = evaluate_retrieval(
        ["a"], [[1.0, 0.0]], [{"query_id": "q", "relevant_asset_ids": ["a"]}],
        [[1.0, 0.0]],
    )
    assert result["summary"]["rejection_metrics"] == {"status": "NOT_EVALUATED"}
    assert result["per_query"][0]["accepted_by_threshold"] is None


def test_retrieval_rejects_conflicting_or_malformed_ground_truth_labels():
    base = {
        "asset_ids": ["a", "b"],
        "image_vectors": [[1.0, 0.0], [0.0, 1.0]],
        "text_vectors": [[1.0, 0.0]],
    }
    with pytest.raises(ValueError, match="both relevant and hard-negative"):
        evaluate_retrieval(
            **base,
            queries=[{
                "query_id": "conflict",
                "relevant_asset_ids": ["a"],
                "hard_negative_asset_ids": ["a"],
            }],
        )
    with pytest.raises(ValueError, match="arrays of non-empty strings"):
        evaluate_retrieval(
            **base,
            queries=[{"query_id": "malformed", "relevant_asset_ids": "a"}],
        )


def test_keyword_baseline_rejects_unknown_or_duplicate_asset_ids():
    args = {
        "asset_ids": ["a", "b"],
        "image_vectors": [[1.0, 0.0], [0.0, 1.0]],
        "text_vectors": [[1.0, 0.0]],
    }
    with pytest.raises(ValueError, match="keyword baseline references unknown assets"):
        evaluate_retrieval(
            **args,
            queries=[{
                "query_id": "q",
                "relevant_asset_ids": ["a"],
                "keyword_baseline_ranked_asset_ids": ["a", "missing"],
            }],
        )
    with pytest.raises(ValueError, match="duplicate asset ids"):
        evaluate_retrieval(
            **args,
            queries=[{
                "query_id": "q",
                "relevant_asset_ids": ["a"],
                "keyword_baseline_ranked_asset_ids": ["a", "a"],
            }],
        )


def test_tokenize_queries_uses_official_signature_after_prechecking_length():
    from types import SimpleNamespace
    from tools.benchmark_cn_clip_cpu import tokenize_queries

    calls = []
    fake_clip = SimpleNamespace(
        _tokenizer=SimpleNamespace(tokenize=lambda value: value.split()),
        tokenize=lambda texts, context_length: calls.append((texts, context_length)) or [
            [1] * context_length for _ in texts
        ],
    )
    result = tokenize_queries(fake_clip, ["短句 两个词"], context_length=6)
    assert calls == [(["短句 两个词"], 6)]
    assert len(result) == 1


def test_tokenize_queries_rejects_over_limit_before_official_truncation():
    from types import SimpleNamespace
    from tools.benchmark_cn_clip_cpu import tokenize_queries

    calls = []
    fake_clip = SimpleNamespace(
        _tokenizer=SimpleNamespace(tokenize=lambda value: value.split()),
        tokenize=lambda texts, context_length: calls.append((texts, context_length)),
    )
    with pytest.raises(ValueError, match="rejected without truncation"):
        tokenize_queries(fake_clip, ["超过 限制 的 五个 内容 词"], context_length=6)
    assert calls == []



def test_query_type_breakdown_reports_texture_action_spatial_and_object_state_metrics():
    result = evaluate_retrieval(
        asset_ids=["a", "b", "c", "d"],
        image_vectors=[
            [1.0, 0.0],
            [0.8, 0.6],
            [0.0, 1.0],
            [-1.0, 0.0],
        ],
        queries=[
            {
                "query_id": "texture",
                "query_type": "surface_texture",
                "relevant_asset_ids": ["a"],
                "hard_negative_asset_ids": ["b"],
                "keyword_baseline_ranked_asset_ids": ["a", "b", "c", "d"],
            },
            {
                "query_id": "action",
                "query_type": "action",
                "relevant_asset_ids": ["b"],
                "hard_negative_asset_ids": ["c"],
                "keyword_baseline_ranked_asset_ids": ["c", "b", "a", "d"],
            },
            {
                "query_id": "space",
                "query_type": "spatial_relation",
                "relevant_asset_ids": ["d"],
                "hard_negative_asset_ids": ["a"],
                "keyword_baseline_ranked_asset_ids": ["d", "c", "b", "a"],
            },
            {
                "query_id": "state",
                "query_type": "object_state",
                "relevant_asset_ids": ["b"],
                "hard_negative_asset_ids": ["d"],
                "keyword_baseline_ranked_asset_ids": ["b", "a", "c", "d"],
            },
        ],
        text_vectors=[
            [1.0, 0.0],
            [0.0, 1.0],
            [-1.0, 0.0],
            [0.8, 0.6],
        ],
        top_ks=(1, 2, 4),
    )

    summary = result["summary"]
    assert summary["query_type_coverage"] == {
        "required_types": [
            "surface_texture", "action", "spatial_relation", "object_state"
        ],
        "observed_types": [
            "action", "object_state", "spatial_relation", "surface_texture"
        ],
        "missing_required_types": [],
    }
    assert summary["by_query_type"]["action"]["query_count"] == 1
    assert summary["by_query_type"]["action"]["hit_rate_at_k"] == {
        "1": 0.0, "2": 1.0, "4": 1.0
    }
    assert summary["by_query_type"]["action"]["hard_negative_top1_rate"] == 1.0
    assert summary["keyword_baseline"]["by_query_type"]["action"]["hit_rate_at_k"] == {
        "1": 0.0, "2": 1.0, "4": 1.0
    }
    assert summary["by_query_type"]["surface_texture"]["mrr"] == 1.0


def test_query_type_defaults_to_unclassified_for_legacy_data_and_rejects_unknown_values():
    result = evaluate_retrieval(
        asset_ids=["a", "b"],
        image_vectors=[[1.0, 0.0], [0.0, 1.0]],
        queries=[{"query_id": "legacy", "relevant_asset_ids": ["a"]}],
        text_vectors=[[1.0, 0.0]],
        top_ks=(1, 2),
    )
    assert result["per_query"][0]["query_type"] == "unclassified"
    assert result["summary"]["by_query_type"]["unclassified"]["query_count"] == 1
    assert result["summary"]["query_type_coverage"]["missing_required_types"] == [
        "surface_texture", "action", "spatial_relation", "object_state"
    ]

    with pytest.raises(ValueError, match="query_type must be one of"):
        evaluate_retrieval(
            asset_ids=["a", "b"],
            image_vectors=[[1.0, 0.0], [0.0, 1.0]],
            queries=[{
                "query_id": "invalid-type",
                "query_type": "guessing",
                "relevant_asset_ids": ["a"],
            }],
            text_vectors=[[1.0, 0.0]],
        )


def test_rn50_dataset_loader_rejects_unknown_query_type_before_model_load(tmp_path):
    import json
    from tools.benchmark_cn_clip_cpu import load_dataset

    (tmp_path / "frame.jpg").write_bytes(b"frame")
    dataset_path = tmp_path / "dataset.json"
    dataset_path.write_text(json.dumps({
        "assets": [{"asset_id": "a", "image": "frame.jpg"}],
        "queries": [{
            "query_id": "q",
            "text": "镜头描述",
            "query_type": "unsupported",
            "relevant_asset_ids": ["a"],
        }],
    }, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ValueError, match="query_type must be one of"):
        load_dataset(dataset_path)


def test_rn50_model_fingerprint_keeps_missing_recipe_ids_explicit():
    from tools.benchmark_cn_clip_cpu import (
        EXPECTED_RN50_SHA256,
        build_model_fingerprint,
    )

    report = build_model_fingerprint(
        checkpoint_sha256=EXPECTED_RN50_SHA256,
        preprocess_version="",
        sampling_policy="",
        prompt_instruction="",
        dtype="float32",
        embedding_dimension=None,
        normalized=None,
    )
    assert report["status"] == "INCOMPLETE"
    assert report["input_mode"] == "frame_aggregate"
    assert report["dtype"] == "float32"
    assert report["missing_required_fields"] == [
        "prompt_instruction", "embedding_dimension", "normalized",
        "preprocess_version", "sampling_policy"
    ]


def test_rn50_model_fingerprint_accepts_only_explicit_versioned_recipe_ids():
    from tools.benchmark_cn_clip_cpu import (
        EXPECTED_RN50_SHA256,
        MODEL_REVISION,
        RN50_PROMPT_INSTRUCTION,
        build_model_fingerprint,
    )

    report = build_model_fingerprint(
        checkpoint_sha256=EXPECTED_RN50_SHA256,
        preprocess_version="cnclip-rgb224-normalize-v1",
        sampling_policy="uniform-3frames-per-segment-v2",
        prompt_instruction=RN50_PROMPT_INSTRUCTION,
        dtype="float32",
        embedding_dimension=1024,
        normalized=True,
    )
    assert report["status"] == "COMPLETE"
    assert report["missing_required_fields"] == []
    assert report["model_revision"] == MODEL_REVISION
    assert report["weights_sha256"] == EXPECTED_RN50_SHA256
    assert report["prompt_instruction"] == "none"


def test_rn50_cli_defaults_to_verified_preprocess_and_dataset_frame_policy():
    from tools.benchmark_cn_clip_cpu import (
        RN50_PREPROCESS_VERSION,
        RN50_SAMPLING_POLICY,
        build_parser,
    )

    args = build_parser().parse_args([
        "--checkpoint", "clip_cn_rn50.pt",
        "--dataset", "dataset.json",
    ])
    assert args.preprocess_version == RN50_PREPROCESS_VERSION
    assert args.sampling_policy == RN50_SAMPLING_POLICY


def test_rn50_sampling_manifest_fingerprint_is_ordered_and_path_free(tmp_path):
    from tools.benchmark_cn_clip_cpu import build_sampling_manifest_sha256

    assets = [
        {"asset_id": "a", "_resolved_frames": [
            {"timestamp_ms": 1000, "image_path": tmp_path / "secret-a.jpg"},
            {"timestamp_ms": 2000, "image_path": tmp_path / "secret-b.jpg"},
        ]},
        {"asset_id": "b", "_resolved_frames": [
            {"timestamp_ms": 500, "image_path": tmp_path / "secret-c.jpg"},
        ]},
    ]
    first = build_sampling_manifest_sha256(assets)
    changed_time = [
        {"asset_id": "a", "_resolved_frames": [
            {"timestamp_ms": 1000, "image_path": tmp_path / "secret-a.jpg"},
            {"timestamp_ms": 2100, "image_path": tmp_path / "secret-b.jpg"},
        ]},
        assets[1],
    ]
    changed_order = [assets[1], assets[0]]
    assert build_sampling_manifest_sha256(changed_time) != first
    assert build_sampling_manifest_sha256(changed_order) != first
    assert len(first) == 64
