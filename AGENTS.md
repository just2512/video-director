# Agent instructions for video-director

Before editing a film project, read [docs/FILM_AGENT_MANUAL.md](docs/FILM_AGENT_MANUAL.md).
- For MCP use, register python -m video_director.agent_gateway.mcp_server once; it exposes both Director tools and film.* timeline tools. Follow docs/agent-access.md for the revision-checked film.status → film.initialize (when needed) → film.edit → film.validate → film.look → film.render loop.

- When `film.html` exists, it is the authoritative edit timeline. Do not create a second timeline or silently write changes back to CompositionIR.
- Preserve stable clip IDs, original media files, and unrelated HTML text/comments.
- For programmable HTML scenes, implement `window.film.frame(t)` and expose required resource readiness through `window.film.ready`.
- Use only local project resources for a renderable scene. External network dependencies are blocked during deterministic render and look.
- After meaningful edits run `python -m video_director film validate --project-id PROJECT_ID`, then `python -m video_director film look --project-id PROJECT_ID`. Inspect the generated contact sheet and run `python -m video_director film render --project-id PROJECT_ID` for final delivery.
- Respect revision conflicts and locked tracks. Never bypass document validation to force an edit through.

## Mandatory local + remote parallel execution policy

**Before any code edit, test-only change, review, or task delegation, read and follow [docs/parallel-execution-protocol.md](docs/parallel-execution-protocol.md).** This is a repository-level operating constraint, not optional advice. If this file conflicts with an older dated execution note, the protocol linked above takes precedence for all new work.

Required behavior for every agent and developer:

1. Do not start implementation until the current `origin/main` SHA, task owner, exact `OWNED_FILES`, `NO_TOUCH`, dependencies, and acceptance conditions are recorded in the task card.
2. Use a short-lived `work/wN-*` branch created from the same frozen current-main SHA as the batch. Integrate only through a small PR to `main`; do not push feature work directly to `main`.
3. One file has one active implementation owner. Read-only review may be parallel; competing edits to the same file are prohibited.
4. Keep local and remote workspaces isolated. Never reset, clean, overwrite, or cherry-pick over another owner's uncommitted work. The local developer must report dirty paths before remote ownership is assigned.
5. This is a single-maintainer repository: the repository owner may coordinate and perform the final self-review. A separate read-only review by another agent/session is optional for high-risk changes and is not a merge prerequisite.
6. Bind every test result to the exact tested commit SHA and retain failures. Never delete, skip, xfail, or weaken tests to obtain a pass.
7. Linux-hosted CI does not prove Windows, FFmpeg, Chromium/Edge, actual MP4, local-storage, or production-media behavior. Required local acceptance must be recorded; otherwise the task remains MISSING/BLOCKED and the Issue stays open.
8. Do not read, upload, or commit local secrets, model configuration, user storage, or production media. Hosted CI uses GitHub-hosted runners only.
9. Never declare a task ACCEPTED or close its Issue based only on a commit, merged PR, green scoped job, or stale SHA. Follow the final-SHA and local-acceptance gates in the protocol.
10. During active work, Claude Code must monitor local state and remote GitHub PR/Actions state as two concurrent lanes. Start one `/loop 5m /parallel-watch` using `.claude/skills/parallel-watch/SKILL.md`, advance the next unblocked action while another lane waits, and update the shared task record on state changes. Do not wait for repeated user prompts or create duplicate scheduled jobs.

For code changes, reviewers, and remote coding agents: if the required task card or ownership boundary is missing, stop implementation and return the missing fields instead of guessing.

## Personal project enhancement scope and mandatory cleanup

For the OpenFilm capability enhancement work, read these in order before implementation:
1. `docs/video-director-capability-enhancement-plan.md`
2. `docs/video-director-capability-enhancement-contract.md`
3. `docs/claude-code-local-execution-runbook.md`

The project is for the maintainer's personal local use. Do not add sharing, accounts, cloud collaboration, community/marketplace, commercial multi-tenant, or unrelated features. Existing FilmDocument is the only timeline authority. Reuse existing Video Director capabilities before adding code; direct reuse/porting of suitable OpenFilm modules is allowed when adapted to this repository's contracts.

**Every Claude Code session must start and finish through** `tools/Invoke-ClaudeCodeRun.ps1`. It performs fetch/prune, safely removes local branches proven merged into the latest `origin/main`, isolates this run's temporary directory, and repeats cleanup after Claude exits. Do not invoke bare `claude` for repository work. Never use `git clean -fdx`, `git reset --hard`, or delete unmerged branches. If dirty user changes prevent safe deletion, preserve them and report the exact blocker.
