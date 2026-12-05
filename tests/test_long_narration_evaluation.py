"""Contracts for the sanitized long-narration preservation evaluator."""
import json

import pytest

from tools.evaluate_long_narration import evaluate_manifest, main


def _manifest():
    return {
        "schema_version": 1,
        "dataset_id": "project-set-v1",
        "model_fingerprint": {
            "provider": "local",
            "model_id": "example/text-image-pair",
            "revision": "r1",
            "weights_sha256": "a" * 64,
            "tokenizer_id": "example/tokenizer",
            "tokenizer_revision": "tok-r1",
            "preprocessing_version": "query-prompt-v1",
            "max_text_tokens": 100,
        },
        "queries": [{
            "query_id": "long-q1",
            "project_id": "project-a",
            "source_video_id": "source-a",
            "original_text": "原始旁白：人物穿过拱门，右手拿着红色旗帜，镜头最后停在石碑前。",
            "original_token_count": 220,
            "strategy": "split",
            "review_complete": True,
            "required_facts": [
                {"fact_id": "subject", "kind": "subject", "critical": True},
                {"fact_id": "action", "kind": "action", "critical": True},
                {"fact_id": "relation", "kind": "spatial_relation", "critical": True},
                {"fact_id": "state", "kind": "object_state", "critical": False},
                {"fact_id": "order", "kind": "temporal_order", "critical": True},
                {"fact_id": "negative", "kind": "negative_constraint", "critical": True},
            ],
            "units": [
                {
                    "unit_id": "long-q1-a",
                    "text": "人物穿过拱门，右手拿着红色旗帜。",
                    "token_count": 47,
                    "tokenizer_truncated": False,
                    "preserved_fact_ids": ["subject", "action", "relation", "state"],
                },
                {
                    "unit_id": "long-q1-b",
                    "text": "镜头最后停在石碑前，不出现其他人物。",
                    "token_count": 39,
                    "tokenizer_truncated": False,
                    "preserved_fact_ids": ["order", "negative"],
                },
            ],
        }],
    }


def test_split_long_narration_passes_only_when_all_reviewed_facts_are_preserved():
    report = evaluate_manifest(_manifest(), manifest_sha256="b" * 64)

    assert report["status"] == "PASS"
    assert report["evaluation_scope"] == "LONG_NARRATION_HUMAN_FACT_PRESERVATION_AND_TOKEN_LIMIT_ONLY"
    assert report["summary"]["long_narration_query_count"] == 1
    assert report["summary"]["fact_preservation_rate"] == 1.0
    assert report["summary"]["missing_required_fact_count"] == 0
    assert report["summary"]["source_video_group_count"] == 1
    assert report["non_claims"]


def test_missing_critical_fact_is_rejected_even_when_all_units_fit_token_limit():
    manifest = _manifest()
    manifest["queries"][0]["units"][1]["preserved_fact_ids"] = ["order"]

    report = evaluate_manifest(manifest)

    assert report["status"] == "REJECT"
    assert report["queries"][0]["missing_required_fact_ids"] == ["negative"]
    assert report["queries"][0]["critical_missing_fact_ids"] == ["negative"]
    assert report["summary"]["critical_missing_fact_count"] == 1


def test_over_limit_unit_and_reported_tokenizer_truncation_are_rejected():
    manifest = _manifest()
    manifest["queries"][0]["units"][0]["token_count"] = 101
    manifest["queries"][0]["units"][1]["tokenizer_truncated"] = True

    report = evaluate_manifest(manifest)

    assert report["status"] == "REJECT"
    assert report["summary"]["over_limit_unit_count"] == 1
    assert report["summary"]["tokenizer_truncation_count"] == 1


def test_incomplete_human_review_is_missing_not_pass():
    manifest = _manifest()
    manifest["queries"][0]["review_complete"] = False

    report = evaluate_manifest(manifest)

    assert report["status"] == "MISSING"
    assert report["queries"][0]["status"] == "MISSING"
    assert "HUMAN_FACT_REVIEW_INCOMPLETE" in report["queries"][0]["reasons"]


