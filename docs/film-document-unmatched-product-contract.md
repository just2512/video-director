# FilmDocument `UNMATCHED` 产品行为契约

- 状态：v1 产品契约；截至 2026-12-08，主要产品链路已合入 main。全量历史项目迁移审计仍为 UNKNOWN；本文件不以代码存在替代精确 SHA / CI 验收。
- 权威事实源：已迁移项目以 FilmDocument（`film.html`）为编辑、预览和导出的事实源。
- 基线：`main` 上 FilmDocument 首批数据表示（PR #215）及整合基线 PR #219。
- 相关实施规约：[`asset-intelligence-free-embedding-plan.md`](asset-intelligence-free-embedding-plan.md)。
- 适用范围：FilmDocument 中未找到可用素材的镜头需求；不覆盖 CompositionIR 中用户有意保留的空白段。

## 1. 产品语义与规范表示

`UNMATCHED` 表示“镜头需求仍未获得可用素材”，不是空白镜头，也不是已经找到素材。它必须作为独立、可持久化的时间线片段存在，便于定位、补素材、审计和阻止误交付。

规范结构：

```json
{
  "tag": "unmatched",
  "id": "document-wide-stable-clip-id",
  "attrs": {
    "at": "12.5",
    "data-unmatched-duration": "3.0",
    "data-unmatched-requirement": "镜头需要呈现的可见内容",
    "data-unmatched-reason": "NO_CANDIDATE"
  }
}
```

字段约束：

| 字段 | 契约 |
|---|---|
| `tag` | 固定为 `unmatched`，不可改写为 `gap` 或普通媒体标签来隐藏未解决状态 |
| `id` | 非空、在整个 FilmDocument 中唯一且在 move/trim/保存/重开/撤销重做中稳定 |
| `attrs.at` | 有限数值且不小于 0，单位为秒 |
| `attrs.data-unmatched-duration` | 必须显式存在，有限且严格大于 0，单位为秒；不得从媒体 URL 或源区间推导 |
| `attrs.data-unmatched-requirement` | 非空文本，去除首尾空白后最多 2000 个字符 |
| `attrs.data-unmatched-reason` | 记录结构化原因；缺失或空值由创建入口规范化为 `UNSPECIFIED`，默认无候选原因为 `NO_CANDIDATE` |

禁止事项：

1. `UNMATCHED` 不得包含 `src` 或 `data-asset-id`，不得伪造媒体 URL、素材 ID 或假媒体引用。
2. 不得以第一个候选、素材列表顺序或任何兜底素材替代未匹配状态。
3. 不得把未匹配时长、需求文本、原因或稳定 ID 静默丢弃。
4. 只有用户明确选定真实素材且该素材通过资源校验后，才可用真实媒体片段替换该占位项；替换必须保留可追溯的编辑历史。
## 2. 与 IntentionalGap / CompositionIR 的边界

`UNMATCHED` 与 `IntentionalGap` / CompositionIR `LayerType.gap` 是不同业务概念：

- `UNMATCHED`：存在镜头需求，但素材缺失；是未解决状态，必须在时间线和 QC 中可见。
- `gap` / `IntentionalGap`：用户或上游编辑流程有意保留的空白，不代表素材检索失败。

禁止将 CompositionIR 的 gap 自动转换成 `UNMATCHED`，也禁止将 `UNMATCHED` 伪装成 gap 以绕开 QC 或导出门禁。

FilmDocument 的 gap 是独立的一等 source-less 黑场片段，不是缺失素材占位。规范字段包括 tag=gap、文档内唯一稳定 ID、非负绝对起点 at、显式正时长 data-gap-duration，以及可选的来源 scene/layer/track 标识与锁定状态。

gap 不得包含 src、data-asset-id、媒体源区间或可隐藏黑场的样式。CompositionIR LayerType.gap 迁移时按 scene.start + layer.start 计算绝对起点并保留来源元数据。Runtime 在半开区间 [at, at + data-gap-duration) 内覆盖整个 stage 显示不透明黑场，结束边界立即隐藏，不发起媒体请求。移动、修剪、切分和波纹删除仅修改时间区间及稳定 ID，不读取媒体源区间。gap 不进入 UNMATCHED QC 或正式导出阻断统计。

