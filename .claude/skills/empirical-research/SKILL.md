---
name: empirical-research
description: Investigate technical claims, repository behavior, regressions, dependencies, and implementation choices using reproducible evidence. Use before architecture decisions, root-cause claims, performance claims, external-project comparisons, or declaring acceptance.
---

# Empirical Research

## Objective

Replace intuition and documentation-only reasoning with reproducible evidence from the exact repository revision and the environment where the behavior occurs. Research must distinguish observed facts, inference, and unknowns.

## Evidence hierarchy

Use the strongest evidence appropriate to the claim:

1. Reproduced behavior on the exact target SHA and declared environment.
2. Direct source/runtime traces, logs, measurements, and captured artifacts tied to that SHA.
3. Focused tests that exercise the relevant behavior, plus their exact run result.
4. CI results tied to the exact PR head SHA.
5. Source inspection and dependency/API contracts.
6. Documentation, issue descriptions, comments, and assumptions.

A lower level may guide investigation but cannot substitute for a higher level when the claim requires runtime proof. A passing unit test does not prove Windows filesystem behavior, real media decoding, actual MP4 playback, or local Claude Code skill loading.

## Research protocol

1. **Freeze identity:** record repository, branch, full 40-character HEAD SHA, dirty state, relevant PR head SHA, and environment/version.
2. **Define the claim:** state the observable behavior, expected behavior, actual behavior, and scope.
3. **Establish a baseline:** inspect current implementation and existing tests before proposing a fix. Search history, callers, configuration, and failure paths.
4. **Reproduce:** use the smallest safe fixture or command that demonstrates the behavior. Do not use synthetic evidence to claim real-user or real-media behavior.
5. **Trace causality:** follow input → parsing/validation → state transition → side effects → output. Identify the first incorrect transition, not merely the last visible symptom.
6. **Compare alternatives:** measure or test viable options against the same input, environment, and acceptance criteria. Record why the selected option wins.
7. **Implement narrowly:** change only owned files and add a regression test that fails before the fix and passes after it.
8. **Re-run on final SHA:** repeat focused tests and relevant CI after the final code change. Old-SHA evidence is stale.
9. **Report honestly:** separate PASS, FAIL, MISSING, UNKNOWN, BLOCKED, and NOT_APPLICABLE. Never convert skipped, unavailable, or untested behavior into PASS.

## Measurement discipline

- State input size, fixture provenance, hardware/runtime, warm/cold state, repetitions, and measurement method for performance claims.
- Report raw values and relevant variance; do not cherry-pick a best run.
- Separate synthetic benchmarks from real project/media workloads.
- For comparisons, keep inputs and environments equivalent.
- Do not infer root cause from correlation alone.

## External research and reference projects

- Pin the external repository, release, commit SHA, file path, and license metadata before relying on implementation details.
- Inspect source and tests; do not infer capability from README claims or screenshots alone.
- Treat reference projects as sources of ideas or reusable modules, not authority over Video Director's architecture or scope.
- Verify compatibility with FilmDocument, revision semantics, Windows paths, project locks, and the existing renderer before adopting code.

## Local-only evidence

Use local Claude Code / Windows execution when the claim depends on private project data, NTFS behavior, file locks, reparse points, local fonts/LUTs, actual FFmpeg/FFprobe, Edge/Chromium media decoding, real MP4 playback, or local skill discovery/loading. If local execution evidence is unavailable, mark the result UNKNOWN or MISSING and provide the exact command needed; do not claim it ran.

## Required report

For each material finding, record:
- Repository and full tested SHA
- Claim and expected/observed behavior
- Environment and reproduction command
- Evidence location and test/CI run identifiers
- Root cause, or explicit unresolved hypotheses
- Fix and regression test
- Remaining risks and unverified environments
- Status using the repository's allowed labels

## Authoritative references

- `docs/video-director-capability-enhancement-contract.md`
- `docs/claude-code-local-execution-runbook.md`
- Relevant source code and tests for the claim under investigation
