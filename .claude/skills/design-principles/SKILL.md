---
name: design-principles
description: Apply Video Director's architecture and product design constraints before proposing or changing code. Use when making architecture, data-model, UI, rendering, history, asset, plugin, or integration decisions.
---

# Design Principles

This is a repository-local operating skill. The authoritative contracts remain the repository documents; this skill summarizes the decisions that must shape implementation.

## Non-negotiable principles

1. **One authoritative film document.** After project initialization, `film.html` / FilmDocument is the only writable timeline authority. CompositionIR is a planning and legacy-migration input, not a competing write model.
2. **AI proposes; deterministic systems execute.** AI output is a read-only proposal until the user confirms it. Every accepted write must use the existing revision-checked FilmDocument operation path and stable clip/track IDs.
3. **Preserve working architecture.** Inspect current code before changing it. Reuse the existing Studio, FilmStore, timeline, Preview, Runtime, Renderer, Asset Catalog, Project Manifest, resource snapshot, migration, and capability-registry paths where applicable. Do not create parallel implementations merely because a reference project has one.
4. **Preview and render share semantics.** Bind preview, screening, and render evidence to the same project revision, time point, and verifiable resource snapshot. Never imply deterministic frame output without a tested capability boundary.
5. **Project completeness includes dependencies.** History and restore must account for the dependency closure needed to reopen, preview, and render the film—not only the FilmDocument bytes.
6. **Fail closed on ambiguity.** Revision mismatch, unknown dependency, missing asset, unsafe path, unsupported format, incomplete evidence, or uncertain process ownership must remain explicit conflict/MISSING/UNKNOWN/BLOCKED. Do not silently guess, overwrite, discard, or report success.
7. **Protect user data.** Real projects, media, model weights, API keys, private paths, narration, and human annotations remain local. Do not upload them to GitHub or CI.
8. **Personal local-use scope.** Do not add cloud collaboration, accounts, public sharing, community features, asset markets, plugin marketplaces, multi-tenancy, or unrelated AI features.
9. **No destructive convenience.** Never use `git reset --hard`, `git clean`, force-delete user branches/worktrees, overwrite an existing `film.html`, or delete user media/cache/data to make a task appear clean.
10. **Evidence over assertion.** A document, test added, commit, PR, or CI start is not proof of product behavior. Every PASS must be tied to the exact tested SHA, environment, behavior, and evidence.

## Decision procedure

Before changing a design:
- Read `AGENTS.md`, `CLAUDE.md`, the relevant contract, and the implementation being changed.
- Identify the current authoritative owner for the data and operation.
- State the smallest missing capability and why existing paths cannot satisfy it.
- List exact files to own and files/contracts not to touch.
- Prefer a narrow adapter or extension over a second source of truth.
- Define a direct behavioral test before implementation.

When a proposed design conflicts with a repository contract, stop and resolve the conflict explicitly; do not silently reinterpret the contract.

## Authoritative references

- `docs/video-director-capability-enhancement-contract.md`
- `docs/video-director-capability-enhancement-plan.md`
- `README.md`
- `AGENTS.md` and `CLAUDE.md`
