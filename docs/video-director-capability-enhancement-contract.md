# Video Director 能力增强执行约束

**适用范围：** [专业影片工程能力增强实施方案](video-director-capability-enhancement-plan.md) 全部实施任务。
**优先级：** 本约束是上述方案的强制执行合同；与旧日期计划冲突时，本文件针对能力增强任务优先。
**项目属性：** 维护者个人本机使用。

## 1. 绝对范围约束

1. 只实现实施方案列出的六个领域及其必要基础设施：Edit、Screening、Color、Project History、Asset Graph、Plugin Host，以及历史 FilmDocument 全量迁移。
2. 不得擅自增加云协作、账号、公共分享、社区、素材市场、插件商城、商业多租户或无关 AI 功能。
3. 不做许可法律分析、不把公共分发或商业授权设计加入本项目技术门禁。本项目按个人本机使用设计。
4. 不因参考 OpenFilm 而整体替换现有 Video Director 架构。允许按需直接移植 OpenFilm 的可复用模块，但必须适配本项目的 FilmDocument、revision、项目路径、Windows 环境和测试。
5. 不重复实现已经存在的时间线、Asset Catalog、Project Manifest、Preview、Runtime、Renderer、watcher 或迁移器。先证明缺口，再扩展现有入口。
6. 任何超出六个领域和必要基础设施的新增功能，必须先向维护者说明为什么是必要依赖并获得明确授权。

## 2. 权威数据与写入约束

- 项目初始化 FilmDocument 后，`film.html` 是唯一影片时间线权威。CompositionIR 不得恢复为第二写入源。
- 所有影片写操作通过 revision-checked FilmDocument 操作提交；保留稳定 clip/track ID。
- AI 产出只读提案；确认前不写入正式文档。
- Review/Screening 数据可以独立保存为工程元数据，但不得复制或维护第二条时间线。
- Color grade、LUT、scene、font、script、media 和 review state 必须能进入 Project History 的依赖闭包。
- Plugin API 不得直接覆盖 `film.html`，不允许绕过 project lock、revision 或路径安全检查。
- Render/Preview/Screening 必须引用同一个 project revision 和可验证的资源快照。

## 3. 开发入口：GitHub 优先

### 必须优先远端完成的工作

- 代码和文档检索、历史提交/分支/PR/CI 状态核对。
- 不依赖本机媒体的数据模型、纯函数、API、UI 组件和单元测试。
- GitHub-hosted CI 可完整覆盖的 Linux/Chromium 测试。
- OpenFilm 源码对照、模块移植和静态依赖审计。
- 文档、Manifest、迁移字段清单、任务卡和验收报表结构。

### 只有这些情况才交给本地 Claude Code

- 读取真实本地项目目录和历史 Composition 数据；需要证明历史项目覆盖率。
- Windows 文件锁、NTFS/reparse point、长路径、大小写和原子替换。
- 实际 FFmpeg/FFprobe、Chromium/Edge 媒体解码、真实 MP4 播放和逐帧画面验收。
- 本地素材、字体、LUT、历史项目资源依赖不能安全上传 GitHub。
- 本地 React bundle/renderer build 是 CI 无法覆盖的具体故障复现。

不得仅因为“本地环境已经准备好”就把普通开发交给 Claude Code；不得让 Claude Code 重复执行 GitHub 已经有证据的只读检查或全量 CI。

## 4. 分支与集成约束

本仓库现行 [Parallel Execution Protocol](parallel-execution-protocol.md) 继续有效。

1. 每批任务先冻结最新 `origin/main` 的 40 位 SHA。
2. 只有存在明确写入任务时才创建短期分支；只读审计不创建分支。
3. 分支命名遵循现有 CI 可识别的 `work/wN-<topic>`。不得创建 `feature/`、随机日期分支、长期个人分支或新增长期 W9+ lane。
4. 同一文件同一时间只有一个写入 owner；task card 必须列出精确 OWNED_FILES、NO_TOUCH、依赖和验收。
5. 一个有边界的任务使用一个分支和一个小 PR；不得为了六个领域机械创建六条分支。只有文件所有权不重叠、依赖已满足、CI 能独立验收时才并行。
6. `main` 是唯一集成分支。沿用现有 PR-only 集成规约，不直接把完成的功能分支推入 main。
7. 每个 PASS 必须绑定最终完整 SHA、具体业务行为、测试结果和 CI Run ID；旧 SHA 的结果不得沿用。
8. 分支合入 main 后，远端短期分支按仓库 PR 规则删除；本地已合并分支必须按第 8 节清除。

## 5. 并行执行约束

- 采用“冻结基线 + 独立文件所有权 + 小批次集成 + exact-SHA hosted CI”。
- 远端实现与本地真实数据验收可以并行，但禁止两个 owner 同时修改共享文件。
- 共享合同（FilmDocument schema、project lock、Asset Reference、History format、Plugin API、Color schema）必须有唯一 writer。
- 某个 CI job 等待时推进其他已解锁、文件不冲突的任务；不重复跑相同 SHA 的相同测试，不以网络或人工负例不足为由停下与其无关的远端工作。
- 不建立重复监控 loop、cron、提醒任务或临时工作流。一个 Claude Code 会话只运行一个 in-session `/loop 5m /parallel-watch`。
- 不把文档完成、测试新增或分支创建写成产品功能 PASS。

## 6. 个人数据与本地资源

- 用户项目、真实媒体、模型权重、API key、模型配置、私人路径、真实旁白和人工标注留在本地。
- GitHub 只接收必要的脱敏摘要、哈希、状态和复现所需 fixture；不上传真实项目目录或原始媒体。
- Hosted CI 使用 GitHub-hosted runner。不得用 self-hosted、WSL 或用户开发机作为 GitHub Actions runner。
- 不为 Color、Screening、History 或 Plugin Host 默认增加网络依赖；只有用户现有可选服务明确需要时，才按现有 provider 安全合同接入。

