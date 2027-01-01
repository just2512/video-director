# Claude Code 本地执行 Runbook

**用途：** 仅当 [执行约束](video-director-capability-enhancement-contract.md) 判定需要 Windows、本机真实项目/媒体或本地构建验收时使用。
**默认策略：** 先通过 GitHub 查询和 GitHub-hosted CI 推进。无需本机事实时，不启动本地 Claude Code。

## 1. 每次启动的唯一命令

在 Windows PowerShell 中进入仓库根目录，执行：

```powershell
Set-Location "<repo-root>"
pwsh -NoProfile -ExecutionPolicy Bypass -File .\tools\Invoke-ClaudeCodeRun.ps1
```

不要直接使用裸 `claude` 启动本项目任务。wrapper 在启动前后执行已合并本地分支清理，并为本次会话隔离临时目录。把 `<repo-root>` 替换成维护者电脑上的 checkout 路径；不得将该私人路径写入 Git。

- wrapper 的临时根目录固定由仓库根派生：`<repo-root>\.claude\tmp\video-director-claude-runs\<run_id>`；不读取 `GetTempPath()`，不回退到系统盘或仓库外路径。跨盘符、仓库外或路径链上存在 reparse point/符号链接时直接失败关闭（fail-closed），不得写入。
- 新 worktree 默认根目录统一为 `<repo-root>\.claude\worktrees`。历史遗留的外部 worktree 根目录只有在显式设置 `VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT` 时才纳入扫描；不得在代码或文档中硬编码个人绝对路径。

## 2. 本地预检命令

如果需要手动诊断，依次执行：

```powershell
git rev-parse --show-toplevel
git status --short --branch
git rev-parse HEAD
git fetch origin --prune
git rev-parse refs/remotes/origin/main
git branch --merged refs/remotes/origin/main
git worktree list --porcelain
pwsh -NoProfile -ExecutionPolicy Bypass -File .\tools\cleanup_merged_local_branches.ps1 -Remote origin -BaseRef refs/remotes/origin/main -Apply
git branch --merged refs/remotes/origin/main
```

- dirty paths 必须先列明，不得覆盖或清理。
- 先完成安全的已合并分支清理，再分配本地任务。
- 如果当前分支已经合入 main 且 worktree clean，清理脚本可安全切换到 main 并删除该本地分支。
- 如果当前分支尚未合入，必须保留；不能为了让列表为空而强制删除。
- 如果当前分支已合入但仍有未提交修改，必须保留并报告，先保存/提交用户有价值的改动，再清理。
- 清理范围仅限已注册且归属本仓库的托管根目录 worktree（默认 `<repo-root>\.claude\worktrees`，以及显式 `VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT` 指定的遗留根）。脚本输出 `WorktreeRoots`、`WorktreeInventory`（路径、owner、HEAD、status、ignored 分类、lock、active session、实际 `SizeBytes`/`SizeKnown`/`SizeReason`/`SizeErrors`、merged proof、result、reason）、`ReclaimedSizeBytes`、`ReclaimedSizeComplete`、`ReclaimedUnknownSizeWorktrees`、`RemovedWorktrees`、`RetainedWorktrees`、`UnregisteredManagedDirectories`/`UnregisteredManagedDirectoryInventory` 与 `MissingOperations`。
- 对安全且已证明合并的 worktree，脚本先执行非 force 的 `git worktree remove <path>` 物理删除 checkout，验证目录消失且不再注册，再删除对应已合并分支；detached worktree 必须凭精确 HEAD 的合并证明才可删除。
- 未合入但 clean、非活跃、归属明确的托管 worktree，可只删除 checkout 并明确保留分支 ref（`REMOVED_CHECKOUT_BRANCH_RETAINED`），不得删除分支或提交。
- dirty、locked、活跃 Claude 会话使用中、非托管/未知归属、或含未知 ignored 内容的 worktree 必须保留并说明原因；只允许把明确可重建的缓存路径（`__pycache__`、`.pytest_cache`、`.ruff_cache`、`.mypy_cache`、`node_modules`、`*.pyc`）视为可丢弃，其余 ignored 内容按用户数据处理。
- 活动会话查询必须 fail-closed：`claude` CLI 缺失、启动失败、非零退出（即使 stdout 为空）、空输出、JSON 解析失败或 schema 无效都视为查询失败，保留所有候选 worktree 并记录 `active_session_query_failed:<reason>`（`Available=false` 或 `Failed=true` 均阻断删除）；只有退出码为 0 且返回合法 JSON 数组时才可判定无活动会话。
- 大小测量在删除前实际遍历文件（跳过 reparse point），每条 inventory 记录 `SizeBytes`、`SizeKnown`、`SizeReason`、`SizeErrors`；任何枚举/元数据读取失败都令 `SizeKnown=false` 且不进入 `ReclaimedSizeBytes`。磁盘删除成功但测量不完整的 worktree 单独记录在 `ReclaimedUnknownSizeWorktrees` 并置 `ReclaimedSizeComplete=false`；不得把不完整测量声称为完整 GiB 回收量。
- 物理删除失败、目录仍存在或 admin 元数据/分支状态不一致时，必须报告 `MISSING` 并保留分支与目录证据；`git worktree prune` 只清理 admin 元数据，不等于删除 worktree。

