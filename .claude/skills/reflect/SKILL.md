---
name: reflect
description: Extract durable, task-relevant learning from a completed Video Director task and stage it as a traceable memory candidate.
---

# Reflect — Video Director

This skill belongs only to `just2512/video-director`. Never import, synchronize or write to another repository's memory, skills, task state or evidence.

## Objective

Convert a completed task's durable findings into a small, traceable memory candidate. Reflection is not a transcript summary, automatic memory promotion, or permission to change authoritative project policy.

## Inputs

- Completed task/PR and exact final candidate SHA.
- Root-cause report, changed paths, tests and evidence references.
- Any maintainer decision or user correction relevant to the task.

If the task is incomplete or the final SHA is unknown, do not claim completion; record the unresolved item as pending.

## Procedure

1. Read current `AGENTS.md`, `CLAUDE.md`, the relevant contract/protocol and `.agent-memory/index.md`.
2. Inspect the task's final diff and evidence at the exact SHA. Do not rely only on chat summaries, PR titles or commit messages.
3. Extract only durable information likely to change future engineering decisions:
   - verified root cause and corrected invariant;
   - regression test that guards a real failure mode;
   - measured performance with environment and method;
   - accepted/rejected architecture decision and its rationale;
   - reproducible environment-specific constraint.
4. Separate facts, interpretations and proposals. A user's correction is scoped to the stated project/task unless authoritative evidence supports a broader rule.
5. For each candidate, record source path/section or URL, full commit SHA, observed date, scope, limitations, verification required and invalidation trigger.
6. Put unverified or incompletely sourced items in `.agent-memory/pending/index.md`. Do not promote them to `VERIFIED`.
7. For candidates that appear verified, request a separate read-only `verify-evidence` audit. Reflection itself cannot certify its own claims.
8. Do not rewrite `AGENTS.md`, `CLAUDE.md`, plan, contract, runbook or existing decisions. Do not alter application code or tests.
9. Do not mine all local Claude JSONL history, store whole conversations, or save credentials, private media, absolute personal paths or private project identifiers.
10. Present a proposed minimal diff and wait for maintainer approval before writing formal memory.

## Rejection criteria

Do not store:
- transient status such as current branch/PR/CI state as durable project memory;
- claims supported only by a green aggregate check or file existence;
- unmeasured performance claims;
- speculative root causes;
- duplicated policy already maintained authoritatively elsewhere;
- details that cannot be safely retained or traced to a source.

## Completion report

Report candidate statements, exact sources and SHAs, proposed destination, unresolved verification, rejected/noise items, and whether any formal memory file was changed. Default outcome is a candidate proposal, not a write.
