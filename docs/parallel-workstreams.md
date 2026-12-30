# Parallel delivery workstreams

**Integration target:** `main` only. All new work uses short-lived `work/wN-*` task branches and a lightweight PR to `main`. Direct feature-branch integration is not permitted.  
**Authoritative procedure:** [parallel-execution-protocol.md](parallel-execution-protocol.md).  
**Operational evidence:** see [execution-ledger.md](execution-ledger.md). Dated batch entries below are historical records unless explicitly marked current.

## Operating model

Parallelize independent ownership lanes and GitHub-hosted CI jobs, not competing writes to shared files. Every new task must have:
- one frozen current-main SHA recorded in its task card;
- a named local or remote implementation owner;
- exact `OWNED_FILES` and `NO_TOUCH` path lists, including tests and generated outputs;
- a user-visible business acceptance condition, focused tests and exact-SHA evidence;
- explicit dependencies and local-environment acceptance requirements;
- one short-lived task branch and one small PR to `main`.

The local lane owns real Windows, real-media and user-environment reproduction/acceptance. The remote lane owns only assigned paths, isolated implementation and hosted regression. The repository maintainer freezes baselines, prevents path collisions, checks the complete diff and acceptance evidence, and controls PR integration. A second-agent read-only review is optional for high-risk changes, not a required collaborator approval. A Linux-hosted PASS does not replace required local Windows/production-media acceptance. Claude Code monitors both lanes from the local session: it owns Windows/local acceptance and reconciles remote GitHub PR/Actions state. Start one `/loop 5m /parallel-watch` while active work exists; advance another unblocked, non-overlapping task whenever one lane is waiting. The PR/task card is the shared state record. Do not create scheduled reminder jobs or duplicate monitor loops.

Older dated notes in this file may describe historical direct or path-scoped integration. They document what happened at that time and do not authorize that procedure for new work. For new batches, [parallel-execution-protocol.md](parallel-execution-protocol.md) takes precedence.

## Workstream lanes

| Lane | Scope | Primary regression |
|---|---|---|
| W1 Generation durability (19D) | Generation reservation/state machine, provider submission identity, crash recovery, Manifest/Registry idempotency | `tests/test_generation_recovery.py`, `tests/test_generation_gap1.py`, `tests/test_film_transaction_recovery.py`, `tests/test_project_manifest.py`, `tests/test_bulk_management.py` |
| W2 Timeline transaction state (19D) | Multi-select, cross-track drag, Undo/Redo, stale revisions, project-switch state, marker transactions and clip-lock enforcement | `tests/test_editor_undo_redo.py`, `tests/test_film_studio_timeline_history_browser.py`, `tests/test_film_studio_pending_revision.py`, `tests/test_film_studio_external_watch_browser.py`, `tests/test_editor_command_project_switch_browser.py`, `tests/test_visual_overlay_timeline.py`, `tests/test_audio_clip_timeline.py`, `tests/test_film_document_contract.py`, `tests/test_film_timeline_markers.py`, `tests/test_film_clip_lock.py`, `tests/test_film_external_watch_history.py`, `tests/test_film_transaction_recovery.py`, `tests/test_film_studio_ai_proposal_browser.py`, `tests/test_film_studio_ai_stream_contract.py`, `tests/test_film_studio_roll_browser.py` |
| W3 Lifecycle/export acceptance (19D) | Create, migrate, edit, reopen, render, QC, deterministic supported HTML-scene frame contract, generated-asset manual adoption and artifact provenance | `tests/test_project_manager.py`, `tests/test_project_manager_film_authority.py`, `tests/test_film_full_pipeline_e2e.py`, `tests/test_film_studio_migration_preview_browser.py`, `tests/test_film_render_publication_transaction.py`, `tests/test_film_render_scene_e2e.py`, `tests/test_film_scene_runtime.py`, `tests/test_film_runtime_video_frame_wait.py`, `tests/test_film_studio_generated_asset_adoption_browser.py`, `tests/test_asset_catalog.py` (Asset Library catalog persistence, reference-safe deletion, and cross-process transaction lock), and `tests/test_film_variant_migration_api.py` (explicit variant selection and unknown-ID fail-closed HTTP contract); also runs `tests/test_film_document_contract.py` as a shared FilmDocument lifecycle/serialization contract |
| W4 Project home/create UX (07D) | Project-first hierarchy and existing create-flow promotion | `tests/test_project_creation_workspace_browser.py`, `tests/test_create_dialog_cancel_browser.py`, `tests/test_create_dialog_persistence_browser.py` (including project width/height/FPS restore and legacy platform fallback) |
| W5 Settings IA (07D) | Categorized settings, progressive disclosure, safe save/import/export UX | `tests/test_settings_information_architecture_browser.py` (including export secret redaction and partial-import key preservation), `tests/test_model_config_persistence_contract.py` |
| W6 Hosted CI orchestration | GitHub Actions workflows, scoped lanes, artifact retention, exact-SHA provenance | Workflow syntax validation plus each lane's scoped suite |
| W7 Shared shell integration | `index.html`, `app.js`, navigation and view-state integration | Project home/settings navigation and full browser E2E |
| W8 Shotcraft creative browser UX | Shotcraft storyboard/timeline/visual-overlay browser interactions; real Chromium acceptance | `tests/test_studio_browser_flow.py`, `tests/test_visual_overlay_browser.py` |

## Parallelism and integration

- W1 and W2 can work concurrently on separate short-lived branches: generation persistence and timeline interaction have separate primary file ownership.
- W3 can implement resource snapshot/export consistency and prepare lifecycle fixtures concurrently with W1/W2, but final integrated lifecycle execution waits for W1 and W2 contracts.
- W4 and W5 can develop isolated JS/CSS modules concurrently. They must not edit `index.html` or `app.js`; W7 integrates those shared files in a reserved serial window.
- W6 can migrate and validate hosted CI concurrently with read-only audits and isolated test preparation.
- W7 is serial: one writer owns shared shell files and integrates only after W4/W5 contracts are stable. Its browser suite includes the integrated home → create/cancel/resume → settings save/import/export journey, not just isolated route checks.
- W8 is an independent short-lived browser-acceptance branch for Shotcraft creative workflows. It runs the W8 Chromium lane and must not edit W3 renderer contracts or W7 shared-shell files. W3 remains the owner of HTML-scene deterministic rendering and fail-closed resource behavior.
- Shared contracts (FilmDocument revision, project context, create lifecycle, model-config persistence and provider identity) are never modified by two lanes simultaneously.