## 3. Claude Code 首轮提示词

在 wrapper 打开的 Claude Code 会话里，粘贴：

```text
本次任务必须遵循仓库规约，不要先写代码或创建分支。

1. 按以下顺序完整阅读项目规约：
   AGENTS.md → CLAUDE.md → docs/parallel-execution-protocol.md →
   docs/video-director-capability-enhancement-plan.md →
   docs/video-director-capability-enhancement-contract.md →
   docs/claude-code-local-execution-runbook.md。
2. 运行 git status --short --branch、git rev-parse HEAD、
   git fetch origin --prune、git rev-parse refs/remotes/origin/main。
3. 运行 tools/cleanup_merged_local_branches.ps1，清理所有能证明已合入最新
   origin/main 的本地分支；不得删除未合并分支，不得 reset/clean 用户修改。
   「已合入」的判定有两条证据链：分支 tip 是 origin/main 的祖先（普通 merge），
   或 GitHub 上存在 state=MERGED 且 headRefOid 等于本地 branch tip（或本地 tip
   是其祖先）的 PR，其 mergeCommit 已进入 origin/main（squash/rebase merge）。
   仅有本地 ancestry 会漏掉 squash 合并的分支；PR 索引必须完整分页读取，不能用
   固定条数截断。gh 不可用、查询失败、PR 已关闭未合并、或合并后本地又新增
   commit 时，无法证明的分支一律保留并报告，不得猜测删除。
4. 优先检查 GitHub 上任务分支、PR、Actions 和 exact SHA。能在 GitHub/CI
   完成的工作不要转到本地。
5. 只有确认需要 Windows、真实历史项目/素材、FFmpeg/Chromium/Edge、
   NTFS 文件锁或本地构建时，才执行本地命令。
6. 本次所有临时产物写入当前 VIDEO_DIRECTOR_RUN_TEMP；结束时必须清理。
7. 不增加本方案之外的功能；不修改私人素材、模型权重、密钥或模型配置。
8. 结束时按 contract 第 11 节格式汇报，并再次执行本地合并分支清理。
```

## 4. 允许的本地执行类型

### A. Windows 路径、锁、原子写入

只运行与所修改模块直接相关的测试。优先从任务卡/CI 失败中提取具体 test node，不做无目的全量测试。

```powershell
python -m pytest -q --tb=short tests/test_storage_durability.py
python -m pytest -q --tb=short tests/test_project_storage_path.py
python -m pytest -q --tb=short tests/test_asset_catalog_windows_process.py
```

只运行与任务实际涉及的测试文件；上面的命令是已有相关测试示例，不代表每个任务都要全跑。

### B. FilmDocument / Edit / Screening 本地验收

使用真实项目时必须先读取该项目的 film.status/当前 revision；项目 ID、媒体内容和绝对路径不得提交到 Git。

```powershell
python -m video_director film status --project-id PROJECT_ID
python -m video_director film validate --project-id PROJECT_ID
python -m video_director film look --project-id PROJECT_ID --revision CURRENT_REVISION
```

只有需要最终成片/真实编码验收时才执行 render，并且 revision 必须取自紧邻的 status：

```powershell
python -m video_director film render --project-id PROJECT_ID --expected-revision CURRENT_REVISION
```