旧 CompositionIR Renderer 的黑帧能力仅是上游语义证据；FilmDocument schema、迁移、Runtime、事务和最终 MP4 导出仍须分别通过各自验收，不能相互外推为 PASS。

## 3. 时间线事务与 Studio 行为

### 3.1 Timeline

- `UNMATCHED` 必须作为一等时间线片段呈现，视觉上与真实媒体区分，并显示镜头需求和未匹配原因。
- 选中片段后，Inspector 显示稳定 clip ID、需求、原因、时间位置和显式时长。
- 不得在 Inspector 中显示虚构的媒体 URL、素材 ID、源入点/出点或媒体控制。
- 时间线布局、移动、缩放、保存和重开必须保留 `UNMATCHED` 身份与时长。

### 3.2 编辑事务

| 操作 | v1 行为 |
|---|---|
| Move | 只更新时间位置/轨道归属；保持 `tag`、ID、显式时长、需求和原因 |
| Trim start | 更新开始时间，并同步减少显式时长；不得读取或生成媒体源区间 |
| Trim end | 只更新显式时长；不得读取或生成媒体源区间 |
| 零/负时长 | 在持久化前拒绝，原 FilmDocument 不得部分变更 |
| Split | v1 明确拒绝，返回 `UNMATCHED_SPLIT_UNSUPPORTED`（HTTP 422），不得生成两个需求 ID 或丢弃其中一个 |
| Delete | 只能由明确的用户删除操作触发，并纳入现有 revision / undo / redo 事务；自动匹配失败、重排或普通编辑不得静默删除 |

真实素材替换是单独的显式操作：用户选择具体素材后，系统验证素材引用和时间范围，再提交一次可撤销事务。未完成替换前，片段仍是 `UNMATCHED`，不得预先写入 `src` 或 `data-asset-id`。
## 4. Preview / Renderer

Studio Preview 必须对 `UNMATCHED` 显示可辨认的未匹配 slate，而不是黑屏、空白、破损媒体图标或假视频画面。slate 至少显示：

- “未匹配素材 / 待补镜头”状态；
- 原始镜头需求；
- 未匹配原因（缺失时显示 `UNSPECIFIED`）。

slate 必须精确覆盖该片段在时间线上的 `at` 至 `at + data-unmatched-duration` 区间；区间外必须隐藏。它不得创建或请求媒体资源，不得赋予 `src` 或 `data-asset-id`。

Studio Preview 可用于编辑和定位，不等于正式交付。离线 Renderer / 导出器必须独立遵循第 6 节，不得把 Preview slate 能显示误认为已经具备正式占位导出能力。

## 5. QC 契约

QC 必须扫描 FilmDocument 中全部轨道的全部 clip，按文档顺序报告每个未匹配项；clip ID 唯一性是整个 FilmDocument 范围，不限于 unmatched 片段。

有效未匹配项产生一个阻断项：

- `code`: `UNMATCHED_SLOT_PRESENT`
- `severity`: `BLOCKING`
- `blocking`: `true`

定位和诊断字段必须至少包括：

- `clip_id`、`track_id`；
- `at`、`duration`；
- `requirement`、`reason`；
- `track_index`、`clip_index`。

无效结构（例如 ID 缺失/重复、轨道 ID 缺失、attrs 非对象、位置/时长非法、需求为空/超长、原因非法、包含 `src` 或 `data-asset-id`）必须产生 `UNMATCHED_SLOT_INVALID`，严重级别为 `ERROR` 且 `blocking=true`。无效槽不能被当成“没有未匹配项”。

QC payload 不得复制来源路径、URL、凭据或真实素材 ID。普通媒体片段和有意的 `gap` 不产生 `UNMATCHED` 阻断项。

只要存在有效或无效未匹配项，正式交付 QC 就不能报告无条件 `PASS`。独立规则构建器返回正确 issue，仅证明规则实现；必须接入生产 QC 报告、导出门禁并通过集成验收，才算生产 QC 完成。
## 6. 导出策略

### 6.1 默认正式导出

默认模式必须阻止含有任意 `UNMATCHED` 项的正式导出：

