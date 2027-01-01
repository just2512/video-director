---
name: project-goals
description: Keep Video Director work aligned with the product's actual goals, user model, differentiators, and explicitly excluded scope. Use when prioritizing work, evaluating feature requests, planning milestones, or deciding whether a change belongs in this repository.
---

# Project Goals

## Product identity

Video Director is a **personal, local-first AI video director and film-project workbench**. Its differentiator is semantic directing: understand the meaning of narration/script, select semantically appropriate visuals, and organize them into a coherent film—not merely concatenate stock footage using templates.

The core flow is:

- Understand the script and narration as the editorial spine.
- Match scenes and visuals by meaning, including concept bridging beyond literal word matches.
- Produce a structured director plan (CompositionIR).
- Initialize and edit a film project whose authoritative timeline is `film.html` / FilmDocument.
- Let deterministic rendering, validation, and QC execute and verify the confirmed project state.

## Current professional capability objective

Enhance the existing product in six connected domains without replacing its working architecture:

1. **Edit** — professional timeline editing using the existing FilmDocument and Studio foundations.
2. **Screening** — frame-accurate review, comparison, annotations, and revision-bound AI feedback.
3. **Color** — a persistent color pipeline whose preview and final render have consistent semantics.
4. **Project History** — version, compare, branch, restore, and migrate complete film projects.
5. **Asset Graph** — track project dependencies, missing/offline assets, and historical resource retention.
6. **Plugin Host** — controlled local extension lifecycle and workbench integration.

Historical FilmDocument migration and dependency closure are foundational: project history must restore a usable film, not just a JSON/HTML file.

## Product constraints

- The project is for the maintainer's personal local use.
- Keep the zero-cost core path: core workflow must not require API keys or local model weights; optional providers remain optional.
- Preserve the narration-led editorial model and semantic scene matching.
- AI plans and proposes; deterministic engines validate, render, and QC.
- Preserve honest degradation: missing media, unavailable capability, unsupported input, and incomplete QC must be visible rather than fabricated.
- Reuse existing capabilities before adding new ones.

## Explicit non-goals

Do not add cloud collaboration, accounts, multi-tenancy, public sharing, community, asset marketplace, plugin marketplace, commercial-distribution workflows, or unrelated AI features. Do not turn the product into a generic NLE or replace its semantic-director identity.

A scope expansion outside the six capability domains and necessary infrastructure requires explicit maintainer authorization.

## Prioritization rule

Choose work in this order:
1. Prevent data loss, silent corruption, false success, and broken project restore.
2. Complete dependency closure, Project History, and historical migration foundations.
3. Close verified Edit/Screening/Color capability gaps.
4. Add the local Plugin Host only against stable existing contracts.
5. Polish UI only when it improves a verified user workflow.

Do not prioritize by feature count, visual novelty, reference-project parity, or document length. First prove the gap against current main.

## Authoritative references

- `README.md`
- `docs/video-director-capability-enhancement-plan.md`
- `docs/video-director-capability-enhancement-contract.md`
