# Parallel Local + Remote Execution Protocol

**Repository:** `just2512/video-director`  
**Status:** Active policy for all new work after adoption  
**Prepared against observed main SHA:** `d8de748219be28b81c1ac68bbb5766f9160bbdd8` (2026-11-27)  
**Policy branch:** `work/w0-parallel-local-remote-governance-20261128`

This document is the authoritative operating protocol for new local/remote parallel work. It supersedes conflicting procedural instructions in older dated sections of `execution-ledger.md` and `parallel-workstreams.md`. Historical run records remain historical evidence and are not silently rewritten.

## 1. Operating model

Use two independent execution lanes and one controlled integration lane:

1. **Local lane:** reproduce and characterize issues that depend on the user's Windows environment, actual media, installed codecs, browser behavior, local storage, credentials, or production project data. The local owner supplies evidence and performs acceptance that hosted Linux cannot establish.
2. **Remote lane:** an independent cloud workspace/agent owns only the assigned files and contracts, implements isolated fixes, adds or updates focused tests, and runs the relevant GitHub-hosted checks.
3. **Integration lane:** the repository maintainer freezes the baseline, assigns exclusive file ownership, checks dependencies, reviews the diff and evidence, controls PR integration, and ensures final-SHA acceptance. The same maintainer may own and coordinate a task in this single-maintainer repository.

GitHub Actions is the automated test and evidence lane, not a substitute for local Windows or production-media acceptance.

### 1.1 Active dual-lane monitoring

This is an active execution model, not a queue that waits for the maintainer to repeat instructions.

- **Claude Code local session is the local executor and cross-lane coordinator.** It owns local Windows reproduction and real-environment acceptance, and it continuously reconciles remote GitHub branch, PR, and Actions state while work is active.
- **GitHub is the shared state and code channel.** Branches and commits carry code; PR task cards carry ownership, exact SHAs, local/remote lane status, evidence, blockers, and the next action. Both sides must update the same task record when a state changes.
- **GitHub Actions is the hosted acceptance lane.** Push/PR events trigger the relevant checks automatically. Results are accepted only for the exact commit SHA being considered.
- Local and remote work proceed concurrently when their file ownership is disjoint. If one lane is waiting on CI or environment access, the coordinator advances the next unblocked action in the other lane instead of idling.
- The local Claude Code session checks local dirty state, active test/build processes, Windows/browser/media acceptance, open Issues/PRs, remote branches, and Actions runs. It routes failures to the owner of the failing paths and continues with other unblocked tasks.
- The monitor updates GitHub task state only on meaningful transitions; it must not spam comments or manufacture work to keep itself busy.

During an active delivery session, Claude Code starts one in-session `/loop 5m /parallel-watch` monitor and keeps it active while actionable work or relevant CI remains. Do not create duplicate loops, cron jobs, or scheduled reminders. If the local session is closed, GitHub Actions continues, but local state cannot be inspected until Claude Code reconnects.

Use the repository skill [`.claude/skills/parallel-watch/SKILL.md`](../.claude/skills/parallel-watch/SKILL.md) as the operational checklist. Its monitor is bounded by Claude Code's local loop/session limits; it is not a permanently running daemon.


## 2. Roles and lightweight controls

| Role | Responsibilities | Must not |
|---|---|---|
| Local issue owner | Reproduce real-environment behavior; collect sanitized logs, request/response headers, media profile and exact local commit; run required Windows/browser/media acceptance | Push uncommitted local changes into another owner's branch; upload production media or secrets without explicit authorization |
| Remote implementation owner | Work in an isolated cloud clone/workspace; implement only assigned paths; add focused regressions; report exact commit and CI runs | Touch files owned by the local lane or another remote task; change acceptance thresholds; merge its own PR |
| Repository maintainer / integration coordinator | Freeze the current main SHA; maintain task register and file ownership; resolve dependencies; inspect the complete diff and evidence; manage PR integration | Merge while required CI or local acceptance is failing or missing |
| Optional read-only reviewer | When risk warrants, inspect the diff, business contract, failure mode, and test adequacy; report findings without editing owned files | Become a mandatory external approval dependency for routine work |
| GitHub Actions | Run hosted tests against an exact commit SHA and retain test logs/artifacts | Read local files, local storage, local model configuration, or developer credentials |