## 7. 验收与状态

允许状态：`PASS`、`FAIL`、`MISSING`、`UNKNOWN`、`BLOCKED`、`NOT_APPLICABLE`。

- PASS：业务行为在声明环境和 exact SHA 上被直接证明。
- FAIL：存在可复现的合同违反。
- MISSING：实现或要求的证据不存在。
- UNKNOWN：证据不足，不能判断。
- BLOCKED：有明确外部依赖阻止安全执行。
- NOT_APPLICABLE：该验收项不适用并注明理由。

不得把 MISSING/UNKNOWN 升级为 PASS。文档任务的本机验收可为 NOT_APPLICABLE；涉及 Windows/实际媒体/历史数据的任务，未完成本机验收时整体仍为 MISSING。

## 8. 本地已合并分支清理——强制门禁

**每次 Claude Code 执行开始前和结束后都必须执行本地已合并分支清理。已合并到最新 `origin/main` 的本地分支不允许长期残留。**

唯一清理入口：

```powershell
git fetch origin --prune
pwsh -NoProfile -ExecutionPolicy Bypass -File .\tools\cleanup_merged_local_branches.ps1 -Remote origin -BaseRef refs/remotes/origin/main -Apply
```

规则：

1. 先 fetch，使用最新 `refs/remotes/origin/main` 判断是否 merged，不能用过期本地 main 猜测。
2. 只有以下两条证据链之一成立才可删除：① 分支 tip 是 `refs/remotes/origin/main` 的祖先（普通 merge）；② GitHub 上存在 state=MERGED 的 PR，其 `headRefOid` 等于本地 branch tip 或本地 tip 是该 head 的祖先（squash/rebase merge），且该 PR 的 merge commit 已包含在最新 `origin/main` 中。GitHub 查询必须完整分页，不能用固定条数截断索引；查询失败、PR 已关闭未合并、或本地在合并后又新增 commit 时，一律保留。
3. 删除前如果该分支正被某 worktree checkout，先核对该 worktree 无 tracked/untracked 修改且未被 `git worktree lock` 锁定，再将该 worktree detach 到同一 commit；不改动文件内容。锁定 worktree 的 branch 永远保留，并报告 lock reason。
4. 当前 worktree 有未提交修改时，不得 reset、stash、clean、覆盖或强行切换；该当前分支只可保留并明确报告，不能为了清理而丢失用户修改。
5. 未合并、无法确认、含未提交修改、受锁定或无法核验的分支必须保留；不能用 `-D` 绕过祖先校验。
6. 禁止使用 `git clean -fdx`、`git reset --hard`、批量删除所有分支或删除不在 `origin/main` 历史中的分支。
7. 清理后再次核对 `git branch --merged origin/main`，除受保护的 main/current dirty branch 外，不应残留可删除分支。
8. 回报 CLEANED_BRANCHES、RETAINED_BRANCHES、RETAIN_REASON 和清理脚本 exit code。若有可删除分支残留，状态不能写 PASS。

`tools/cleanup_merged_local_branches.ps1` 是唯一分支清理实现；不得在各次任务临时拼接不受控的删除命令。

## 9. 每次运行临时文件清理——强制门禁

使用：

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File .\tools\Invoke-ClaudeCodeRun.ps1
```

该 wrapper 为本次 Claude Code 会话创建唯一 OS Temp 子目录，并将 `TEMP/TMP/TMPDIR` 指向该目录；退出时在 finally 中执行一次分支清理并删除本次目录，只有这两步都完成后才恢复环境变量。因此 wrapper 自身（含 post-run 清理）产生的临时文件也落在本次 run temp 内。

- 运行产生的临时日志、patch、诊断导出、临时构建副本必须写入本次 run temp。
- 需要长期保留的证据只保留脱敏摘要和必要 CI 链接；临时原始文件在报告完成后清除。
- 不把临时产物写入 repo 根目录；不要删除 node_modules、模型缓存、用户素材、用户数据或其他会话目录。
- 若 Claude Code 被强制终止导致 finally 未执行，下次启动必须识别并清理可证明已结束的本次 run 临时目录；不得删除仍由活动进程占用的目录。

## 10. 阻塞处理

不能只报告“blocked”。必须给出：
- 确切阻塞文件/任务/验收项；
- 为什么现有远端或现有工具无法推进；
- 一个可执行修复方案；
- 该修复是否改变用户功能范围；
- 当前可并行继续的其他任务。

除非缺少的确实是用户授权、真实私人数据或必须由用户操作的物理步骤，否则不要把问题抛回用户。

## 11. 强制交付回报格式

每次执行结束按以下格式报告，不写泛泛进度：

```text
BASE_SHA:
FINAL_SHA:
CHANGED_FILES:
IMPLEMENTED:
NOT_IMPLEMENTED:
REMOTE_CI:
  workflow / run_id / tested_sha / conclusion
LOCAL_CLAUDE:
  REQUIRED: YES|NO
  COMMANDS:
  tested_sha:
  result:
  evidence:
BRANCH_CLEANUP:
  exit_code:
  cleaned:
  retained:
  retained_reason:
TEMP_CLEANUP:
  run_temp:
  removed: YES|NO
  remaining:
STATUS:
  each item: PASS|FAIL|MISSING|UNKNOWN|BLOCKED|NOT_APPLICABLE
NEXT_ACTION:
```

不得把“已提交”“PR 已合并”或“CI 已启动”写成 PASS。
