---
name: agent-memory
description: Maintain and use the repository-local Video Director project memory. Use before substantial repository work, after verified discoveries, or when reconciling evidence and stale conclusions.
---

# Video Director Repository Memory Skill

This skill belongs only to `just2512/video-director`. Never import or synchronize another repository's memories, skills, task state or evidence.

## Before work

1. Read `AGENTS.md` and `CLAUDE.md`.
2. For capability-enhancement tasks, read in this order: `docs/parallel-execution-protocol.md`, `docs/video-director-capability-enhancement-plan.md`, `docs/video-director-capability-enhancement-contract.md`, `docs/claude-code-local-execution-runbook.md` (matches the `AGENTS.md` and `.agent-memory/index.md` read order).
3. Read `.agent-memory/index.md`, then only the topic files relevant to the task.
4. Fetch/check the current repository state. Memory is not a substitute for live GitHub state.
5. Freeze the current full main SHA and task ownership using the existing protocol before any edit.

## Trust and conflict handling

- Treat memory as an index, not an authority over code or current repository policy.
- `VERIFIED` means only what its cited source directly establishes. A plan proves intended design, not implementation; a green CI run proves only its tested SHA and covered jobs.
- Keep `INFERRED` and `UNKNOWN` out of verified project facts.
- If current code, contract or newer evidence conflicts with memory, follow the authoritative/current source and mark the old entry `STALE` with a reason.
- Never reuse CI PASS evidence from an earlier SHA as PASS for a later SHA.
- Never infer current PR, branch, issue, local machine or media state from memory.

## After a task

1. Capture only durable, task-relevant findings: root cause, corrected invariant, regression coverage, measured performance, or a decision that will affect future work.
2. Add unverified findings to `.agent-memory/pending/index.md`; do not promote them to `VERIFIED`.
3. For verified findings, include exact source, full tested commit SHA, timestamp, scope, limitations and invalidation trigger.
4. Update the evidence index with references, not copied raw logs or private data.
5. If new evidence invalidates an old conclusion, preserve it in the stale register and link the replacement.
6. Keep the diff limited to this repository's `.agent-memory/` and this skill unless the task explicitly owns other files.

## Reflection boundaries

- Do not automatically mine all local Claude Code JSONL history.
- Do not save entire conversations, credentials, personal absolute paths, production media, local project IDs or private user data.
- Do not treat a user's correction as a universal project invariant without checking its scope.
- Do not rewrite `CLAUDE.md`, `AGENTS.md`, the plan, contract or runbook from a reflection pass.
- Do not automatically delete memories. Mark them stale and preserve provenance.

## Completion report

Report:
- memory files changed;
- source and exact SHA for each promoted fact;
- entries left pending or marked stale;
- any unresolved contradiction;
- confirmation that no other repository or shared skill source was read or modified.