## Runner policy

**GitHub-hosted runners only.** Use `ubuntu-24.04` for Linux/browser/media suites and `windows-latest` for Windows-native publication tests. No workflow may target `self-hosted`, local WSL, developer workspaces, or local model configuration. The obsolete self-hosted AI Director workflow has been removed; `full-hosted-regression.yml` is the canonical release gate. Live NVIDIA acceptance is a separately gated, explicit opt-in using only the dedicated GitHub Actions secret on a hosted runner.

Documentation-only commits do not rerun the expensive full test suite. Every code/workflow change does; the ledger records the exact tested code SHA. Each short-lived branch has independent concurrency and exact-SHA scoped CI; superseded runs on that branch may be cancelled, but runs on other branches must not cancel one another. After the PR is merged, rerun or confirm affected lanes and the integrated full gates on the resulting exact `main` SHA.

## Acceptance rule

A workstream PASS is not an integrated PASS. After each integration commit, rerun affected hosted scoped tests. Final acceptance requires all required workstream tests, browser E2E and full hosted regression to pass on the exact same `main` SHA. Never weaken or skip a gate to make the workflow green.


## React Studio lane parity correction (2026-11-10)

- W2's hosted lane must exercise the same React 19 timeline surface as the Studio release gate. It now builds `studio_ui` (typecheck, React bundle and Tailwind CSS) and sets `VIDEO_DIRECTOR_REQUIRE_REACT_STUDIO=1` before running timeline browser regressions.
- A W2 PASS from the earlier fallback-only lane is not evidence for React timeline behavior. Exact-SHA W2 and integrated Studio release-gate results remain separate acceptance records.
- W7 remains the only serial owner of shared shell files. This W2 CI correction is owned by W6 and does not change W2 production ownership or shared-shell boundaries.

## Acceptance coverage refinements (2026-11-09)

- W2 includes the revision-bound AI proposal preview/reject/apply and stream contract browser tests; these are part of the 19D AI editing contract, not a separate timeline authority.
- W4 verifies project-scoped output profile restoration (width, height, FPS), clean defaults when switching to a project without stored settings, and legacy platform-only aspect-ratio fallback.
- W5 verifies export redacts API keys and partial import preserves local keys for both submitted and omitted roles.
- These refinements add regression coverage only; they do not change FilmDocument, project lifecycle, model-config, or provider contracts.

- W7 now has a dedicated browser contract test: `tests/test_product_shell_navigation_browser.py` verifies home → editor → settings → home, exactly one visible pane and active tab, stable in-page URL, and the global create action in every space. Its CI job is isolated on GitHub-hosted Ubuntu.


## W3 lifecycle scope reconciliation (2026-11-10)

- The W3 hosted job also runs `tests/test_film_studio_generated_asset_adoption_browser.py`. This is a lifecycle acceptance test: a generated asset must remain a reusable library item until explicit user adoption; a generation request overlapping a user edit must not overwrite the newer FilmDocument revision; stale-revision adoption must fail; explicit adoption must survive a full-page reload.
- W3 also runs `tests/test_film_document_contract.py` as a shared FilmDocument serialization/lifecycle integration contract. W2 remains the primary owner of timeline operation semantics in that file; the W3 invocation is an additional lifecycle dependency check, not a transfer of W2 ownership.
- W1–W7 are parallel ownership and independent hosted-CI lanes on the single `main` integration target. They are not seven long-lived branches. W7 remains the only serial writer for `index.html` and `app.js`.


## Asset Library lifecycle lane reconciliation (2026-11-10)

- W3 owns the Asset Library's persistent catalog lifecycle alongside project assets: content-hash deduplication, cross-process read/modify/write serialization, semantic updates, project-reference-safe deletion, and corrupt/symlinked catalog fail-closed behavior. The scoped W3 job now runs `tests/test_asset_catalog.py` (in addition to the full regression suite).
- The Windows-native publication workflow now separately runs `test_catalog_file_lock_serializes_independent_processes` against the actual Windows `msvcrt.locking` branch. The existing `MoveFileExW` durability test alone did not exercise this distinct lock implementation.
- W3's Linux lane exercises the POSIX `fcntl.flock` branch; the Windows-native lane exercises `msvcrt.locking`. These are separate platform-specific acceptance results, not interchangeable evidence.


## Frontend accessibility acceptance extension (2026-11-10)

- W4 owns keyboard focus containment/restoration for the full-screen Create Project dialog. The dialog must receive initial focus, keep Tab/Shift+Tab inside its modal boundary, preserve the existing explicit-close/save-draft behavior, and return focus to the invoking control after close/finalization. Escape and backdrop must remain non-dismiss actions as already specified by the create workflow.
- W7 owns top-level project/workspace/settings navigation semantics in the shared shell. Native keyboard activation must route correctly, the active navigation control must expose `aria-current="page"`, and inactive panes must be hidden from assistive technology as well as visually hidden.
- W4 and W7 tests must use real Chromium keyboard input and DOM/focus assertions. Static presence of ARIA attributes alone is not sufficient.
- Ownership boundaries remain unchanged: W4 owns create-dialog behavior; W7 alone edits shared `index.html` / `app.js`. W4/W7 retain their independent Product IA and Parallel workstream CI jobs respectively.


## Hosted action runtime baseline (2026-11-10)

- W6 maintains supported GitHub-hosted action majors: `actions/checkout@v7`, `actions/setup-python@v7`, `actions/setup-node@v7`, and `actions/upload-artifact@v7`.
- These releases use the Node.js 24 action runtime, avoiding GitHub's Node.js 20 forced-runtime deprecation warning.
- Action-version changes are W6-owned. They do not change W1–W7 product ownership or the requirement to rerun each independent lane and integrated release gates on the exact same code/workflow SHA.


## W4/W7 accessibility exact-SHA closure (2026-11-10)

