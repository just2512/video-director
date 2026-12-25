# Claude Code instructions for video-director

@AGENTS.md

Before any implementation, test-only modification, delegation, review, or integration:
1. Read `docs/parallel-execution-protocol.md` in full.
2. Treat it as a mandatory repository constraint for all new work.
3. Never self-assign a task without a frozen main SHA, exclusive file ownership, no-touch list, dependencies, and task card.
4. The repository owner may coordinate and self-review a task; optional second-agent read-only review is not a required approval gate.
5. Use short-lived `work/wN-*` branches and PR-only integration to `main`.
6. Preserve failing evidence and all acceptance thresholds. Do not close Windows/media-dependent tasks until required local acceptance is recorded.

## Active dual-line execution

This repository is maintained by one owner. Do not wait for the owner to repeatedly ask for status or the next step.

- At session start, inspect the local worktree and reconcile open GitHub Issues, PRs, branches, and Actions runs.
- When any task or relevant CI run is active, automatically start one `/loop 5m /parallel-watch` using the `parallel-watch` skill. Do not ask the owner to start it, and do not create duplicate loops.
- Own local Windows/real-media reproduction and acceptance while monitoring remote GitHub work and Actions status in parallel.
- When one lane is waiting, take the next unblocked task with disjoint file ownership. Continue through implementation, focused tests, exact-SHA hosted CI, and integration; don't stop after a progress summary.
- Keep the PR task record's LOCAL_LANE_STATUS, REMOTE_LANE_STATUS, FINAL_CANDIDATE_SHA, and NEXT_ACTION current at state transitions.
- Stop only when no actionable task or relevant run remains, or all remaining work has a concrete external/user-only blocker. Never invent scope to keep working.
- Local monitoring runs only while this Claude Code session is alive. GitHub Actions continues independently; resume local monitoring when the session returns.

The detailed operating procedure is `.claude/skills/parallel-watch/SKILL.md`.

When a required task field or ownership boundary is missing, stop and report the missing prerequisite. Do not infer permission from an old branch, issue description, or earlier conversation.

## Personal-use enhancement and mandatory session wrapper

For all work within the OpenFilm capability enhancement scope, read:
- `docs/video-director-capability-enhancement-plan.md`
- `docs/video-director-capability-enhancement-contract.md`
- `docs/claude-code-local-execution-runbook.md`

Use `pwsh -NoProfile -ExecutionPolicy Bypass -File .\tools\Invoke-ClaudeCodeRun.ps1` to start every repository Claude Code session. Do not start a bare Claude Code process. The wrapper is responsible for pre-run/post-run merged-local-branch cleanup and per-run temporary-directory cleanup. Verify its output before reporting completion.

At every session start and end:
- Fetch `origin` with prune and compare local branches against the latest `refs/remotes/origin/main`.
- Delete every local branch that is provably merged and not protected; preserve any dirty/unmerged branch and explain why it cannot safely be deleted.
- Do not run `git clean`, `git reset --hard`, bulk stash, or remove user files to make the tree appear clean.
- Do not leave temporary logs, test exports, screenshots, patches, or debug files from this run in the repository or OS temp directory.
- Follow GitHub-first execution. Local Claude work is limited to real Windows/data/media/build acceptance that hosted CI cannot establish.

## Bounded task-batch execution

Follow [docs/parallel-execution-protocol.md](docs/parallel-execution-protocol.md) for all repository work. In addition:

1. The execution unit is a bounded task batch, not an individual PR.
2. At batch start, read the current main SHA, the six-domain enhancement plan, open PRs, outstanding defects, task dependencies and CI status.
3. Recover and continue existing work before creating new tasks or PRs.
4. Classify work as independent, dependent or blocked.
5. Parallelize only independent file ownership; one integration worker owns shared files and coupled modifications.
6. A worker does not automatically require its own PR; tightly coupled work may be integrated by the same worker.
7. Local Claude continuously reads, implements, tests, repairs and submits complete delivery batches.
8. If one lane blocks, continue unrelated tasks.
9. After a complete batch, publish exact SHA, diff, test evidence, CI run IDs and unresolved issues.
10. Never merge `main` automatically; wait for explicit user merge authorization.
11. After authorization and merge, verify the new main SHA and the required exact-main gates.
12. Preserve failures and distinguish `PASS`, `REJECT`, `MISSING` and `UNKNOWN`.
13. Reserve human intervention for actual missing data, architecture decisions, destructive operations and unresolved blockers, not routine implementation steps.