This is a single-maintainer personal repository. The repository owner may be both task owner and integration coordinator; no third-party collaborator or GitHub approval is required. When a remote agent implements a task, the repository owner remains responsible for inspecting the final diff, checking evidence, and deciding whether to merge. A separate read-only review by another agent/session is optional for high-risk changes, not a merge gate.

## 3. Baseline and task creation

Before each batch:

1. Fetch the latest `origin/main` and record the full 40-character SHA. Do not reuse a baseline from an earlier chat, task, or ledger entry.
2. The local owner records `git status --short`, current branch, local HEAD, staged paths, unstaged paths, and untracked paths. Do not expose secrets or private media.
3. The coordinator compares the local changed-path list with the proposed remote ownership list.
4. Create every task branch from the same frozen current-main SHA. Record that SHA in the task card.
5. Do not start a remote implementation task until its owned paths and no-touch paths are explicit and non-overlapping.

A later advance of main does not change the original task baseline silently. If a task branch must be updated, record the new base/merge commit, inspect the complete diff again, and rerun all affected checks against the new exact head SHA. Previous PASS evidence does not carry forward.

The observed baseline in the header is the main SHA used to prepare this protocol branch. It is not a permanent baseline and must not be reused for future tasks after this policy PR is merged.

## 4. Branch and PR policy

**One integration channel: short-lived task branch + lightweight PR to `main`.**

- `main` is the only integration/release branch.
- Branch names must preserve the existing CI lane prefixes:
  - `work/w1-<issue-or-topic>` — generation durability
  - `work/w2-<issue-or-topic>` — timeline transactions and browser interactions
  - `work/w3-<issue-or-topic>` — lifecycle, media, rendering and QC
  - `work/w4-<issue-or-topic>` — project home/create UX
  - `work/w5-<issue-or-topic>` — settings and credential safety
  - `work/w6-<issue-or-topic>` — GitHub Actions and execution governance
  - `work/w7-<issue-or-topic>` — shared shell/navigation
  - `work/w8-<issue-or-topic>` — Shotcraft browser UX
- Open a Draft PR while implementation is active. Mark it ready for review only when the task owner has supplied its exact commit SHA, focused test results, and remaining limitations.
- Every task PR targets `main`, describes its exclusive file scope, and links its Issue/task card.
- Merge after the maintainer has inspected the complete diff and evidence, and required owner-lane CI, local acceptance, and integration gates pass on the exact PR head SHA. Use a small, task-scoped PR; do not combine unrelated fixes.
- Do not directly push completed feature branches into `main`, create ad-hoc path-scoped synthetic main trees, or use a second integration mechanism.
- Delete a short-lived branch only after the PR is merged and its final evidence is recorded.

### Historical PRs and stale branches

PR #122 and PR #127 are historical reference material only for new work. Their branch histories were observed to be 85 commits behind current main when this protocol was prepared. Do not check them out as a new task base, rebase them wholesale, merge them, or assume their historical CI results apply to current main. Extract only a specific issue description, diagnostic finding, or patch concept, then recreate any needed implementation as a new task branch from the latest main. This rule does not close or otherwise alter those PRs.

Before opening work for an Issue that already has another open PR or active branch, inspect that work first. Do not create duplicate implementation lanes for the same acceptance target.

## 5. File ownership and collision control

Each active task card must contain:

- `OWNED_FILES`: exact paths the owner may modify.
- `NO_TOUCH`: exact protected paths and all other files by default.
- `SHARED_CONTRACTS`: any cross-module API, schema, revision, persistence, provider, lock, or project-authority contract affected.
- `DEPENDENCIES`: tasks/contracts that must be reviewed first.
- `ACCEPTANCE`: business behavior and tests required to close the task.

