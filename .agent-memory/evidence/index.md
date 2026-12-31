# Evidence Index

This index is intentionally initialized empty. It does not invent or inherit PASS results from historical conversation summaries.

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

## Initial entries

None. Initial memory creation is not runtime acceptance.