- W4 Create Project dialog focus lifecycle and W7 shared-shell keyboard/ARIA semantics are implemented and verified with real Chromium input on executable/workflow SHA `9d7208cc9818839ea2c9cc5965298e0998c28b68`.
- W4 project-home/create lane: **36 passed** (run `42821702016`). Coverage includes initial focus, Tab/Shift+Tab containment, background keyboard isolation, focus restoration after close/finalization, and stable invoker restoration after reopening a saved draft. Existing explicit-close/save-draft semantics remain unchanged; Escape and backdrop remain non-dismiss actions.
- W7 shell-navigation lane: **2 passed** (run `42821701905`). Real Chromium keyboard activation verifies Project/Workspace/Settings navigation, active `aria-current="page"`, inactive-pane `aria-hidden`, exactly one visible pane, stable in-page URL and global create action.
- Integrated full pytest: **1,952 passed, 2 skipped, 0 failures/errors**; Studio release gate: **346 passed**; both on the same SHA (run `42821701972`). W1/W2/W3/W5 and Windows-native evidence is recorded in `execution-ledger.md` §47.
- W4 and W7 ownership boundaries are unchanged. W7 remains the only writer of `webui/static/index.html` and `webui/static/js/app.js`; no router migration or second project state machine was introduced.
- These results close the accessibility acceptance extension for the tested tree. Any later code/workflow change requires the affected scoped lanes and integrated hosted gates to run against its exact SHA.

## Short-lived branch execution protocol (restored 2026-11-10)

- Freeze one base `main` SHA before creating task branches.
- Frozen baseline for the current batch: `fe20b42770660db215d1f5f9210a2046d30b0416`.
- Active short-lived branches, with disjoint write ownership:
  - `work/w1-generation-crash-recovery-20261111`: W1 owns only `tests/test_generation_recovery.py`; process-crash boundary after provider acceptance.
  - `work/w2-canvas-history-project-isolation-20261111`: W2 owns only `tests/test_film_document_contract.py`; independent per-project undo/redo histories.
  - `work/w3-asset-catalog-transaction-audit-20261111`: W3 owns `tests/test_asset_catalog.py` and `tests/test_film_render_scene_e2e.py`; cross-process semantic merge and JUnit warning cleanup.
  - `work/w6-next-batch-branch-register-20261111`: W6 owns workflow/docs; adds the Asset Library cross-process merge test to Windows-native CI and updates the live ledger.
- W1/W2/W3 scoped Linux CI and W6 workflow syntax are PASS on the exact SHAs recorded in ledger §58. W6's added Windows-native semantic-merge test remains OPEN until main integration.
- W1/W2/W3/W6 were developed concurrently from the same frozen main SHA with disjoint write ownership. Integrate completed branches serially after scoped PASS, then rerun affected lanes and integrated gates on one exact main SHA.
- Branch-scoped workflow filters execute only the owning lane on `work/w1-*` through `work/w7-*`; the `main` integration target still executes all applicable lanes. This prevents every task branch from paying for unrelated W1/W2/W3/W7 suites.
- Integrate completed W1/W2/W3 test-only branches and W6 workflow changes serially to `main` after scoped acceptance, then run W1/W2/W3 affected lanes, Studio release gate, full Python/browser, Windows-native and YAML validation on the same final main SHA.
- No PR/manual reviewer handoff; the coordinator performs direct integration and conflict resolution. Delete each short-lived branch only after its commits are integrated and exact-main acceptance is recorded.


## Active branch register — 2026-11-11 follow-up

All code branches below start from frozen `main` SHA `5935b3fddcaad09606ca5d014dad3623e1d3ddc0`. Their file ownership is disjoint; the coordinator integrates only after each scoped lane passes.

| Lane | Branch | Exclusive write ownership | Acceptance |
|---|---|---|---|
| W1 | `work/w1-terminal-recovery-races-20261111` | `tests/test_generation_recovery.py` | Generation durability workflow; stale poll cannot downgrade `downloading` / terminal state |
| W2 | `work/w2-multitab-stale-revision-20261111` | `tests/test_film_document_contract.py` | Timeline transaction workflow; second tab's stale base revision is rejected without file mutation |
| W3 | `work/w3-asset-delete-race-20261111` | `tests/test_asset_catalog.py` | Lifecycle and focused storage/watch workflows; cross-process manifest writer serializes with catalog deletion |
| W6 | `work/w6-next-batch-register-20261111` | `docs/execution-ledger.md`, `docs/parallel-workstreams.md` only | Documentation register; no production/test ownership |

### Integration discipline for this batch

- W1, W2 and W3 are independent test-only branches and may execute concurrently on GitHub-hosted runners.
- W6 is documentation-only and does not own workflow YAML or code/test files.
- Do not cherry-pick or merge while a scoped job is running. A failed scoped lane returns to its owning branch for correction and rerun.
- After all scoped lanes pass, integrate W1 → W2 → W3 → W6 serially, preserving intervening main commits. Then run the exact-main integrated gates listed in the execution ledger.
- These are short-lived branches, not new long-lived release branches; no PR/manual-review handoff is required.


### Additional W6 platform-specific branch

| Lane | Branch | Exclusive write ownership | Acceptance |
|---|---|---|---|
| W6 | `work/w6-windows-asset-reference-race-20261111` | `tests/test_asset_catalog_windows_process.py`, `.github/workflows/windows-native-publication.yml` | YAML validation on branch; after main integration, Windows-hosted `spawn` test proves manifest reference writes serialize with catalog deletion under `msvcrt.locking` |

This W6 branch is independent of the W3 Linux `fork` regression and does not modify W3-owned files.


## Active branch register — 2026-11-11 next batch

All branches below are frozen from main SHA 12aac891b12b0ec577c318981396db398e080400. File ownership is exclusive and disjoint.

| Lane | Branch | Exclusive write ownership | Acceptance |
|---|---|---|---|
| W1 | work/w1-generation-output-finalization-20261111 | tests/test_generation_recovery.py | Process death after MP4 atomic replace but before terminal job marker; recovery reuses bytes without a second download |
| W2 | work/w2-real-multitab-revision-20261111 | tests/test_film_studio_external_watch_browser.py | Two real Chromium tabs, held stale edit request, server-side REVISION_CONFLICT, no overwrite of committed bytes |
| W3 | work/w3-resource-snapshot-benchmark-harness-20261111 | video_director/film_resource_snapshot.py, scripts/benchmark_resource_snapshot.py, tests/test_film_render_scene_e2e.py | Opt-in real-media snapshot measurements with separate read/copy+fsync/hash timings; fixture tests validate only the harness contract |
| W6 | work/w6-followup-register-20261111 | docs/execution-ledger.md, docs/parallel-workstreams.md | Documentation reconciliation; existing W2/W3 lane commands already include their test modules, so no workflow edit is required |