Rules:

1. One file has at most one active implementation owner at a time. Multiple agents may review it read-only.
2. Tests are owned explicitly too. A test-only task must not change production code unless a separately reviewed scope change is approved.
3. Shared contracts have one named writer at a time. The coordinator must approve any ownership transfer before a second task edits the same contract.
4. If a defect spans multiple files, assign one owner per file or create one cohesive owner task. Do not let parallel agents independently modify the same cross-file behavior.
5. Generated bundles must be rebuilt from their authoritative source and included only when the task owns that generated output. Never hand-edit generated output to evade source ownership.
6. The default no-touch set includes local user data, model configuration, API credentials, real production media, and unrelated dirty working-tree files.

## 6. Task lifecycle and status vocabulary

Use these operational states in the task register:

| State | Meaning | Exit condition |
|---|---|---|
| INTAKE | Issue captured; evidence or scope incomplete | Problem and expected behavior are written |
| READY | Baseline, owner, file locks, dependencies and acceptance are explicit | Task branch created from recorded SHA |
| ACTIVE_LOCAL | Local reproduction or fix is in progress | Local evidence and changed paths recorded |
| ACTIVE_REMOTE | Remote implementation or focused tests are in progress | Commit pushed and focused CI started |
| REVIEW | Implementation is complete; maintainer diff/evidence check pending | Findings and required corrections recorded |
| CI_PENDING | Required hosted jobs are queued/running | Exact-head results available |
| INTEGRATION_READY | Maintainer check, owner CI and local requirements are satisfied | Maintainer approves merge |
| BLOCKED | A named external input, product decision, or evidence is missing | Blocker is resolved and documented |
| ACCEPTED | Required business behavior and all applicable gates pass on final integrated SHA | Evidence ledger updated |
| CLOSED | Issue and PR are closed after acceptance | No unresolved required acceptance remains |

Use evidence labels without inventing confidence scores:

- `PASS`: directly demonstrated on the stated SHA and environment.
- `FAIL`: reproducible contract violation.
- `MISSING`: required implementation or evidence absent.
- `UNKNOWN`: current evidence cannot decide.
- `BLOCKED`: a named dependency prevents safe progress.
- `NOT_APPLICABLE`: the acceptance item does not apply, with reason.

Do not treat INTAKE, READY, a green scoped job, or a merged PR as equivalent to ACCEPTED.

## 7. Acceptance gates

### 7.1 All tasks

- State the user-visible business behavior, not just the code change.
- Preserve existing tests and assertions unless a demonstrated test defect is independently reviewed and corrected. Never delete, skip, xfail, or weaken a test to obtain green CI.
- Run the task's focused tests first; then the owning lane workflow; then the required full regression/release gates on the same final candidate SHA.
- Record full SHA, workflow name, Run ID, result, and artifact/log reference.
- Inspect the complete diff and ensure no unrelated files, generated secrets, user data, or local configuration are included.
- A retry is a new piece of evidence; preserve the earlier failure rather than replacing it with the later success.
- Do not run cost-bearing live-provider tests unless separately and explicitly authorized. Ordinary hosted CI must keep those tests disabled.

### 7.2 Windows / media / browser dependent tasks

For defects involving Windows file locks, path/case/line-ending behavior, FFmpeg, Chromium/Edge media decoding, actual MP4 playback, local proxy/network behavior, or production storage:

- GitHub-hosted Linux PASS is necessary only where the code contract has a hosted test; it is not proof of Windows or real-media acceptance.
- Require a local Windows result on the exact candidate commit, or mark the local acceptance `MISSING` / `BLOCKED`.
- Do not close the Issue or describe the whole fix as accepted while required local acceptance is missing.
- Record the environment and media characteristics without uploading private media or credentials.
- If the user cannot run local acceptance yet, keep the issue open in `INTEGRATION_READY` only when the hosted scope is complete; do not set overall `ACCEPTED`.

