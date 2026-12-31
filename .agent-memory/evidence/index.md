# Evidence Index

Evidence is recorded by exact claim and exact tested commit. The entries below do not certify later commits.

## Rules

- Record exact 40-character tested commit SHA, workflow/run ID, conclusion, required jobs and source URL.
- Record local acceptance separately: OS/environment, command, tested SHA, result, sanitized evidence location and limitations.
- Keep hosted CI and local acceptance as distinct evidence lanes.
- A newer commit invalidates the prior SHA's direct certification unless the relevant checks are rerun or the contract explicitly proves applicability.
- A skipped/path-filtered job is not PASS. `NOT_APPLICABLE` must include a reason.
- Never store API keys, credentials, private media, personal absolute paths or raw private project data.

## Entry template

```yaml
- id: <unique-id>
  status: PASS|FAIL|MISSING|UNKNOWN|BLOCKED|NOT_APPLICABLE
  claim: <specific behavior actually verified>
  tested_sha: <40-character commit SHA>
  evidence_type: hosted-ci|local-windows|browser|media-render|unit-test|static-inspection
  workflow: <workflow name or null>
  run_id: <GitHub Actions run ID or null>
  command: <exact command or null>
  environment: <sanitized environment description>
  source_url: <GitHub URL or controlled evidence reference>
  limitations: <uncovered behavior>
  verified_at: <ISO-8601 timestamp>
```

## Recorded evidence

### E-001 — Parallel governance task-card validation

- Status: `PASS` for the Parallel governance workflow only.
- Tested SHA: `beeb7353b4c6a49d4e2973ad725c22fb977c1752`.
- Workflow: Parallel execution governance; event: `pull_request_target`.
- Successful runs: [52984180594](https://github.com/just2512/video-director/actions/runs/52984180594), [52984276970](https://github.com/just2512/video-director/actions/runs/52984276970), [52984287101](https://github.com/just2512/video-director/actions/runs/52984287101).
- Each run completed successfully; the single `Parallel governance` job and its task-card/branch/acceptance validation step succeeded.
- Historical first run [52984097610](https://github.com/just2512/video-director/actions/runs/52984097610) failed because required task-card fields were absent. The task card was corrected and the later runs passed on the same SHA; the failure remains part of the audit trail.
- Scope: validates PR task-card / branch governance metadata on the stated SHA.
- Limitations: does not run application tests, prove memory correctness, validate runtime behavior, or provide Windows/browser/real-media acceptance. It is not evidence for any later SHA.
- Verified: 2026-12-31.

## Local acceptance

No local Windows, browser, FFmpeg, real-media or private-project acceptance is recorded by this initial memory foundation.
