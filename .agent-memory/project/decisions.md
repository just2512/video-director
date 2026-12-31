# Sourced Project Decisions

All entries below are `VERIFIED` as explicit policy/decision text in the cited documents at initialization base commit `4b67a032ec3f19ea49961308e5171f331106826e`. They are not claims that the corresponding runtime feature is complete.

## D-001 — FilmDocument is the only timeline authority

- Decision: after initialization, `film.html` / FilmDocument is the only writable film timeline authority.
- Rationale: prevent competing timeline state and revision divergence across Director, Edit, Screening, Color and plugins.
- Source: `docs/video-director-capability-enhancement-plan.md`, section 2.1; `docs/video-director-capability-enhancement-contract.md`, section 2.
- Revalidation trigger: any schema, storage, timeline, editor or renderer architecture change.

## D-002 — Reuse before replacement

- Decision: inventory and reuse existing Studio, FilmStore, Runtime, Renderer, Asset Catalog, Manifest, snapshots and migration paths before adding or replacing components.
- Rationale: the project must be enhanced without duplicating working capabilities.
- Source: plan sections 2.4 and 3.1; contract section 1.
- Revalidation trigger: any proposed new subsystem or alternative implementation.

## D-003 — GitHub-first execution with explicit local acceptance

- Decision: source inspection, ordinary code, focused tests and hosted CI should run remotely when local machine facts are unnecessary. Windows/NTFS, actual media, FFmpeg, Chromium/Edge and private project data require local acceptance.
- Rationale: avoid wasting local execution on work CI can prove, while preserving evidence for environment-specific behavior.
- Source: contract sections 3, 6 and 7; local execution runbook.
- Revalidation trigger: changes to CI coverage, local runtime dependencies or acceptance requirements.

## D-004 — One short-lived task branch and PR integration

- Decision: freeze the current main SHA, define exclusive file ownership, use existing `work/wN-*` lanes, and integrate through small PRs to `main`.
- Rationale: isolate concurrent work and make acceptance evidence attributable to a precise change.
- Source: contract sections 4–5; `docs/parallel-execution-protocol.md`.
- Revalidation trigger: any change to branch, task ownership or integration policy.

## D-005 — Evidence is SHA-bound and status-honest

- Decision: every PASS must refer to the exact full SHA and required environment evidence; MISSING/UNKNOWN/BLOCKED/NOT_APPLICABLE must not be presented as PASS.
- Rationale: prevent stale CI and synthetic evidence from certifying newer code or untested real-world behavior.
- Source: contract section 7 and section 11.
- Revalidation trigger: any change to acceptance or reporting policy.

## D-006 — Tests that call the model-settings endpoint must restore process-level LLM provider state

- Status: `VERIFIED` for the test-isolation behavior described below; this is not a claim that the production endpoint avoids updating runtime configuration.
- Observed invariant: a test helper that calls the model-settings endpoint must restore both `llm_provider._runtime_config` and `llm_provider._provider_cache` in cleanup (`finally`) so that one test cannot affect later tests in the same Python process.
- Deterministic fallback tests that must not invoke a configured provider should explicitly isolate `get_llm()` (for example, by monkeypatching it to return `None`).
- Source task: PR [#528](https://github.com/just2512/video-director/pull/528), merged regression fix.
- Source commit: `dc3157ab22ac80b7f843f4268e3751d663bccb99`; source files: `tests/test_model_config_persistence_contract.py`, `tests/test_shotcraft_regression_pack.py`, `video_director/model_config.py`, `video_director/llm_provider.py`, and `webui/server.py`.
- Scope: Python tests in the Video Director process that exercise model-settings synchronization and provider fallback behavior.
- Evidence limitation: relevant hosted regression evidence is tied to the source PR SHA. Windows-specific skipped tests remain skipped, and referenced local reproduction materials were not independently available during the audit. This entry does not claim Windows acceptance or a production runtime defect.
- Naming precision: the original test name `test_model_config_endpoint_does_not_leak_llm_runtime_config` overstates what its assertion proves; because the helper restores state before the assertion, it verifies helper cleanup/test isolation, not that the production endpoint leaves runtime state unchanged.
- Revalidation / invalidation trigger: re-check if provider state becomes request-scoped, the settings endpoint synchronization path changes, or the test helper/provider isolation mechanism is replaced.