### 7.3 Required GitHub Actions interpretation

- Push to a correctly named `work/wN-*` branch to run its lane-specific workflow where configured.
- PRs containing application/test paths trigger the canonical full hosted regression and Studio release gate according to the workflow's current path filters.
- A path-filtered `SKIPPED` job is not a PASS. A docs-only PR is not expected to run product tests; its review should verify documentation consistency and links.
- For final acceptance, the owner-lane job, full Python/browser regression, Studio release gate, and applicable Windows-native tests must refer to the exact final candidate SHA. Re-run affected gates after any code change.
- Hosted CI must use GitHub-hosted Ubuntu/Windows runners only. No self-hosted, WSL, developer workstation, local config, or local storage in repository CI.

## 8. Issue-specific task guidance

### 8.1 Issue #131 — Roll/Trim persistence assertion

Suggested branch: `work/w2-issue131-roll-assertion`

Initial scope is test-only: `tests/test_film_studio_roll_browser.py`. The owner must first establish whether the failure is caused by float serialization, gesture-to-time conversion, or test observation timing. Do not assume the Issue's current float-format hypothesis is proven.

Acceptance must:
- Parse the persisted clip URL fragment / source range into numeric start and end values.
- Compare numeric values using a tolerance justified by the timeline frame precision and test contract; do not choose an arbitrary epsilon that masks a real frame error.
- Confirm the authoritative persisted timeline state after the specific Roll/Trim request has completed, and assert the expected revision/state.
- Preserve the existing semantic checks for clip timing, source range, and adjacent clip continuity.
- Keep the production code untouched unless a separate reproducible product defect is demonstrated and separately authorized.
- Run the focused Roll/Trim browser test and the W2 lane. For an intermittent failure, use independent test processes and retain every run's outcome; a 20-run repeat may be used as a stability batch, but does not replace the full W2 gate.

### 8.2 Issue #124 — H.264 MP4 Range response investigation

Suggested branch after duplicate-work check: `work/w3-issue124-media-range`

Phase 1 is read-only code audit plus isolated tests. Do not change production Range behavior until the local controlled A/B evidence is available and matches the endpoint under investigation.

The audit must distinguish at least:
- Studio media endpoint: `Handler._film_document_api()` in `webui/server.py`.
- Render media endpoint: `_RenderHTTPHandler.do_GET()` in `video_director/film_render.py`.
- Generic whole-file routes, which are not interchangeable with those media endpoints.

Test the applicable Range contract, including:
- `bytes=0-`, `bytes=N-`, suffix ranges, single-range parsing, malformed/multi-range policy, unsatisfiable ranges, empty files and boundaries.
- Valid ranges return `206`; unsatisfiable ranges return `416` with `Content-Range: bytes */<size>`.
- `Content-Range` uses the actual inclusive end byte (`size - 1` at EOF); `Content-Length` equals the number of bytes actually sent.
- `Accept-Ranges: bytes`, GET/HEAD consistency, correct seek/file-pointer behavior, early client disconnect handling, and streaming behavior for large files.
- Browser requests that fetch tail ranges (for example MP4 metadata at the end of a file) are not assumed to be equivalent to a whole-file 200 response.

Local A/B must use the same media, project, endpoint and browser channel, changing only the diagnostic Range behavior. Retain sanitized request/response headers, status, requested byte interval, actual payload length, browser network failure and console details. A successful whole-file route does not prove the product media endpoint is correct.

Only after the A/B evidence identifies a reproducible handler defect may a production fix be authorized. Final acceptance requires the relevant endpoint's regression, the isolated real-media project flow, full hosted regression, Studio gate, and local Windows/browser verification. Keep the Issue open while required evidence is missing.

## 9. Task card template

Copy this for every local or remote task:

