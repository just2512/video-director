#!/usr/bin/env python3
"""Evaluate human-annotated information preservation for long narration retrieval units.

This tool validates annotation and tokenizer evidence only. It does not infer facts,
run an embedding model, measure retrieval quality, calibrate rejection, or admit a
production provider. Reports intentionally omit source narration and retrieval text.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
FACT_KINDS = {
    "subject", "action", "spatial_relation", "object_state",
    "appearance", "temporal_order", "negative_constraint", "other",
}
_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,96}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _mapping(value: Any, name: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _identifier(value: Any, name: str) -> str:
    value = _text(value, name)
    if not _ID_RE.fullmatch(value):
        raise ValueError(f"{name} must be a stable identifier, not free text")
    return value


def _integer(value: Any, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _fingerprint_status(raw: Any) -> tuple[dict, list[str], int | None]:
    fp = _mapping(raw, "model_fingerprint")
    missing: list[str] = []
    provider = fp.get("provider")
    model_id = fp.get("model_id")
    tokenizer_id = fp.get("tokenizer_id")
    preprocessing_version = fp.get("preprocessing_version")
    max_tokens = fp.get("max_text_tokens")

    for field, value in (
        ("provider", provider),
        ("model_id", model_id),
        ("tokenizer_id", tokenizer_id),
        ("preprocessing_version", preprocessing_version),
    ):
        if not isinstance(value, str) or not value.strip():
            missing.append(f"model_fingerprint.{field}")

    revision = fp.get("revision")
    tokenizer_revision = fp.get("tokenizer_revision")
    for field, value in (("revision", revision), ("tokenizer_revision", tokenizer_revision)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"model_fingerprint.{field} must be a non-empty string when supplied")
    if not (isinstance(revision, str) and revision.strip()) and not fp.get("weights_sha256"):
        missing.append("model_fingerprint.revision_or_weights_sha256")
    if not (isinstance(tokenizer_revision, str) and tokenizer_revision.strip()) and not fp.get("tokenizer_sha256"):
        missing.append("model_fingerprint.tokenizer_revision_or_sha256")

    for field in ("weights_sha256", "tokenizer_sha256"):
        value = fp.get(field)
        if value is not None and (
            not isinstance(value, str) or not _SHA256_RE.fullmatch(value)
        ):
            raise ValueError(f"model_fingerprint.{field} must be a lowercase SHA-256")

    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 2:
        missing.append("model_fingerprint.max_text_tokens")
        max_tokens = None

    sanitized = {
        "provider": provider if isinstance(provider, str) else None,
        "model_id": model_id if isinstance(model_id, str) else None,
        "revision": fp.get("revision") if isinstance(fp.get("revision"), str) else None,
        "weights_sha256": fp.get("weights_sha256"),
        "tokenizer_id": tokenizer_id if isinstance(tokenizer_id, str) else None,
        "tokenizer_revision": (
            fp.get("tokenizer_revision")
            if isinstance(fp.get("tokenizer_revision"), str) else None
        ),
        "tokenizer_sha256": fp.get("tokenizer_sha256"),
        "preprocessing_version": (
            preprocessing_version if isinstance(preprocessing_version, str) else None
        ),
        "max_text_tokens": max_tokens,
    }
    return sanitized, missing, max_tokens


def _evaluate_query(query: Any, max_tokens: int | None) -> tuple[dict, dict]:
    item = _mapping(query, "query")
    query_id = _identifier(item.get("query_id"), "query.query_id")
    _identifier(item.get("project_id"), f"{query_id}.project_id")
    _identifier(item.get("source_video_id"), f"{query_id}.source_video_id")
    _text(item.get("original_text"), f"{query_id}.original_text")
    original_tokens = _integer(item.get("original_token_count"), f"{query_id}.original_token_count", 1)

    strategy = item.get("strategy")
    if strategy not in {"verbatim", "compressed", "split"}:
        raise ValueError(f"{query_id}.strategy must be verbatim, compressed, or split")
    facts = item.get("required_facts")
    units = item.get("units")
    if not isinstance(facts, list):
        raise ValueError(f"{query_id}.required_facts must be an array")
    if not isinstance(units, list) or not units:
        raise ValueError(f"{query_id}.units must be a non-empty array")
    if strategy == "split" and len(units) < 2:
        raise ValueError(f"{query_id}: split strategy requires at least two units")
    if strategy in {"verbatim", "compressed"} and len(units) != 1:
        raise ValueError(f"{query_id}: {strategy} strategy requires exactly one unit")

    fact_map: dict[str, dict] = {}
    for index, fact in enumerate(facts):
        fact = _mapping(fact, f"{query_id}.required_facts[{index}]")
        fact_id = _identifier(fact.get("fact_id"), f"{query_id}.fact_id")
        kind = fact.get("kind")
        if kind not in FACT_KINDS:
            raise ValueError(f"{query_id}.{fact_id}.kind is invalid")
        critical = fact.get("critical")
        if not isinstance(critical, bool):
            raise ValueError(f"{query_id}.{fact_id}.critical must be boolean")
        if fact_id in fact_map:
            raise ValueError(f"{query_id} has duplicate fact_id: {fact_id}")
        fact_map[fact_id] = {"kind": kind, "critical": critical}

    unit_ids: set[str] = set()
    covered: set[str] = set()
    unit_rows: list[dict] = []
    over_limit: list[str] = []
    truncated: list[str] = []
    for index, unit in enumerate(units):
        unit = _mapping(unit, f"{query_id}.units[{index}]")
        unit_id = _identifier(unit.get("unit_id"), f"{query_id}.unit_id")
        if unit_id in unit_ids:
            raise ValueError(f"{query_id} has duplicate unit_id: {unit_id}")
        unit_ids.add(unit_id)
        _text(unit.get("text"), f"{query_id}.{unit_id}.text")
        token_count = _integer(unit.get("token_count"), f"{query_id}.{unit_id}.token_count", 1)
        was_truncated = unit.get("tokenizer_truncated")
        if not isinstance(was_truncated, bool):
            raise ValueError(f"{query_id}.{unit_id}.tokenizer_truncated must be boolean")
        if was_truncated:
            truncated.append(unit_id)
        if max_tokens is not None and token_count > max_tokens:
            over_limit.append(unit_id)

        fact_ids = unit.get("preserved_fact_ids")
        if not isinstance(fact_ids, list):
            raise ValueError(f"{query_id}.{unit_id}.preserved_fact_ids must be an array")
        local_ids: set[str] = set()
        for raw_fact_id in fact_ids:
            fact_id = _identifier(raw_fact_id, f"{query_id}.{unit_id}.preserved_fact_id")
            if fact_id not in fact_map:
                raise ValueError(f"{query_id}.{unit_id} references unknown fact_id: {fact_id}")
            if fact_id in local_ids:
                raise ValueError(f"{query_id}.{unit_id} repeats fact_id: {fact_id}")
            local_ids.add(fact_id)
        covered.update(local_ids)
        unit_rows.append({
            "unit_id": unit_id,
            "token_count": token_count,
            "tokenizer_truncated": was_truncated,
            "preserved_fact_count": len(local_ids),
        })

    if strategy == "verbatim":
        only_unit = units[0]
        if only_unit.get("text") != item.get("original_text"):
            raise ValueError(f"{query_id}: verbatim unit text must equal original_text")
        if only_unit.get("token_count") != original_tokens:
            raise ValueError(f"{query_id}: verbatim token_count must equal original_token_count")

    missing_facts = sorted(set(fact_map) - covered)
    critical_missing = sorted(
        fact_id for fact_id in missing_facts if fact_map[fact_id]["critical"]
    )
    reviewed = item.get("review_complete")
    if not isinstance(reviewed, bool):
        raise ValueError(f"{query_id}.review_complete must be boolean")

    reasons: list[str] = []
    if not reviewed:
        reasons.append("HUMAN_FACT_REVIEW_INCOMPLETE")
    if not facts:
        reasons.append("NO_REQUIRED_FACT_ANNOTATIONS")
    if not missing_facts and facts and max_tokens is not None and not over_limit and not truncated:
        query_status = "PASS" if reviewed else "MISSING"
    elif missing_facts or over_limit or truncated:
        query_status = "REJECT"
        if missing_facts:
            reasons.append("REQUIRED_FACTS_NOT_PRESERVED")
        if over_limit:
            reasons.append("RETRIEVAL_UNIT_EXCEEDS_TOKEN_LIMIT")
        if truncated:
            reasons.append("TOKENIZER_TRUNCATION_REPORTED")
    else:
        query_status = "MISSING"

    denominator = len(fact_map)
    preserved_count = denominator - len(missing_facts)
    summary = {
        "query_id": query_id,
        "status": query_status,
        "strategy": strategy,
        "original_token_count": original_tokens,
        "unit_count": len(unit_rows),
        "required_fact_count": denominator,
        "preserved_required_fact_count": preserved_count,
        "missing_required_fact_count": len(missing_facts),
        "missing_required_fact_ids": missing_facts,
        "critical_missing_fact_count": len(critical_missing),
        "critical_missing_fact_ids": critical_missing,
        "over_limit_unit_ids": sorted(over_limit),
        "tokenizer_truncated_unit_ids": sorted(truncated),
        "unit_token_counts": unit_rows,
        "review_complete": reviewed,
        "reasons": reasons,
    }
    counters = {
        "project_id": item["project_id"],
        "source_video_id": item["source_video_id"],
        "long_narration": max_tokens is not None and original_tokens > max_tokens,
        "required_fact_count": denominator,
        "preserved_fact_count": preserved_count,
        "missing_fact_count": len(missing_facts),
        "critical_missing_fact_count": len(critical_missing),
        "over_limit_unit_count": len(over_limit),
        "truncated_unit_count": len(truncated),
        "review_incomplete": not reviewed,
    }
    return summary, counters


def evaluate_manifest(payload: Any, manifest_sha256: str | None = None) -> dict:
    root = _mapping(payload, "manifest")
    if root.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"schema_version must be {SCHEMA_VERSION}")
    _identifier(root.get("dataset_id"), "dataset_id")
    fingerprint, missing_fingerprint, max_tokens = _fingerprint_status(
        root.get("model_fingerprint")
    )
    queries = root.get("queries")
    if not isinstance(queries, list) or not queries:
        raise ValueError("queries must be a non-empty array")

    rows: list[dict] = []
    counters: list[dict] = []
    seen_queries: set[str] = set()
    for query in queries:
        row, counts = _evaluate_query(query, max_tokens)
        if row["query_id"] in seen_queries:
            raise ValueError(f"duplicate query_id: {row['query_id']}")
        seen_queries.add(row["query_id"])
        rows.append(row)
        counters.append(counts)

    required_facts = sum(c["required_fact_count"] for c in counters)
    preserved_facts = sum(c["preserved_fact_count"] for c in counters)
    missing_facts = sum(c["missing_fact_count"] for c in counters)
    critical_missing = sum(c["critical_missing_fact_count"] for c in counters)
    over_limit = sum(c["over_limit_unit_count"] for c in counters)
    truncated = sum(c["truncated_unit_count"] for c in counters)
    incomplete_reviews = sum(c["review_incomplete"] for c in counters)
    long_count = sum(c["long_narration"] for c in counters)

    statuses = {row["status"] for row in rows}
    status_reasons: list[str] = []
    if missing_fingerprint:
        status_reasons.extend(f"INCOMPLETE_{item.upper().replace('.', '_')}" for item in missing_fingerprint)
    if not long_count:
        status_reasons.append("NO_QUERY_EXCEEDS_MODEL_TEXT_LIMIT")
    if statuses == {"PASS"} and not missing_fingerprint and long_count:
        status = "PASS"
    elif "REJECT" in statuses:
        status = "REJECT"
    else:
        status = "MISSING"

    total_units = sum(row["unit_count"] for row in rows)
    report = {
        "schema_version": SCHEMA_VERSION,
        "evaluation_scope": "LONG_NARRATION_HUMAN_FACT_PRESERVATION_AND_TOKEN_LIMIT_ONLY",
        "status": status,
        "manifest_sha256": manifest_sha256,
        "model_fingerprint": fingerprint,
        "summary": {
            "query_count": len(rows),
            "project_group_count": len({c["project_id"] for c in counters}),
            "source_video_group_count": len({(c["project_id"], c["source_video_id"]) for c in counters}),
            "long_narration_query_count": long_count,
            "retrieval_unit_count": total_units,
            "required_fact_count": required_facts,
            "preserved_required_fact_count": preserved_facts,
            "missing_required_fact_count": missing_facts,
            "fact_preservation_rate": (
                preserved_facts / required_facts if required_facts else None
            ),
            "critical_missing_fact_count": critical_missing,
            "over_limit_unit_count": over_limit,
            "tokenizer_truncation_count": truncated,
            "human_review_incomplete_query_count": incomplete_reviews,
            "missing_fingerprint_fields": missing_fingerprint,
            "status_reasons": status_reasons,
        },
        "queries": rows,
        "non_claims": [
            "embedding retrieval quality",
            "hard-negative rejection reliability",
            "cross-project model generalization",
            "production Provider admission",
        ],
    }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate annotated long-narration fact preservation without exposing source text."
    )
    parser.add_argument("--manifest", required=True, help="Local JSON annotation manifest")
    parser.add_argument("--output", required=True, help="Sanitized JSON report path")
    args = parser.parse_args(argv)

    source = Path(args.manifest)
    output = Path(args.output)
    if source.resolve() == output.resolve():
        raise ValueError("output must not overwrite the annotation manifest")
    raw = source.read_bytes()
    manifest_sha256 = hashlib.sha256(raw).hexdigest()
    payload = json.loads(raw.decode("utf-8"))
    report = evaluate_manifest(payload, manifest_sha256=manifest_sha256)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        "status": report["status"],
        "manifest_sha256": manifest_sha256,
        "summary": report["summary"],
        "output": str(output),
    }, ensure_ascii=False))
    return {"PASS": 0, "MISSING": 2, "REJECT": 3}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
