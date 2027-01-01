# Project Constraints

**Status:** `VERIFIED` as repository policy text at initialization base commit `4b67a032ec3f19ea49961308e5171f331106826e`. This verifies the cited policy documents, not runtime enforcement by every code path.

## Product scope

- This is a personal local-use project.
- Capability enhancement scope is limited to Edit, Screening, Color, Project History, Asset Graph, Plugin Host, and necessary FilmDocument migration/infrastructure defined by the authoritative plan.
- Do not add accounts, cloud collaboration, public sharing, community/marketplace, commercial multi-tenancy, or unrelated AI features without explicit authorization.
- Reuse existing Video Director capabilities before adding replacements. OpenFilm modules may be selectively ported only after proving a gap and adapting them to this repository's contracts.

## Data authority

- After project initialization, `film.html` / FilmDocument is the sole authoritative editable and renderable film timeline.
- CompositionIR remains a Director planning / legacy migration input; it must not become a second writable timeline.
- Persistent film edits must use stable IDs and revision-checked FilmDocument operations or equivalent transactions.
- AI output is a proposal; it must not mutate the authoritative document before confirmation.
- Review metadata may be stored separately, but it must not duplicate the timeline.
- Plugins must not bypass FilmDocument, project locks, revision checks, or path safety.

## Rendering and assets

- Preview, Screening, Color and final render must refer to the same project revision and verifiable resource snapshot.
- Referenced scene files, scripts, styles, fonts, LUTs, media and review state must be accounted for in project history/dependency closure as required by the contract.
- Do not treat caches, logs, arbitrary renders or unrelated files as film dependencies by default.
- Missing resources, stale revisions and invalid document states must fail closed; do not silently substitute content or claim parity without evidence.

## Execution boundaries

- Follow the current repository `AGENTS.md`, `CLAUDE.md`, parallel execution protocol, capability enhancement contract, plan and local runbook. If this memory conflicts with them, the authoritative repository files win.
- GitHub is preferred for source inspection, code changes, tests and hosted CI when local machine facts are unnecessary.
- Windows, NTFS/reparse points, actual FFmpeg/Chromium/Edge behavior, real media, local storage and private historical projects require the local acceptance specified by the runbook.
- One active writer per file. Every task records exact baseline SHA, owned files, no-touch files, dependencies and acceptance conditions.
- Use short-lived `work/wN-*` branches and PR integration to `main`; do not create a second integration path.
- PASS evidence must match the exact full commit SHA. A skipped, missing, stale or not-applicable check is not a PASS.
- Never overwrite user data, secrets, private media or local project storage to obtain a test result.

## Destructive and cleanup operations

- Never use `git clean -fdx`, `git reset --hard`, forced deletion of unmerged branches, or bulk deletion of worktrees.
- Follow `tools/Invoke-ClaudeCodeRun.ps1` and the repository cleanup script for local Claude Code sessions and branch/temp cleanup.
- Preserve dirty, locked, active or uncertain worktrees and report the exact blocker.
- Do not automatically delete memory history or evidence.