```text
TASK_ID:
ISSUE:
TITLE:

BASE_SHA:                         # full 40-character main SHA
LOCAL_HEAD:
LOCAL_BRANCH:
LOCAL_STATUS_PATHS:
TASK_BRANCH:
OWNER: LOCAL / REMOTE
OWNER_IDENTITY: (human login or distinct agent/session identifier)
INTEGRATION_COORDINATOR: (repository maintainer; may be the same person as OWNER_IDENTITY)
LOCAL_LANE_STATUS: NOT_STARTED / ACTIVE / BLOCKED / PASS / FAIL / MISSING / NOT_APPLICABLE
REMOTE_LANE_STATUS: NOT_STARTED / ACTIVE / CI_PENDING / BLOCKED / PASS / FAIL / NOT_APPLICABLE
NEXT_ACTION: (one executable next action or exact external blocker)

PROBLEM:
REPRODUCTION_EVIDENCE:
EXPECTED_BEHAVIOR:

OWNED_FILES:
NO_TOUCH:
SHARED_CONTRACTS:
DEPENDENCIES:

FOCUSED_TESTS:
OWNER_LANE_CI:
FULL_REGRESSION:
STUDIO_RELEASE_GATE:
LOCAL_ACCEPTANCE: PASS / FAIL / MISSING / BLOCKED / NOT_APPLICABLE

IMPLEMENTATION_SHA:
FINAL_CANDIDATE_SHA:
CI_RUN_IDS:
REVIEW_RESULT:
UNRESOLVED_ITEMS:

STATUS:
DELIVERABLES:
- Root-cause report
- Changed-file list
- Commit SHA
- Focused test output
- Hosted CI Run IDs and artifact links
- Local environment evidence, where required
- Maintainer self-review result; optional second-agent review findings if used
- Known limitations and remaining blockers
```

## 10. Integration and closure

1. The task owner opens or updates its task PR against `main`.
2. The repository maintainer inspects the complete final diff, test evidence, local acceptance, and unresolved items. A second-agent read-only review may be requested for high-risk changes but is optional.
3. The maintainer confirms file ownership, dependencies, and acceptance gates.
4. If main advanced after the task's base SHA, update the task branch deliberately; inspect the new full diff and rerun every affected gate on the new exact SHA.
5. Merge the small PR to main only after required gates pass. Do not enable automatic merge for a task whose required local acceptance is still missing.
6. After merge, record the merge SHA and rerun/confirm the main-branch gates required by the workflow policy. Update `execution-ledger.md` with the final SHA, Run IDs, PASS/FAIL/MISSING state and local acceptance status.
7. Close the Issue only when every required acceptance item is PASS. Otherwise leave it OPEN and record the exact missing evidence or blocker.

**No false closure:** a code commit, a PR merge, a green Linux job, or a test-only change alone does not prove the user-visible defect is fixed in the user's Windows/production environment.

## 11. Repository-level enforcement and agent entry points

This protocol is wired into the repository's normal agent and PR entry points:

| Entry point | Consumer | Required behavior |
|---|---|---|
| `AGENTS.md` | Coding agents that support repository agent instructions, including OpenCode/Codex-style agents | Mandatory read of this protocol before code changes, tests, reviews or delegation |
| `CLAUDE.md` | Claude Code | Imports `AGENTS.md` and repeats the mandatory protocol gate |
| `.github/copilot-instructions.md` | GitHub Copilot coding/review agents | Requires this protocol and the same ownership/acceptance rules |
| `.github/pull_request_template.md` | Every new PR | Captures baseline SHA, owner, maintainer, owned/no-touch paths, tests and local acceptance |
| `.github/workflows/parallel-governance.yml` | Pull requests targeting `main` | Checks lane branch naming, target branch, task-card fields, full baseline SHA, task-branch identity, and required acceptance metadata |

These files are intentionally concise entry points; the full contract remains this document. Any coding agent that does not automatically load the repository instructions must be given an explicit instruction to read this document before acting. Local developers must update their checkout after this policy PR is merged so their local agents see the same `AGENTS.md` and `CLAUDE.md` instructions as remote agents.

### Required `main` branch rules

A workflow status check is only advisory until repository rules require it. The repository owner must verify/configure the `main` branch protection or repository ruleset with at least:

1. Require a pull request before merging; use PRs as the change log and acceptance record.
2. Require the `Parallel governance` status check.
3. Do not require human approval counts; the repository owner performs the final self-review.
4. Require all review conversations to be resolved.
5. Block force pushes and branch deletion.
6. Keep `Do not allow bypassing the above settings` enabled so the sole maintainer also follows the PR and required-check gates. If a broken check requires recovery, the owner can explicitly edit the branch rule in Settings; do not make bypass the normal merge path.

The `Parallel governance` check must first complete on a PR so GitHub can offer it as a required status check. Before enabling the rules, confirm the exact check name shown by GitHub Actions.

**Configuration evidence must be recorded.** Do not claim branch protection is active until the repository Settings page or an authorized GitHub API read confirms the saved rule. During preparation of this protocol, the rulesets read returned an empty list, while the branch-protection endpoint was not accessible to the connected integration (403). Therefore the actual `main` protection state is `UNKNOWN`, not PASS or FAIL. This is an explicit repository-owner activation item; do not confuse agent instructions and CI validation with GitHub server-side merge enforcement.

### Limits of enforcement

- Agent instruction files guide compliant local and remote agents; they cannot technically prevent a person or an agent that ignores repository instructions from editing files.
- The governance workflow validates PR metadata and task acceptance fields; it does not replace the maintainer's diff review, product tests, local Windows acceptance, or the required GitHub branch rule.
- If branch protection is unavailable or disabled, keep the governance check visible and treat any merge that bypasses the stated review/gates as a policy violation.

## 12. Mandatory per-session local branch and temporary-file cleanup

For every Claude Code repository session, the local owner must use `tools/Invoke-ClaudeCodeRun.ps1` (see [Claude Code Local Execution Runbook](claude-code-local-execution-runbook.md)). A bare `claude` invocation is not the repository workflow.

### Before Claude Code starts

1. Run `git fetch origin --prune`.
2. Run `tools/cleanup_merged_local_branches.ps1 -Remote origin -BaseRef refs/remotes/origin/main -Apply`.
3. Verify the current branch, HEAD and dirty paths. Only branches whose commit is an ancestor of the fetched `origin/main` may be removed.
4. Preserve dirty or unmerged branches. Do not reset, stash, clean, or delete user changes to force a clean branch list.

### When Claude Code exits

1. Repeat fetch/prune and merged-local-branch cleanup.
2. Verify the remaining local branches with `git branch --merged refs/remotes/origin/main`.
3. The run wrapper must keep its temp root inside the repository (`<repo-root>\.claude\tmp\video-director-claude-runs\<run_id>`), redirect `TEMP`/`TMP`/`TMPDIR` to the repository temp root before dot-sourcing helpers or writing anything, and fail closed on cross-drive, out-of-repository, or reparse/symlink paths. It must remove the unique run temp created for that session in a `finally` block and restore the caller's TEMP/TMP/TMPDIR environment variables.
4. Report deleted branches, physically removed worktrees, retained worktrees/branches with reasons, run-temp path, `CleanupStatus`, cleanup exit code and any remaining files.

### Safety and interpretation