- W1, W2 and W3 may run concurrently on GitHub-hosted Ubuntu from this same base. W6 maintains the CI lane wiring and records evidence; it does not modify W1/W2/W3-owned files.
- W2 reuses the already-owned external-watch browser test module so the new real two-tab regression is executed by the existing W2 lane without a duplicate test entry or a second workflow owner.
- W3's production measurement requires real representative media. A small test fixture is permitted only for testing report shape, path validation and hash consistency; it must never be cited as a production benchmark.
- Integrate W1 → W2 → W3 → W6 only after exact-SHA scoped PASS. Then run W1/W2/W3, focused storage/watch, Studio release gate, full Python/browser, Windows-native and YAML on one exact main SHA.


## Next-batch CI reconciliation — 2026-11-11

- Integrated main SHA 12aac891b12b0ec577c318981396db398e080400 passed the full hosted acceptance: 1,969 passed, 2 skipped, 0 failures/errors; Studio release gate 356 passed; W1/W2/W3/W7, Product IA, focused storage, Windows-native (5 passed) and YAML all SUCCESS. NVIDIA live acceptance remained explicitly skipped.
- W1 next-batch exact SHA 44c8a3468ddfc7d1448dcbd726d4a6f233ea0313: 95 passed; focused storage 173 passed, 1 skipped; YAML SUCCESS.
- W3 latest exact SHA 969bd0a4e3fb26b3faaf11ad19b80eaa84c558a6: 304 passed, 1 skipped; YAML SUCCESS. The harness reports project-volume free-space delta, separate read/copy+fsync/hash-update timings, source revalidation and copied-hash verification. Existing copy_elapsed_ms semantics remain unchanged.
- W2 next-batch exact SHA 50479f987b41fa8a7811ef1fb4f679adf43b5080: 361 passed, including the two-real-tab stale-revision regression; YAML SUCCESS. The first attempt exposed only a response-observation defect in the test; route.fetch/fulfill now forwards the held request to the real API and verifies the actual conflict response.
- W6 workflow syntax SHA db427b5bd94201b2765c9002d67e5510fc4124f9: SUCCESS. Do not integrate until W2 exact-SHA lane passes.
- Actual large-media performance measurements remain MISSING until representative project media is supplied; fixture tests are harness-contract checks only.


- Final next-batch owner-lane closure: W1 44c8a3468ddfc7d1448dcbd726d4a6f233ea0313 PASS (95 tests; focused storage 173 passed, 1 skipped); W2 50479f987b41fa8a7811ef1fb4f679adf43b5080 PASS (361 tests); W3 969bd0a4e3fb26b3faaf11ad19b80eaa84c558a6 PASS (304 passed, 1 skipped). W6 documentation register is ready. Serial integration is now unblocked.


## 2026-11-12 active branch batch

Frozen base remains main `4bf9e70fee0b71e701cbc7f5ebc231356e0f3984`. Continue independent branch work; main remains integration-only.

| Lane | Branch | Exclusive code/test ownership | Current acceptance |
|---|---|---|---|
| W1 | `work/w1-multiprocess-submit-dedup-20261111` | `tests/test_generation_recovery.py` | Linux owner lane 96 passed; focused storage/watch and YAML SUCCESS |
| W1 | `work/w1-windows-generation-submit-lock-20261111` | `tests/test_generation_recovery_windows_process.py`, Windows-native workflow | W1 owner lane and YAML SUCCESS; Windows spawn execution waits for integration |
| W2 | `work/w2-refresh-after-external-revision-20261111` | `tests/test_film_studio_external_watch_browser.py` | Focused storage/watch and YAML SUCCESS; browser owner lane RUNNING |
| W2 | `work/w2-canvas-history-reload-race-20261111` | `tests/test_film_studio_canvas_history_browser.py` | Focused storage/watch and YAML SUCCESS; browser owner lane RUNNING |
| W3 | `work/w3-commercial-preflight-matrix-20261111` | `tests/test_shotcraft_integration.py` | Commercial hard-gate matrix; latest lifecycle owner lane RUNNING |
| W6 | `work/w6-commercial-preflight-lane-20261111` | CI workflows and execution/register documentation | Dependency-order fix applied; YAML and focused storage/watch SUCCESS |

### W6 CI runtime ordering contract

Any workflow invoking `.github/scripts/install-ubuntu-media-deps.sh` must first install the Python runtime dependencies needed by `video_director.graphics.font_resolver` (including `loguru` and `pillow`). The media script then verifies the pinned FFmpeg wheel and font assets. Do not move the preflight ahead of dependency installation, remove its checks, or replace pinned assets with unverified downloads.

### Integration order and gates

- W1 Linux → W1 Windows → W2 refresh → W2 canvas-history → W3 commercial preflight → W6 workflow/docs.
- No integration while any relevant owner lane is RUNNING or FAIL.
- After serial integration, run all affected W1/W2/W3/W7/W8 lanes, focused storage/watch, Studio release gate, full Python/browser, Windows-native publication and YAML validation on one exact main SHA.
- Do not combine test evidence from different SHAs. Windows spawn must execute on the integrated SHA. NVIDIA live-model and real-media performance gates remain opt-in / MISSING as defined in the execution ledger.



## 2026-11-12 parallel-batch execution correction

- Frozen baseline: `4bf9e70fee0b71e701cbc7f5ebc231356e0f3984`; current integration target at this update: `f53ed86791b31e74033e0fa059b4b5a4d13853a2`.
- The active batch remains genuinely parallel: W1 Linux, W1 Windows, W2 refresh, W2 canvas-history, W3 commercial preflight and W6 CI/docs have separate short-lived branches and owner lanes. Main remains integration-only.
- W6 media-runtime fix is propagated onto W2/W3 code branches solely so their owner lanes test against the corrected CI environment. Workflow ownership remains W6.
- Integration must be path-scoped, not a blind merge of old branch trees: W2/W3 branch snapshots contain workflow files older than current main's W8 updates. Take only W2/W3-owned test files; take the Windows-native workflow only from W1 Windows; take CI script/workflow/docs from final W6. Preserve source branches as additional parents in integration commits.
- Static FFprobe is hash-pinned and validated by an actual AAC MP4 smoke test. A first dynamic FFprobe attempt failed due missing `libva.so.2` and was discarded; only the static build is eligible for integration.
- W3 exact branch owner lane: 353 passed, 1 skipped on `bdbb62ac9f6a30ed8b0d243e09b50cf374cd55f5`. W2 refresh passed 362 tests on `67f871b9af76edea722bb3d60b8369b56190a054`. W2 Canvas-history test was corrected to trigger and await the real project-selector `editorLoad` after reload; latest branch `a9f6f6b4c1730db53f2dd8d5c5525beb98b2261f` passed 361 tests on run `43136145184`.
- W1 Linux and Windows scoped lanes are PASS. Windows spawn must still execute on integrated main.
- No integration until both W2 lanes pass. After serial integration, all owner lanes and integrated hosted release gates must pass on one exact main SHA.