1. 在创建正式 render run、启动 Chromium 或调用 Renderer/FFmpeg 之前完成检查。
2. 以结构化响应拒绝，HTTP 状态为 `409`，错误码为 `UNMATCHED_SLOTS_PRESENT`。
3. 响应包含未匹配片段的稳定 ID、轨道和时间位置，便于回到时间线处理。
4. 阻断不得写出 MP4、发布目录、成功 QC 记录或伪造的完成状态。
5. 检查和 render run 必须绑定相同的 FilmDocument revision；检查后文档发生变化时，必须按 revision 冲突处理，不能继续使用旧检查结果。

### 6.2 显式非最终占位导出

只有用户通过明确的 API/UI 选项显式选择 `unmatched_export_mode="placeholder"`，才允许进入占位导出路径。该路径必须：

- 对每个未匹配项输出与其时间线区间等长的 slate，不调用或伪造源媒体；
- 在 QC / 交付元数据中设置 `delivery_status="NON_FINAL"`；
- 返回 `unmatched_slot_ids`，列出仍未解决的全部片段；
- 保留阻断/未解决诊断，不得把含未匹配项的结果标记为正式 `PASS` 或 Final；
- 与默认阻断路径分开测试，不能通过更改默认值、静默回退或用户未察觉的自动降级进入该模式。

**实现状态更新（2026-12-08）：** 上述早期限制已由后续合并覆盖：PR #228 已在 WorkflowRun 注册、Chromium / Renderer 启动前执行默认正式导出阻断，并对有效/无效槽返回结构化 HTTP 409 诊断；PR #238 已增加用户显式确认的 NON_FINAL 占位导出，保留 `delivery_status=NON_FINAL`、`unmatched_slot_ids` 和阻断诊断。默认正式导出仍为 final-only，不能自动降级为 placeholder。

## 7. 验收范围与状态纪律

| 子系统 | 完成条件 | 当前基线判断 |
|---|---|---|
| Document schema / serialization | canonical tag/attrs、校验、保存/重开无损 | 初始数据表示（#215）及 CompositionIR unmatched → FilmDocument 迁移连接（#284/#289）已合入；全历史项目迁移审计仍 UNKNOWN |
| Save / history | move/trim/delete revision 正确，undo/redo 保持身份 | MERGED（#224：Move/Trim 保留身份与需求字段，非法时长和 v1 Split fail-closed；真实素材替换不在该 PR 范围） |
| Timeline / Inspector | 视觉区分、显示需求/原因、不显示虚构媒体字段 | MERGED（#226） |
| Preview slate | 真实 Runtime 展示需求/原因、严格按时长显隐 | MERGED（#226） |
| QC rules | valid/invalid 两类 blocker 规则和完整定位 | MERGED（#223 规则、#234 生产 CLI/MCP wiring、#237 parser-rejected malformed slot diagnostics） |
| Default export guard | 默认 409，render run / Renderer 前阻断，revision 安全 | MERGED（PR #228；主线已集成） |
| Explicit placeholder export | slate 渲染、NON_FINAL 元数据和 QC 不误报 PASS | MERGED（PR #238；显式 NON_FINAL 模式） |
| Migration | gap 与 unmatched 语义区分，历史时长/状态无损或显式告警 | UNKNOWN（PR #242 已合并；merge SHA Full CI PASS；历史迁移全覆盖仍未审计） |

当前 Migration 记录补充（2026-12-06）：

- PR #242 已合并为 `8019900b83f93448647e9e38524053281c55da09`；PR #244 后续合并为 `a115c3f6537215747d1ffa7cdc288c94ba30159b`，用于同步本契约状态。
- PR HEAD `4d842b5b7ab10dc15e26447db5b053869f5041a3` 的 Full hosted regression 通过：2,376 passed、0 failures、0 errors、2 skipped。
- PR HEAD 与 #242 merge commit 的 Git tree 相同：`9e5297ff743acb3e4d36b2dd4329ba75b60e4e42`。
- merge SHA 的 Full regression 首次执行出现 Playwright/faulthandler 诊断后 Python exit 139；同一 SHA 的 attempt 2 重跑成功，完整 JUnit 记录：2,374 passed、2 skipped、0 failures、0 errors，耗时 430.04s。run `47631692955`，attempt 2；JUnit 与日志已归档。
- 合并后 Studio release gate、W1/W2/W3/W4/W5/W7/W8、focused storage、Windows native publication、YAML 均 PASS。显式 NVIDIA real token-stream acceptance 为 SKIPPED，不计为 PASS。
- Migration 行仍保留 UNKNOWN：当前 PR 和 hosted tests 验证了 CompositionIR IntentionalGap 的新增迁移/编辑/Runtime/render 路径及集成，但没有完成对所有既有项目历史时长、状态和来源字段的独立全量迁移审计。不得把本次 CI PASS 外推到未审计的历史数据总体，也不得将该 UNKNOWN 改写为 PASS。

