# Video Director Memory Index

- Repository: `just2512/video-director`
- Memory scope: this repository only
- Initialization base commit: `4b67a032ec3f19ea49961308e5171f331106826e`
- Initialization date: 2026-12-31
- Initial status: `VERIFIED` for the existence and content of the cited repository documents at the initialization base; runtime implementation status is not implied.

## Read order

1. `AGENTS.md` and `CLAUDE.md`
2. `docs/parallel-execution-protocol.md`
3. `docs/video-director-capability-enhancement-contract.md`
4. `docs/video-director-capability-enhancement-plan.md`
5. `docs/claude-code-local-execution-runbook.md`
6. This memory index, then only the topic files relevant to the active task.

## Memory map

| Topic | File | Scope |
|---|---|---|
| Constraints | [project/constraints.md](project/constraints.md) | Binding project and execution boundaries |
| Architecture | [project/architecture.md](project/architecture.md) | Documented target architecture and code entry points |
| Decisions | [project/decisions.md](project/decisions.md) | Sourced decisions and rationale |
| Evidence | [evidence/index.md](evidence/index.md) | Exact-SHA evidence references |
| Pending | [pending/index.md](pending/index.md) | Unverified candidates only |
| Stale | [stale/index.md](stale/index.md) | Superseded conclusions, retained for audit |

## Current evidence limitations

- No runtime capability is declared `VERIFIED` by this initial memory set.
- No local Windows / real-media acceptance is asserted here.
- Open PR descriptions and CI results must be checked live and against their exact current head SHA before use.
- The initialization commit is a documentation baseline, not a claim that current `main` remains at this SHA.