- Managed worktree roots are the canonical repository-local `<repo-root>\.claude\worktrees` plus an optional legacy root only when explicitly named by `VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT`; the legacy root is never assumed from a personal absolute path.
- For a safe managed worktree whose branch is proven merged into the fetched `origin/main`, the cleanup script first physically removes the checkout with non-force `git worktree remove <path>`, verifies the directory is gone and unregistered, then deletes the branch. A detached worktree may be removed only with exact merge proof for its HEAD.
- A clean, inactive, properly owned managed worktree for an unmerged branch may have its checkout physically removed while its branch ref is explicitly retained; branch deletion or commit loss is forbidden there.
- Preserve dirty, locked, active-session, unowned/unknown-scope, or unknown-ignored-data worktrees and report the reason. Only explicitly known rebuildable caches (`__pycache__`, `.pytest_cache`, `.ruff_cache`, `.mypy_cache`, `node_modules`, `*.pyc`) are treated as disposable ignored content; all other ignored paths are treated as user data.
- Active-session detection is fail-closed: missing CLI, launch failure, non-zero exit (even with empty stdout), empty output, invalid JSON, or invalid schema yields `Failed=true`/`Available=false` and blocks physical removal of every managed worktree; only exit 0 with a valid JSON array may be treated as an authoritative empty/active list.
- Size accounting is measured before removal and carries `SizeBytes`/`SizeKnown`/`SizeReason`/`SizeErrors`; any enumeration or metadata failure makes `SizeKnown=false`. Incomplete measurements never enter `ReclaimedSizeBytes`; removed worktrees with incomplete size are recorded separately in `ReclaimedUnknownSizeWorktrees` with `ReclaimedSizeComplete=false`.
- Failed physical removal or still-registered/missing paths must be reported as `MISSING`; `git worktree prune` may prune stale administrative records only and must not be reported as physical worktree reclamation.
- `git clean -fdx`, `git reset --hard`, force-removing worktrees (`git worktree remove --force`), and broad deletion under TEMP are forbidden.
- A cleanup failure, a newly created machine-temp project directory, or a leftover run-temp directory must be reported as MISSING; do not claim the session was fully cleaned.
- This rule applies to every task, not just the current OpenFilm enhancement plan.


## 11. Mandatory parallel code-production rule (owner-directed, 2026-12-29)

This section is an execution constraint for every new development batch. It does not authorize speculative product changes or weaken the stop conditions below.

1. **One scheduler, multiple executing workers.** The existing local Coordinator is the only scheduler and integration owner. It assigns tasks, freezes the base SHA, owns dependencies, tracks CI and integrates results. It must dispatch independent workers concurrently in isolated managed worktrees; the user must not be asked to open or manage separate worker windows.
2. **A development worker must land production code.** Every lane counted as a development pipeline must modify at least one owned production implementation file and produce a non-empty code commit. A report, audit, test-only commit, empty placeholder commit, branch creation, or PR shell does not count as a code-producing lane.
3. **Tests and audits are supporting work, not development lanes.** Test-only, read-only audit, cleanup, and CI-monitor tasks may run concurrently as auxiliary work. They must not be counted toward the number of code-producing pipelines.
4. **Evidence before parallelization.** Each production lane must start from a reproducible defect or a demonstrated gap against a documented product contract. Assign disjoint production files and explicit NO_TOUCH paths. Shared-contract changes have one writer and are serialized or assigned to one cohesive integration worker.
5. **No fabricated second lane.** If fewer than two independent, evidence-backed production defects exist, the Coordinator must not invent code changes merely to satisfy a worker count. It must report the actual number of safe code lanes and continue all available implementation work. A test-coverage gap alone does not justify production code changes.
6. **No idle waiting on CI.** Once a worker has pushed its complete candidate and CI is running, the Coordinator dispatches or continues another unblocked production lane. It does not wait for remote review after each small edit.
7. **One delivery unit where appropriate.** Tightly coupled worker commits may be integrated into one task PR. Separate PRs are not required per worker. Every worker must still report its own owned paths, non-empty production diff, commit SHA, focused tests, and result.
8. **Coordinator verifies actual output.** Before PR acceptance, inspect each worker's diff and commit tree; verify production files changed, no ownership collision occurred, focused tests ran on the exact SHA, and the final PR head contains each claimed worker commit. No synthetic or empty commits may be used to manipulate cleanup or branch classification.
9. **Parallelism is measured by completed code, not worker count.** Report concurrently active code lanes, production files changed per lane, commit SHAs, time spent waiting on dependencies/CI, and merged/PR deliverables. Do not claim efficiency gains from agent count alone.

All existing data-safety, local Windows acceptance, exact-SHA, CI, PR-review, cleanup, and explicit merge-authorization rules remain in force.
