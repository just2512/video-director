# T1 数据准入构建结果（脱敏，2026-12-08）

三通道一次性构建。只做数据准备，未改生产代码 / 评估器 / 校准器 / Matcher / Provider；未重抓素材、未重跑 benchmark、未跑正式校准。

## Lane A：Pyramid + Changyuchun（12 query）
- 12 条 query 的 `query_type` 全部为 **EXISTING_HUMAN_LABEL**（Jerry 2026-12-08 确认）：action=4 / other=4 / surface_texture=1 / object_state=3；**spatial_relation=0（维护者确认当前数据无此类）**。
- 17 个正例 **grade 3**（EXISTING_HUMAN_LABEL；直接命中=3 的决策）。
- 逐帧人工视觉核对后，产出 **12 条「候选视觉混淆负例」**（每条带真实帧 SHA + 帧时间戳 + 混淆理由），状态 **AGENT_VISUAL_CANDIDATE_NOT_OWNER_CONFIRMED**；正式 hard-negative 仍为 **0**（需维护者签核）。
- V3/V8 永久排除（夜间≠空荡，非混淆）。

## Lane B：Baikal 73 units
- 72/73 `candidate_positive_asset_id` = **GOLD_EDIT_DERIVED**（E4-u05 = src3→src4 转场，无单源正例）；**候选正例，不自动 grade 3**。
- query_type 建议（**MODEL_OR_AGENT_SUGGESTION**）：object_state=15 / action=10 / other=17 / 未决=31。
- 同组负例 grade 建议（visual_relation 推导，**MODEL_OR_AGENT_SUGGESTION**）：SUPPORTS≈2（42）/ CONTEXT≈1（30）/ NARRATION≈0（1）。
- 正式 hard-negative：**0**（同组未选用仅候选池）。

## Lane C：完整性 / 指纹 / 划分
- ID 唯一：Lane A 0 重复、Lane B 0 重复（query_id+unit_id）。
- grade 范围 0–3 合规；grade>0 集合与 relevant_asset_ids 严格一致（仅 12 条 grade 3）。
- 指纹（真实来源，本地包核验）：
  - model_id `OFA-Sys/chinese-clip-rn50`、revision `b6105b74…`、weights SHA `b196ee3e…`、cn-clip 1.6.0、input_mode `frame_aggregate`、dim=1024、res=224、context=52。
  - 可核验原始配方：Resize224-BICUBIC(+antialias)→RGB→ToTensor→Normalize(mean/std)；3 帧/段 + mean_then_l2_normalize。
  - **缺版本化字段：`preprocess_version`、`sampling_policy`**（原始配方可还原，但无版本 ID，未编造）；另缺 `prompt_instruction`、vector dtype。
- 划分：按 project/source-video 分组可无源视频泄漏（结构可行，非完成分配）。
- frame_aggregate 与 native_video 隔离（video-dataset.json 单独）。

## 例外清单（无法由现有金标准判定）
- E4-u05：src3→src4 多源转场（无单源正例）。
- Baikal 73 单元中 31 条无 preserved fact → query_type 未决（UNRESOLVED）。
- 其余 42/30/1 visual_relation 与 12 条视觉混淆候选**均未获 owner 确认**，不得当正式标签。

## 校准门槛：**BLOCKED**
四项缺口未满足：① spatial_relation 覆盖 0；② 除 12 条直接命中正例外全量 0–3 分级缺失；③ curated hard-negative 0（仅候选）；④ 校准指纹缺 preprocess_version/sampling_policy。**不同时满足，不运行 calibrator。**

## 门禁状态
| 项 | 状态 |
|---|---|
| 12 条直接命中正例（grade 3） | PASS（复用） |
| 12 条候选视觉混淆负例 | 候选（未签核） |
| spatial_relation 覆盖 | MISSING |
| 全量 0–3 分级 | MISSING |
| curated hard-negative | MISSING |
| 拒绝阈值校准 | MISSING / BLOCKED |
| 跨项目泛化 | UNKNOWN |
| RN50 生产 Provider | BLOCKED |

## 本地完整数据（不进 Git）
完整版保留在维护者本地私有评估目录（含原始帧、逐条标注、manifest），Git 仅本脱敏摘要。

## 产物 SHA-256
- `pyramid-changyuchun-label-candidates.json` = `0b371f9d2d1c54f6d63eb533bdeb19c899beec95ca886ad0cf4e2e6c0365a45a`
- `baikal-label-candidates.json` = `ba5856ac2f7fa801a7feda6372bf5893ad0884a3c2e6ed7dcfdf6f1e910d961e`
- `t1-data-integrity-report.json` = `02ca58eea7f6af4eba7a834bec42d8b55564e00602ee7d3a235fd0cc66854692`
- `t1-split-design.json` = `69da2c6564a8377fd3c18e653ce691f0d2bf6d3b950d44bac1f2030147d4a54b`