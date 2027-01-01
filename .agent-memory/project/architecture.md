# Documented Architecture

**Status:** `VERIFIED` as a summary of the authoritative plan/contract at initialization base commit `4b67a032ec3f19ea49961308e5171f331106826e`. This file records documented architecture and code entry points; it does not certify that every planned component is implemented or currently passing.

## Target relationship

```text
AI Director / human operation / local agent
                 |
          Studio Workbench
       +---------+---------+
       |         |         |
      Edit   Screening   Color
       |         |         |
       +---------+---------+
                 |
           FilmDocument
       stable IDs / revisions / operations
                 |
       Project Manifest / Asset Graph
                 |
       Dependency Closure / Snapshots
                 |
           Project History
                 |
        Shared Runtime / Renderer
                 |
          Preview / Look / MP4 / QC
```

## Documented responsibilities

| Component | Responsibility | Boundary |
|---|---|---|
| FilmDocument | Authoritative current timeline, tracks/clips, stable IDs, revision and operations | No competing timeline |
| Project Manifest | Project metadata, asset references, format and persistent workbench/plugin state references | Not another timeline |
| Asset Graph | Project-to-film-to-scene/clip-to-asset/file references | Reuse Asset Catalog metadata |
| Dependency Closure | Determine files actually required by a film revision | Exclude rebuildable cache/logs unless explicitly required |
| Project History | Snapshot tree, parentage, restore and format migration | Does not replace per-edit Undo/Redo |
| Plugin Host | Local plugin discovery, lifecycle, API compatibility and permissions | Cannot bypass project authority or safety checks |
| Shared Render | Consistent Preview/Screening/Color/MP4 semantics | No private renderer with divergent semantics |

## Existing reuse entry points named by the plan

- Studio / Edit: `studio_ui/`, `remotion_runtime/src/film-store.ts`, `remotion_runtime/src/film-timeline-contract.ts`, `remotion_runtime/src/film-timeline-gesture-controller.ts`, `webui/static/js/film-studio.js`.
- FilmDocument / Runtime / Render: `video_director/film_document.py`, `video_director/film_scene_runtime.py`, `webui/static/js/film-runtime.js`, `video_director/film_render.py`.
- Assets: `video_director/asset_catalog.py`, `video_director/project_manifest.py`, `video_director/film_resource_snapshot.py`.
- Plugin / agent entry points: `video_director/capability_registry/`, `video_director/film_mcp_server.py`, `video_director/agent_gateway/`.

These are candidate code entry points from the plan, not an implementation-completeness claim.

## Read-only code-presence spot-check

- Inspected repository tree and selected source-file headers at base commit `4b67a032ec3f19ea49961308e5171f331106826e` on 2026-12-31.
- All paths listed above were present at that commit, including the three FilmStore/timeline TypeScript files under `remotion_runtime/src/`.
- Read-only spot-check also confirmed the source files are real implementation files (for example, FilmDocument operations, deterministic MP4 rendering, project manifest updates, and resource snapshots), but this check did not trace complete call paths, execute tests, or verify runtime behavior.
- Therefore this is only `PASS` for path existence / source-file inspection. Feature completeness and cross-component behavior remain `UNKNOWN` unless separately tested.

## Dependency and implementation order documented by the plan

- B0: current-main capability inventory, ownership, source SHA and data contracts.
- B1: Asset Dependency Closure / Graph.
- B2: Project History Engine, dependent on B1.
- B3: historical project inventory and migration, dependent on B1+B2.
- B4: Edit enhancement and Screening.
- B5: Color pipeline/workbench.
- B6: Plugin Host / Workbench API.
- B7: integrated regression and personal Windows/media acceptance.

The plan permits limited parallel work only when file ownership is disjoint and dependencies are satisfied. This memory does not override the live task DAG or active PR ownership.
