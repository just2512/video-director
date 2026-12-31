---
name: verify-evidence
description: Perform read-only, exact-SHA verification of repository claims, tests, CI runs and local acceptance evidence.
---

# Verify Evidence — Video Director

This skill is repository-local to `just2512/video-director`. It must not read or import another repository's memory, skills, task state or evidence.

## Objective

Determine whether a specific claim is supported by the cited source and whether its evidence applies to the exact candidate commit. This is an audit skill, not an implementation or merge skill.

## Required inputs

- Claim being evaluated.
- Repository and full 40-character candidate commit SHA.
- Evidence references: source paths/sections, test command and output, GitHub Actions workflow/run IDs, or controlled local evidence references.
- Required environment and acceptance scope.

If any required input is missing, return `MISSING` or `UNKNOWN`; do not fill gaps by inference.

## Procedure

1. Read current `AGENTS.md`, `CLAUDE.md`, and the task's applicable authoritative contract/protocol.
2. Resolve the exact commit SHA and confirm repository identity.
3. Inspect the cited source at that SHA. A plan/contract establishes intended behavior or policy text, not runtime implementation.
4. For code claims, inspect the actual implementation and relevant tests at the same SHA. File existence or symbol presence alone does not prove behavior.
5. For hosted CI, fetch the run and its jobs. Confirm:
   - repository, workflow, event and exact `head_sha`;
   - completed status and conclusion;
   - required jobs and steps actually ran;
   - no required job is skipped, missing, cancelled or stale.
6. For local Windows/browser/media acceptance, require the exact tested SHA, environment, command, result and sanitized evidence reference. Hosted Linux CI cannot substitute for it.
7. Compare the claim's scope with what the evidence directly demonstrates. Record uncovered behavior and invalidation triggers.
8. Report findings without modifying files, changing PR metadata, rerunning workflows, or merging.

## Status rules

- `PASS`: direct evidence supports the complete stated claim on the exact SHA and required environment.
- `FAIL`: direct evidence demonstrates a contract violation.
- `MISSING`: a required artifact, run, job or acceptance result is absent.
- `UNKNOWN`: available evidence cannot decide the claim.
- `BLOCKED`: a named dependency prevents verification.
- `NOT_APPLICABLE`: the acceptance item does not apply; state why.

Never convert `SKIPPED`, absent, stale or `NOT_APPLICABLE` into `PASS`. A green workflow does not imply every job or product behavior passed.

## Output contract

For each claim, report:
- claim and scope;
- repository and exact candidate SHA;
- evidence source and tested SHA;
- workflow / Run ID / job conclusions, where applicable;
- status;
- what the evidence proves;
- what it does not prove;
- unresolved contradiction or missing evidence;
- invalidation trigger.

Do not update `.agent-memory/evidence/index.md` automatically. Produce a proposed evidence entry; a separate maintainer action decides whether to record it.