## 2026-11-12 integrated-batch closure

- Exact integrated code SHA: `28fc07f43cf0f01d7c39f40c89273f4395a91c10`.
- Full hosted regression: 1,980 passed, 2 skipped, 0 failed. Studio gate: 360 passed. Parallel lanes: W1 96, W2 362, W3 353/1 skipped, W7 2, W8 8. Product IA W4/W5: 36/13. Windows native: 6. Focused storage/external edit: 174/1 skipped. Workflow syntax: PASS.
- Real Chromium workspace smoke completed its template MP4 render and decode path; the 76.371s test and server log show successful sample-render and MP4-download HTTP responses. FFPROBE AAC metadata smoke is PASS.
- Windows-native write-through replace/delete and spawn-lock tests ran on the Windows runner, not only on Linux.
- This batch is closed. The next independent batch is scoped to W2 bounded edit-operation sequences, W3 CompositionIR mapped-field semantic round trips, and W8 fail-closed HTML/WebGL capability boundaries. W6 updates lane wiring and the execution ledger.
- Real-media snapshot performance remains MISSING until representative project media is available. NVIDIA live token-stream acceptance remains explicit opt-in; no provider call is implied by CI PASS.



## 2026-11-12 next-batch branch register

| Workstream | Branch | Owned scope | State |
|---|---|---|---|
| W2 | `work/w2-edit-operation-sequence-matrix-20261112` | `tests/test_film_document_contract.py` — three bounded multi-operation sequences and atomic rejection | PASS — run `43139051903`, 365 passed |
| W3 | `work/w3-compositionir-semantic-evidence-20261112` | `tests/test_film_subtitle_migration.py` + recursive field-audit evidence | PASS — run `43140616590`, 370 passed/1 skipped |
| W6 | `work/w6-next-batch-wiring-20261112` | W3 lane test-list update and this register | PASS — syntax run `43139165110` |

- Frozen baseline for all three branches: `ed8431faac81a5567b28a82e9da972ddab6f701c`.
- W2 sequence coverage is deliberately bounded; do not describe it as exhaustive permutations.
- W3 subtitle migration distinguishes mapped cue/style fields from archived-only `mode`, `source`, and `style_id` semantics. No false claim of lossless migration.
- Real-media performance and live NVIDIA token streaming remain external/explicit gates, not silently skipped PASS items.


## 2026-11-12 W3/W8/W6 ownership reconciliation

- The execution ledger and this plan now use one consistent execution model: frozen main baseline → independent short-lived task branches with disjoint path ownership → exact-SHA hosted owner CI → path-scoped direct integration → integrated exact-SHA release gates.
- W3 owns supported HTML scene frame/resource determinism under `docs/film-scene-capability-matrix.md`; arbitrary HTML/WebGL, uncontrolled timers, remote resources, and cross-device pixel identity remain unsupported or UNKNOWN.
- W8 owns Shotcraft creative browser UX and visual-overlay browser acceptance. W8 is not the HTML scene determinism owner.
- W6 owns GitHub Actions orchestration and the execution/parallel-workstream documents. W6 must not copy stale workflow snapshots from W3/W8 code branches during integration.



## 2026-11-12 section 70 owner-CI closure and current baseline

- Section 70 W3 branch `work/w3-semantic-roundtrip-scene-boundaries-20261112`, SHA `5ddcb458c016ebec9054e3c14ee3c237d4695815`: owner run `43150524520` PASS (W3 lifecycle/export/QC job SUCCESS); workflow syntax `43150524521` and focused storage `43150524462` SUCCESS.
- Section 70 W8 branch `work/w8-shotcraft-browser-acceptance-20261112`, SHA `6dfa77cd6a223d9fe599de82a97756af388dc368`: owner run `43150154272` PASS (W8 Shotcraft browser job SUCCESS); workflow syntax `43150154254` SUCCESS.
- The current main has advanced to `e52120f267d3eb0fcdc768fd2342086f4c2073bb`; the section 70 frozen baseline remains historical. Rebase is not assumed: inspect path-scoped diffs against the current main before integration and preserve the W2 reload-race fix.
- Do not confuse runs `43156659597` / `43156641957` with the section 70 owner branches; those runs belong to different W3/W8 branch refs.

## 2026-11-12 next independent parallel batch

| Lane | Frozen-base branch | Exclusive ownership | Acceptance |
|---|---|---|---|
| W2 | `work/w2-edit-sequence-boundaries-20261112` | `tests/test_film_document_contract.py` | Exact-SHA W2 timeline transaction owner lane |
| W3 | `work/w3-compositionir-field-groups-20261112` | `tests/test_film_subtitle_migration.py` | Exact-SHA W3 lifecycle/export/QC owner lane |
| W8 | `work/w8-shotcraft-inspector-state-20261112` | `tests/test_visual_overlay_browser.py` | Exact-SHA W8 real Chromium Shotcraft owner lane |
| W6 | `work/w6-ledger-baseline-reconcile-20261112` | `docs/execution-ledger.md`, `docs/parallel-workstreams.md` | Documentation-only reconciliation |

- Frozen main baseline for all four branches: `e52120f267d3eb0fcdc768fd2342086f4c2073bb`. Main remains integration-only.
- W2 adds one bounded deterministic edit-chain/reopen/replay invariant; this is not exhaustive operation coverage.
- W3 adds semantic evidence for ProjectSpec dimensions, frame rate, declared duration and source-archive retention. Other mapped groups remain UNKNOWN until independently evidenced.
- W8 adds a real Chromium pointer interaction proving a locked visual track rejects drag without dispatching an edit command.
- Owner branches run concurrently. Integrate only exact-SHA PASS branches, by owned path, then run the integrated full gate on one exact main SHA.
- Real-media performance remains MISSING pending representative user media. NVIDIA live token-stream acceptance remains explicit opt-in.



## 2026-11-12 section 70 integration verification