必须核对 contact sheet、MP4、QC、rendered_revision 和 current_revision_match；不能只报告命令 exit code。

### C. 历史项目全量盘点 / 迁移

实施方案中的扫描器和批量迁移器属于后续开发交付。在对应工具文件正式合入 main 前，不得捏造 CLI，也不得通过临时脚本猜测历史项目数量。

当 `tools/audit_film_project_migrations.py` 合入后，按该工具的 `--help` 和任务卡执行只读扫描；扫描结果与 JSON 报告写入 `$env:VIDEO_DIRECTOR_RUN_TEMP`。严禁将真实项目目录、媒体、旁白、人工标签或原始 Composition JSON 上传 GitHub。

当 B3 批量迁移协调器合入后，使用仓库唯一执行入口 `tools/run_film_migration_batch.py`；它只调用现有 `run_film_migration_batch()`，不实现第二套迁移逻辑。必须在 wrapper 会话中执行，报告可选写入本次 `VIDEO_DIRECTOR_RUN_TEMP`。不要由 CLI 覆盖用户配置的 `VIDEO_DIRECTOR_STORAGE_ROOT`；显式 `--storage-root` 必须与当前配置一致，否则协调器拒绝执行。

先读取配置中的存储根并执行全量只读 dry-run（默认不写入）：

```powershell
$storageRoot = python -c "from video_director import config; print(config.composer_storage_root(create=False))"
python .\tools\audit_film_project_migrations.py --storage-root "$storageRoot" --output "$env:VIDEO_DIRECTOR_RUN_TEMP\migration-census.json"
python .\tools\run_film_migration_batch.py --storage-root "$storageRoot" --output "$env:VIDEO_DIRECTOR_RUN_TEMP\migration-dry-run.json"
```

核对 `inventory_complete=true`、`unknown_count=0`、每项目唯一终态、source SHA、film.html authority、依赖闭包、显式 Variant 和 warning。默认报告不暴露真实 project ID；需要确认某项目的 Variant 时，可在本机输出使用 `--include-ids`，不得上传报告。

只有任务卡明确授权写入、dry-run 已逐项审查且所需 Variant 已确认后，才执行全量 apply（不默认接受 warning）：

```powershell
python .\tools\run_film_migration_batch.py --storage-root "$storageRoot" --apply --output "$env:VIDEO_DIRECTOR_RUN_TEMP\migration-apply.json"
```

只有已逐项审查且明确接受单个项目的 warning 时，才允许对一个项目运行 `--accept-warnings --project-id PROJECT_ID`；该选项拒绝全量或多项目批量接受。多 Variant 项目必须传入真实选择，例如 `--variant "PROJECT_ID=VARIANT_ID"`。可用 `--project-id PROJECT_ID` 限定单项目验证，但部分批次的 `terminal_classification_complete` 必须保持 false，不得宣称全量迁移完成。禁止对全量项目无差别自动接受 warning。

### D. Project History / Asset Graph

本机验收至少覆盖：项目目录移动、路径含空格/Unicode、文件被替换、素材丢失、历史版本 restore、恢复中断和项目根目录已有个人 `.git` 的隔离。

只输出相对路径、文件大小、SHA-256、错误码和状态；不要输出视频帧、私人文件名清单或绝对路径。

### E. Color / LUT

首阶段只按任务卡测试 SDR Rec.709。用仓库 fixture 和受控本机样本验证：
- LUT 文件合法性、内容 SHA 和输入范围；
- Preview/Screening 和 FFmpeg 输出使用相同 grade revision；
- 选定帧像素差异及色域/范围异常；
- Grade 文件与 FilmDocument 的同事务 Undo/Redo。

不要使用未经核准的用户 LUT/私人媒体制作公开 fixture。

## 5. 临时文件和进程规则