验收结果只允许使用：

- `PASS`：该子系统在明确记录的准确 commit SHA 上，通过对应本地测试和必要的远端 CI。
- `REJECT`：有可复核的反例或门禁失败。
- `MISSING`：要求的实现或证据尚不存在。
- `UNKNOWN`：当前证据不足以判断。

不得把某个子系统的 PASS 外推到整个 UNMATCHED 流程；不得把纯规则模块、文档、静态检查或 Preview 测试通过写成生产 QC/导出完成；不得为了关闭阶段将 MISSING 或 UNKNOWN 改写为 PASS。
## 8. 分批实施及文件所有权

依赖顺序：

1. **契约和旧基线**：维护可读的本契约，确认 #122/#127/#167/#171 的合入、关闭和旧基线状态；以当前 main 为唯一新任务基线。
2. **Document / transaction**：在独立 worktree 实现 move/trim/delete/split-reject/replace 的文档事务和测试。
3. **Studio / Preview**：在独立 worktree 处理时间线、Inspector、Runtime slate 和端到端浏览器测试。
4. **QC / export guard**：在生产 QC 和导出层接入 blocker，测试默认阻断与显式非最终占位导出。
5. **Migration / integrated acceptance**：验证迁移往返及主线集成行为；每个阶段都用最新 HEAD 重新跑对应验收。

并行边界必须在任务开始前声明；一个文件在同一时间只能有一个活动修改者。不同分支遇到重叠文件时，先确定唯一所有者和集成顺序，不允许互相覆盖、复制旧 patch 或把旧 PR HEAD 当作当前基线。

每个代码批次必须绑定：BASE_SHA、TASK_BRANCH、OWNED_FILES、NO_TOUCH、FOCUSED_TESTS、LOCAL_ACCEPTANCE、FINAL_CANDIDATE_SHA、CI runs 和 UNRESOLVED_ITEMS。对新 SHA 必须重新验收；旧 SHA 的测试结果不得继承。不得引入第三方审查角色作为执行前置条件。

## 9. 当前已知实现边界（状态同步至 2026-12-08）

- PR #215 的 FilmDocument `unmatched` 初始数据表示已合入；PR #284/#289 已把 CompositionIR 未匹配镜头接入 FilmDocument 一等 unmatched slot。
- PR #221 定义产品行为契约；PR #225 对应可读契约文档。
- PR #223 的共享 QC 规则、PR #234 的生产 CLI/MCP QC wiring、PR #237 的 parser-rejected malformed slot 诊断均已合入。
- PR #224 的 source-less Move/Trim/Split-reject 事务、PR #226 的 Timeline / Inspector / Preview slate 均已合入。
- PR #228 的默认正式导出阻断（HTTP 409，WorkflowRun / Renderer 前执行）与 PR #238 的显式 NON_FINAL placeholder export 均已合入；placeholder 不得标为正式 PASS/Final。
- PR #242 的 IntentionalGap 支持与 UNMATCHED 是不同语义；PR #284/#289 的 unmatched 迁移连接不能将 gap 转成 unmatched。
- **仍为 UNKNOWN：** 对所有既有项目的历史 CompositionIR / FilmDocument 数据进行全量迁移保真审计。PR #242/#284/#289 的代码与测试不构成历史项目总体审计；不得将该状态改为 PASS。
- **仍为 MISSING：** 任何未在上述 PR 范围内被独立实现和验收的产品能力，不因相邻模块或 Studio gate 通过而推定完成。

本契约仅定义产品行为和验收要求。功能状态以实际代码、测试结果、commit SHA 和 GitHub Actions 为准。