- The W3 scene-boundary branch `5ddcb458c016ebec9054e3c14ee3c237d4695815` and W8 Shotcraft branch `6dfa77cd6a223d9fe599de82a97756af388dc368` are both fully contained in main `e52120f267d3eb0fcdc768fd2342086f4c2073bb`; each compare reports no remaining file delta. Their scoped changes are integrated; do not duplicate them.
- Exact-main release evidence on `e52120f267d3eb0fcdc768fd2342086f4c2073bb`: full regression 1,986 passed/2 skipped; Studio gate 364 passed; W1/W2/W3/W7/W8 all SUCCESS; W4/W5 both SUCCESS; Windows-native 6 passed; YAML SUCCESS. Runs: `43152316209`, `43152316202`, `43152316231`, `43152316198`, `43152316207`.
- NVIDIA live token-stream acceptance remains explicitly skipped and is not represented as completed.



### Section 71 owner-lane status

- W8 `cb369c517f888c1de49096f8552f200f25a0e08c`: owner run `43157349798` PASS; workflow syntax `43157349734` PASS.
- W3 SHA `620cb7d533198e0d4e3fbd3b4eb39acacdea0f7d` exposed a test-fixture lifecycle mistake: the source archive is returned in the build result and is not written to disk until initialization. The test now asserts `result.pages[source_archive.path]`; corrected SHA `927befdacc8db61bed490e689c9d3b103a78d630` is awaiting owner CI.
- W2 SHA `2d3fb039c48eb9a1b044acdaeb15cec25733a216` owner run `43157339629` remained RUNNING at this update.



### Section 71 correction record — W2 sequence boundary

- W2 first attempt `2d3fb039c48eb9a1b044acdaeb15cec25733a216` exposed a test sequence that genuinely overlapped the following clip after speed change and split. The validator correctly rejected it. The test now first moves the following clip to a non-overlapping position, then checks stable IDs, source ranges and deterministic replay. Corrected SHA `25fa22b96902b473bd1fc781a31bf542bed9ad29` owner run `43157670771` is RUNNING.
- W3 corrected SHA `927befdacc8db61bed490e689c9d3b103a78d630` owner run `43157597237` is RUNNING; workflow syntax `43157597386` PASS.



### Section 71 owner-lane update — W3 closure

- W3 `927befdacc8db61bed490e689c9d3b103a78d630`: owner run `43157597237` PASS (375 passed, 1 skipped); workflow syntax `43157597386` PASS.
- W2 `25fa22b96902b473bd1fc781a31bf542bed9ad29`: owner run `43157670771` remains RUNNING. Hold integration.



### Section 71 latest exact-SHA update

- W3 latest SHA `5a1000994d3bea2a12f5a501200b0e23ad04f5db` adds SceneIR/Layer mapping assertions after the previous `927bef...` PASS; new owner run `43157839805` and syntax run `43157839811` are QUEUED. The earlier pass does not cover the new test.
- W2 latest SHA `25fa22b96902b473bd1fc781a31bf542bed9ad29` owner run `43157670771` remains RUNNING.
- W8 `cb369c517f888c1de49096f8552f200f25a0e08c` owner run PASS: 10 Chromium tests.



### Section 71 owner-lane update — W2 closure

- W2 `25fa22b96902b473bd1fc781a31bf542bed9ad29`: run `43157670771` PASS, 366 passed; workflow syntax `43157670801` PASS.
- W3 latest SHA `5a1000994d3bea2a12f5a501200b0e23ad04f5db` owner run `43157839805` remains RUNNING.
- W8 `cb369c517f888c1de49096f8552f200f25a0e08c`: run `43157349798` PASS, 10 browser tests.



### Section 71 W3 scene/layer fixture correction

- W3 SHA `5a1000994d3bea2a12f5a501200b0e23ad04f5db` failed 1 test: its first layer started at 0.25s, which violates the CompositionIR no-gap continuity rule. The test fixture now begins at 0 and checks scene offset 1.5s plus source range, speed and fit mode. Latest SHA `4b4efb24dd05cd4cda803835115f59cc45928f02` awaits owner CI.
- W2 `25fa22b96902b473bd1fc781a31bf542bed9ad29`: PASS, 366 passed. W8 `cb369c517f888c1de49096f8552f200f25a0e08c`: PASS, 10 Chromium tests.


## 2026-11-12 batch 72 integration and next-batch guardrails

- Current frozen main is `e52120f267d3eb0fcdc768fd2342086f4c2073bb`. W2, W3, W8 and W6 are independent short-lived branches with disjoint file ownership; compare each against the frozen baseline before integration.
- W2 owns only `tests/test_film_document_contract.py`; W3 owns only `tests/test_film_subtitle_migration.py`; W8 owns only `tests/test_visual_overlay_browser.py`; W6 owns only the two execution-plan documents. Do not cherry-pick or merge stale workflow files from any test branch.
- Owner PASS is required on the final exact branch SHA. A path-filtered SKIPPED job is not a PASS. Any failed owner test returns to that owner branch; no assertion weakening, timeout inflation, or test removal.
- Integrate W2 → W3 → W8 → W6 with a tree based on the latest main tree and only the explicitly owned paths. Preserve the original branch heads as additional commit parents. Update main non-force with expected-SHA lease; abort and re-evaluate if main has advanced.
- After integration, all required workstream lanes, Product IA, full hosted Python/browser regression, Studio release gate, focused storage/watch, Windows-native publication and YAML validation must be checked against the same exact integrated main SHA. Update the ledger with exact run/job/test evidence.
- Next independent batch is not to be opened until this batch's integrated-main gates pass and the new main baseline is frozen. Candidate parallel scopes are W2 timeline cross-track/ripple/undo-redo/revision-conflict atomicity; W3 AssetRef/Variant/Mask/AudioTrack semantic mapping plus explicit unsupported-field fail-closed behavior; W8 Shotcraft selection/split/Inspector/keyboard/error-feedback/reload consistency; and W6 CI path-filter/owner-lane/provenance maintenance. Assign distinct files or serialize shared-contract changes before creating branches. Real-media performance and NVIDIA live token streaming remain separate MISSING/explicit-opt-in gates.


## 2026-11-12 next batch — isolated acceptance extensions

Frozen baseline: `202ab62ccb7f01f29240d9b5335df0b41d8ef9eb`. The next batch uses short-lived branches with disjoint test-file ownership:

| Lane | Branch | Exclusive path | Acceptance focus |
|---|---|---|---|
| W2 | `work/w2-cross-track-ripple-atomicity-20261112` | `tests/test_film_studio_pending_revision.py`, `tests/test_film_studio_external_watch_browser.py` | Undo/redo uses the current revision as the transaction base; rejected/stale history operations never replace local document state; pending external revisions are flushed after the transaction. |
| W3 | `work/w3-compositionir-resource-audio-mask-20261112` | `tests/test_film_subtitle_migration.py` | AssetRef provenance without raw path leakage; selected Variant identity/version and metadata; AudioTrack physical lane and mute semantics; supported mask geometry vs inverted/feather/opacity behavior explicitly warned and archived. |
| W8 | `work/w8-shotcraft-inspector-persistence-20261112` | `tests/test_studio_browser_flow.py` | Real Chromium pointer and keyboard activation through visual-overlay select → split → full-page reload → persisted result → Inspector. |
| W6 | `work/w6-ci-provenance-next-batch-20261112` | `docs/execution-ledger.md`, `docs/parallel-workstreams.md`; workflow file only for a proven defect | Register branch heads, exact owner runs, path boundaries and integrated gate provenance. |

### CI orchestration audit

- `parallel-workstream-ci.yml` selects the owner lane by branch prefix (`work/w1-`, `work/w2-`, `work/w3-`, `work/w7-`, `work/w8-`) and runs all lanes on `main`.
- Every owner job checks out `github.sha`; concurrency keys include `github.ref`, so one branch cannot cancel another branch's run.
- Documentation-only changes are intentionally ignored by product regression workflows. YAML syntax is run when workflow files change; do not manufacture a workflow edit merely to create a green check.
- The workflow has `workflow_dispatch` for explicit manual execution. Exact run head SHA and job/test output remain the provenance source of truth.
- No workflow defect was found in this audit; therefore W6 does not change workflow code in this batch.

Owner PASS on each latest branch SHA is mandatory before integration. Integrate W2 → W3 → W8 → W6 with path-scoped trees and source branch heads retained as additional parents. Then execute every integrated release gate against one exact executable/workflow main SHA. A later documentation-only successor does not invalidate that acceptance or require rerunning product gates when the executable and workflow trees are unchanged; record the successor SHA and verify the diff is limited to the two execution documents. This follows execution-ledger.md §2 and §76. Any executable or workflow change still requires the applicable exact-SHA hosted gates.


### Latest owner-lane evidence for this batch

- W2 exact SHA `11ffce38b9cdbb2e79dceba5f72cfb63a0be2cfa`: 367 passed; redo transaction release is synchronized before the next timeline gesture.
- W3 exact SHA `55b36f60fff45cfb51ad5596961e5b77d1ba78fd`: 378 passed, 1 skipped; AssetRef, Variant, AudioTrack lane and mask boundaries are asserted.
- W8 exact SHA `4fce2abf5212fd26ece3bbabe67763ab124f9e60`: 11 Chromium tests passed; split survives a full reload before Inspector opens.
- W2/W3/W8 workflow syntax runs all PASS. The exact run IDs and test counts are in `execution-ledger.md` §74.
- Batch-72 integrated SHA `23ce5d2...` exposed one W2 external-watch timing failure. It is corrected on the W2 owner branch; the integrated acceptance must be repeated after this batch is integrated. The earlier full regression PASS does not erase the failed parallel lane.


## 2026-11-12 W6 focused storage/watch path coverage correction

- Exact baseline main SHA: `0f75b1c24ff140e151d53bd7026ea5e57232001c`.
- W6 found that `tests/test_film_studio_external_watch_browser.py` was exercised by W2 and the Studio gate but omitted from `focused-storage-watch.yml`'s push path filter and test command. The omission meant edits to this existing external-write/recovery browser regression would not start the focused gate.
- W6 branch: `work/w6-focused-storage-watch-path-20261112`; workflow SHA `0fb16e6ca81160bd11970f290c0df0aa8d85a56b`. Change is limited to adding the existing test file to the focused workflow's trigger paths and pytest command. No product source or test assertion was changed.
- Exact branch evidence: focused storage/watch run `43169213066` PASS (187 passed, 1 skipped); workflow YAML validation run `43169213053` PASS. Product IA jobs were path-filtered SKIPPED and are not treated as PASS.
- Main SHA `0f75b1c...` gate reconciliation is recorded in execution-ledger.md §75: parallel lanes, Product IA, full Python/browser, Studio retry, Windows-native and YAML all have exact-SHA evidence. The first Studio attempt exposed one timing-sensitive external-watch browser failure; the same SHA's retry passed 366 tests, and the W2 lane passed 367 tests. Preserve the failure record; do not weaken assertions.
- The W6 integration was subsequently completed as `980fc08c12dd3fb1d8f079e30b1c744c3ec9fa71`, with main as first parent and the final W6 branch head as an additional parent. Final exact-main acceptance is recorded in the closure section below. Do not open another W1/W2/W3/W8 feature batch.
- After integration, rerun all required main gates on the single resulting SHA, including focused storage/watch (now triggered by the workflow-file change), parallel lanes, Product IA, full hosted Python/browser and Studio release gate, Windows-native publication, and workflow YAML validation. If all pass, update the final exact-SHA ledger and close this delivery batch.
- External evidence remains bounded: representative real-media snapshot performance is MISSING pending representative project media; NVIDIA live acceptance is explicit opt-in and is not triggered by ordinary push CI.

## 2026-11-12 final integrated-main closure

- Final main SHA: `980fc08c12dd3fb1d8f079e30b1c744c3ec9fa71`.
- W6 focused-watch path-filter correction and both execution documents are integrated path-scoped. The main commit preserves prior main as first parent and the final W6 branch head as an additional parent.
- Exact-SHA hosted acceptance on final main: Parallel W1/W2/W3/W7/W8 all PASS (96; 367; 378 passed/1 skipped; 2; 11); Product IA W4/W5 PASS (36; 13); Studio gate PASS (366); full Python/browser PASS (1,993 passed/2 skipped); focused storage/watch PASS (187 passed/1 skipped); Windows-native PASS (6); workflow YAML PASS. Run IDs are recorded in execution-ledger.md §76.
- The initial Studio-gate failure on prior SHA `0f75b1c...` was followed by a successful same-SHA retry and a successful final-main run. No assertions were removed or relaxed.
- Delivery scope is closed for both documented plans. No further product features or test batches should be opened. Remaining external evidence is limited to representative real-media snapshot performance (MISSING pending real project media), user-machine model-config preservation (UNKNOWN; must not be accessed by CI), and any separately authorized live-provider call (explicit opt-in; not run in this default acceptance).