def test_no_long_narration_sample_keeps_gate_missing():
    manifest = _manifest()
    manifest["queries"][0]["original_token_count"] = 80
    manifest["queries"][0]["strategy"] = "compressed"
    manifest["queries"][0]["units"] = [{
        "unit_id": "long-q1-short",
        "text": "人物穿过拱门，右手拿着旗帜，最后停在石碑前。",
        "token_count": 42,
        "tokenizer_truncated": False,
        "preserved_fact_ids": ["subject", "action", "relation", "state", "order", "negative"],
    }]

    report = evaluate_manifest(manifest)

    assert report["status"] == "MISSING"
    assert report["summary"]["long_narration_query_count"] == 0
    assert "NO_QUERY_EXCEEDS_MODEL_TEXT_LIMIT" in report["summary"]["status_reasons"]


def test_incomplete_model_or_tokenizer_fingerprint_keeps_gate_missing():
    manifest = _manifest()
    manifest["model_fingerprint"]["weights_sha256"] = None
    manifest["model_fingerprint"]["revision"] = None
    manifest["model_fingerprint"]["tokenizer_revision"] = None

    report = evaluate_manifest(manifest)

    assert report["status"] == "MISSING"
    assert "model_fingerprint.revision_or_weights_sha256" in report["summary"]["missing_fingerprint_fields"]
    assert "model_fingerprint.tokenizer_revision_or_sha256" in report["summary"]["missing_fingerprint_fields"]


def test_unknown_fact_ids_and_invalid_token_counts_fail_closed():
    manifest = _manifest()
    manifest["queries"][0]["units"][0]["preserved_fact_ids"].append("unannotated-fact")
    with pytest.raises(ValueError, match="unknown fact_id"):
        evaluate_manifest(manifest)

    manifest = _manifest()
    manifest["queries"][0]["units"][0]["token_count"] = True
    with pytest.raises(ValueError, match="token_count"):
        evaluate_manifest(manifest)


def test_verbatim_strategy_must_match_original_text_and_token_count():
    manifest = _manifest()
    query = manifest["queries"][0]
    query["strategy"] = "verbatim"
    query["units"] = [{
        "unit_id": "long-q1-verbatim",
        "text": query["original_text"],
        "token_count": query["original_token_count"],
        "tokenizer_truncated": False,
        "preserved_fact_ids": ["subject", "action", "relation", "state", "order", "negative"],
    }]

    report = evaluate_manifest(manifest)

    assert report["status"] == "REJECT"
    assert report["summary"]["over_limit_unit_count"] == 1


def test_report_never_contains_original_or_retrieval_text():
    manifest = _manifest()
    report = evaluate_manifest(manifest)
    serialized = json.dumps(report, ensure_ascii=False)

    assert manifest["queries"][0]["original_text"] not in serialized
    for unit in manifest["queries"][0]["units"]:
        assert unit["text"] not in serialized


def test_cli_writes_only_sanitized_report(tmp_path, capsys):
    manifest_path = tmp_path / "manifest.json"
    output_path = tmp_path / "sanitized-report.json"
    manifest_path.write_text(json.dumps(_manifest(), ensure_ascii=False), encoding="utf-8")

    result = main(["--manifest", str(manifest_path), "--output", str(output_path)])
    report_text = output_path.read_text(encoding="utf-8")
    report = json.loads(report_text)
    console_text = capsys.readouterr().out

    assert result == 0
    assert report["status"] == "PASS"
    assert report["manifest_sha256"]
    assert _manifest()["queries"][0]["original_text"] not in report_text
    assert str(manifest_path) not in report_text
    assert str(output_path) not in report_text
    assert str(manifest_path) not in console_text
    assert str(output_path) not in console_text

def test_cli_refuses_to_overwrite_annotation_manifest(tmp_path):
    manifest_path = tmp_path / "manifest.json"
    original = json.dumps(_manifest(), ensure_ascii=False)
    manifest_path.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError, match="must not overwrite"):
        main(["--manifest", str(manifest_path), "--output", str(manifest_path)])

    assert manifest_path.read_text(encoding="utf-8") == original