- 当前会话临时根目录由 wrapper 设置为 `$env:VIDEO_DIRECTOR_RUN_TEMP`（位于 `<repo-root>\.claude\tmp\video-director-claude-runs\<run_id>`），且 wrapper 绝不把系统盘临时目录作为 bootstrap 或 fallback。
- `TEMP`/`TMP`/`TMPDIR` 在 dot-source `ClaudeRunTemp.ps1`、创建目录、清理扫描或任何可能写文件的动作之前，先重定向到仓库内 `<repo-root>\.claude\tmp`；确认目录安全后才切到本次 run temp，并在子进程中与 `VIDEO_DIRECTOR_RUN_TEMP` 保持一致。路径跨盘符、位于仓库外或路径链包含 reparse point/符号链接时立即失败关闭，不创建/写入任何目录。
- 浏览器截图、contact sheet、诊断 JSON、临时 MP4、patch、测试导出和日志默认写入该目录。
- 只有被明确要求作为交付物或必须进入 Git 的脱敏结果才能移动到仓库指定目录。
- 不在仓库根目录创建 `tmp/`、`temp/`、`output-debug/` 等临时文件夹。
- 不删除缓存、依赖目录或用户数据；不使用 `git clean` 或 `git reset --hard`。
- 测试/构建结束后关闭本次启动的子进程，检查退出码；wrapper finally 删除本次 run temp。
- 每次运行使用命名 Windows Job `Local\VideoDirectorClaudeRun_<run_id>` 作为进程生命周期权威：Claude 以 suspended 创建、加入 Job 并验证后才恢复执行；Job 设置默认限制（无 kill-on-close、无 breakaway）。Job 仍有活动成员或查询失败时，run temp 必须保留。
- 命名 Job 在最后一个句柄关闭后会丢失名称（即使成员仍存活），因此一个 Job 外的 keeper 进程持有名称。只有 keeper 成功查询到 `ActiveProcesses == 0` 后，才原子发布 `job-empty.marker`（含 run_id、job_name、0 活动数、keeper 身份与观测时间）。下次扫描若 Job 名称不存在但标记缺失、损坏或 run_id/job_name 不匹配，一律按 UNKNOWN 保留；只有标记有效或 Job 可直接查询为空时才删除。
- 上一次被强制终止（未走 finally）留下的 run temp 不会自动消失：下次启动时 wrapper 会扫描 `video-director-claude-runs/`，按上述 Job/标记规则判断；元数据缺失/损坏、Job 有成员、标记无效或文件被占用时保留并报告 `ORPHAN_TEMP_RETAINED` 与原因，不得强行删除。
- 如果进程无法结束或临时文件被占用，报告具体 PID/path 并标记 TEMP_CLEANUP=MISSING；不得假报清理完成。

## 6. 结束前强制命令

```powershell
git status --short --branch
git fetch origin --prune
pwsh -NoProfile -ExecutionPolicy Bypass -File .\tools\cleanup_merged_local_branches.ps1 -Remote origin -BaseRef refs/remotes/origin/main -Apply
git branch --merged refs/remotes/origin/main
git worktree list --porcelain
```

wrapper 正常退出后会执行同样的清理并删除当前 run temp。Claude Code 必须核对 wrapper 输出中的 `CleanupStatus`、`RemovedWorktrees`、`RetainedWorktrees`、`MissingOperations`、`WorktreeRoots`、run-temp 路径与退出码；物理 worktree 删除失败、`CleanupStatus=MISSING`、临时目录仍存在、仍有可删除的已合并本地分支，或机器/仓库外临时目录出现新项目临时目录时，不得宣称本次运行全部完成。

## 7. 固定回复格式

不要输出流水账。只按以下结构汇报：

```text
TASK_ID:
BASE_SHA:
LOCAL_HEAD_BEFORE:
LOCAL_HEAD_AFTER:
LOCAL_BRANCH_BEFORE:
LOCAL_BRANCH_AFTER:
DIRTY_PATHS_BEFORE:
LOCAL_COMMANDS:
TESTS:
  command:
  exit_code:
  tested_sha:
  result:
REAL_DATA:
  accessed: YES|NO
  project_count:
  summary_path:
  raw_data_uploaded: NO
BRANCH_CLEANUP:
  exit_code:
  cleaned_branches:
  retained_branches:
  retained_reasons:
TEMP_CLEANUP:
  run_temp:
  removed:
  remaining:
LOCAL_ACCEPTANCE: PASS|FAIL|MISSING|NOT_APPLICABLE
EVIDENCE:
UNRESOLVED:
NEXT_ACTION:
```

每个 PASS 必须包含 exact SHA、命令、exit code 和可核验结果。未运行写 MISSING/NOT_APPLICABLE，不得猜测。