## 2026-11-12 final public-media acceptance update and stop condition

- Integrated main SHA: `ad713e5cbaa633717a4d9151f17b259b9c1aea70`. The only executable-tree change in this batch is the W3 real-public-media acceptance test in `tests/test_film_full_pipeline_e2e.py`; no product source or workflow changed.
- Public source is Big Buck Bunny 480p/30s, CC BY 3.0, pinned to `chthomos/video-media-samples@997cb58f16bc3433652506910734be75bc64d768`. W3 exercises original-source download/hash, full audio/video decode, browser-compatible video plus separate PCM audio, FilmDocument video/audio tracks, Chromium preview, render, MP4 export, stream/frame/duration validation and QC.
- Exact-SHA hosted results: parallel W1/W2/W3/W7/W8 run `43173817436` SUCCESS (W3 379 passed/1 skipped); Product IA run `43173817396` SUCCESS (W4 36, W5 13); full hosted run `43173817321` SUCCESS (1,994 passed/2 skipped, zero failures/errors; Studio release gate PASS); Windows native run `43173817514` SUCCESS (6); YAML run `43173817351` SUCCESS. See execution-ledger.md §77 for job-level evidence.
- Public-sample cloud media acceptance is PASS. Performance timings and SHA-256 values are in the W3 Actions step summary. This does not close the distinct user-production-media performance benchmark, which remains MISSING until a representative production project is available.
- NVIDIA live-provider job remains SKIPPED and requires separate explicit opt-in. Local model-config preservation remains UNKNOWN and must not be inspected by CI.
- **Stop condition:** both documented product plans and all required default hosted gates are closed. Do not create another W1/W2/W3/W4/W5/W7/W8 feature or test batch. Reopen only for a reproducible documented-contract failure or an explicitly supplied external acceptance input. No further cloud-side product work is pending under the current plans.


## 2026-11-12 NVIDIA live-provider retry disposition and stop condition

- Explicitly authorized live run `43176619085` on main SHA `1e79cdf688a91f4ab31e728c3b517ce5a0e0755e`: Studio release gate and full Python/browser regression PASS. NVIDIA probe retry job `131060218475` failed to obtain a non-empty token; `APITimeoutError/ReadTimeout` after 210.84s. First attempt job `131047157788` had the same timeout after 210.71s.
- Classifier: `BLOCKED_ENDPOINT`. The actual Film AI streaming test was SKIPPED; therefore token ordering, approval safety and application-level live integration remain NOT ACCEPTED / NOT TESTED. No JUnit artifact was generated because the test did not start.
- Stop live retries after these two attempts. The NVIDIA key was present; do not misclassify this as missing credentials or as a product regression. Resume only after endpoint availability is independently established and a fresh explicit live-call authorization is given.
- No new product feature/test batch is opened. Existing delivery scope and default CI closure remain intact. External evidence still outstanding: representative user-production-media performance `MISSING` and local model-config preservation `UNKNOWN` (local-only; CI must not inspect credentials/configuration).

## OpenFilm professional-capability enhancement plan (2026-12-12)

The new six-domain target (Edit, Screening, Color, Project History, Asset Graph, Plugin Host) and full FilmDocument migration scope are defined in [video-director-capability-enhancement-plan.md](video-director-capability-enhancement-plan.md). The mandatory scope, authority, GitHub-first, exact-SHA, cleanup and local Claude rules are in [video-director-capability-enhancement-contract.md](video-director-capability-enhancement-contract.md).

These are logical work areas, not six permanent branches. Map implementation to existing lanes: Edit/Screening UI to W2 (and W7 only for shared-shell integration); project history, dependency closure, asset graph, migration and rendering semantics to W3; plugin host CI/manifest checks to W6 and shared Studio mounting to W7. Create only short-lived branches with exclusive file ownership and an exact current-main baseline. No W9+ lane or long-lived branch is introduced.

### Local worktree and temp root convention (2026-12-25)

- All new Claude Code worktrees under `<repo-root>\.claude\worktrees`; an existing external legacy worktree root is scanned only when `VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT` is explicitly set by the local operator. No personal absolute drive path is embedded in repository code or docs.
- Wrapper run temp lives under `<repo-root>\.claude\tmp\video-director-claude-runs\<run_id>`; `TEMP`/`TMP`/`TMPDIR` are redirected into the repository temp root before any helper or write, and unsafe cross-drive/out-of-repo/reparse paths fail closed. Machine temp/orphan directories are not used as a fallback.
- Session cleanup must physically remove safe merged managed worktrees with non-force `git worktree remove` before deleting the branch; clean inactive unmerged branch worktrees may lose only the checkout while retaining the branch ref. Dirty, locked, active-session, unowned/unknown-scope, and unknown-ignored-data worktrees are retained; only explicitly known rebuildable caches are disposable. `git worktree prune` is administrative metadata cleanup, not physical reclamation.
- Cleanup reports before/after inventory with actual measured sizes and per-worktree proof/result/reason; failures are `MISSING` and are never reported as reclaimed space. Active-session queries fail closed on missing CLI/launch failure/non-zero exit/invalid JSON/schema, and incomplete size scans are marked `SizeKnown=false`, excluded from `ReclaimedSizeBytes`, and reported separately in `ReclaimedUnknownSizeWorktrees`. This convention applies to all local tasks in this workstream plan without rewriting historical records above.


## 2026-12-29 owner-directed parallel code delivery constraint

The authoritative worker rule is now defined in [parallel-execution-protocol.md](parallel-execution-protocol.md) §11. Apply it to all future batches:

- A development pipeline counts only when its isolated worker changes an owned production implementation file and creates a non-empty code commit.
- Read-only audits, test-only acceptance extensions, cleanup and CI monitoring are auxiliary tasks; never report them as code-producing pipelines.
- The Coordinator must dispatch all independent evidence-backed production lanes concurrently and keep progressing other lanes while CI runs.
- Do not create speculative code edits, empty placeholder commits, or extra workers just to claim parallelism. If only one safe production defect is established, run one code lane and report the actual concurrency ceiling.
- The batch report must list each code lane's exact base/head SHA, production paths, commit, focused tests and PR/integration result.

The existing product-scope stop condition remains effective unless a reproducible documented-contract failure or explicit owner-directed external acceptance input reopens work. This requirement changes execution discipline; it does not itself authorize new product features.
