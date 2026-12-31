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
