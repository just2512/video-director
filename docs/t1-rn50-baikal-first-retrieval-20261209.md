# Baikal RN50 首次检索排序评估（2026-12-09）

## 结论范围

本报告记录维护者在个人 Windows CPU 环境完成的 Baikal 首次 RN50 检索排序评估。它是**闭集、源片段级、个人本地探索性排序证据**，不是生产 Provider 准入测试，也不是拒绝校准或跨项目泛化结果。

- 评估对象：72 个单源 `GOLD_EDIT_DERIVED` retrieval unit。
- E4-u05：src3→src4 多源转场，保留其多源语义，不纳入72个单源 unit 的计分。
- 候选范围：每集8个源片段构成一个闭集；共5集。
- 模型：OFA-Sys Chinese-CLIP RN50，CPU逐帧编码。
- 本次评估未改生产代码，未重标注，未下载模型，未构造正式 hard negative，未运行拒绝阈值校准。

## 汇总指标

| 指标 | 结果 |
|---|---:|
| 72-unit micro MRR（按72个unit等权） | **0.5093** |
| 5-episode macro MRR（5集等权） | **0.5110** |
| Hit@1 | **0.3056（22/72）** |
| Hit@5 | **0.7361（53/72）** |
| best_rank > 5 的失败 unit | **19** |

逐集 MRR：

| Episode | MRR |
|---|---:|
| ep1 | 0.4528 |
| ep2 | 0.5621 |
| ep3 | 0.5284 |
| ep4 | 0.4065 |
| ep5 | 0.6053 |

72-unit micro MRR = 72 个单源 unit 的 reciprocal rank（倒数排名）等权平均，精确值 0.509276，四舍五入为 0.5093。5-episode macro MRR = 先分别计算每集 MRR，再对5集等权平均，精确值 0.511026，四舍五入为 0.5110。两者不同，是因为各集 query 数分别为16/16/13/14/13。Hit@1/Hit@5 按72个单源 unit 统计。

## 方法

1. 每集8个源片段构成候选闭集。
2. Query 使用对应 retrieval unit 的逐 unit 旁白文本。
3. Gold 使用人工剪辑实际选用的源片段映射（`GOLD_EDIT_DERIVED`）。
4. Gold 源片段按候选 source 时间点前后约1秒抽取3帧；非 gold 源片段取中点附近约1秒的帧。
5. 使用现有本地 RN50 权重进行 CPU 图像逐帧编码，对帧向量 mean-pool，再与文本向量计算余弦相似度并排序。
6. 本轮共使用170帧，产出5份逐集报告及聚合 JSON。

这是固定候选闭集中的 source-clip 命中排序。它不能证明开放候选池的召回率，也不能证明 top-k 之外没有正确素材；约±1秒的候选时间点是抽帧采样位置，不是精确镜头边界证据。

## 标签与语义边界

- `GOLD_EDIT_DERIVED` 在本报告中只作为 binary source-clip hit 的 gold 关系；不转换成 relevance Grade 3，也不补齐0–3等级。
- E4-u05 保留 src3→src4 多源转场，不强行指定单一 gold。
- `query_type` 标记为 `unclassified`。关系表中的模型建议类型不作为人工标签。
- 正式 curated hard negative 数量仍为 **0**；本轮没有把闭集中的非 gold 候选自动升级为 hard negative。

## 模型与本地私有产物指纹

| 项目 | 记录 |
|---|---|
| RN50 revision | `b6105b749b09abbca05625f362e2c91920e9e816` |
| checkpoint | `clip_cn_rn50.pt` |
| checkpoint SHA-256 | `b196ee3ee528b70be1158ab1aafb1d2f1c801ad2d9ffb3bae31b0d305f82fc88` |
| 本地脱敏证据文档 SHA-256 | `71d7f742…`（本地完整值保留） |
| 本地聚合 JSON SHA-256 | `a1c8e46e…`（本地完整值保留；JSON 内含逐集 dataset/report SHA） |
| 本地输出目录 | `D:\\asset-eval\\baikal-retrieval\\` |

数据集、逐集报告、聚合 JSON 和脱敏证据均为本地私有产物。本仓库不包含媒体、旁白文本、模型权重、逐帧图像、私有标注或本地绝对路径下的原始数据。

## 可复核性边界

本仓库只保存脱敏汇总，不保存逐 unit 查询、逐候选分数/排名或本地数据集。因此，仓库读者可以核对报告内部的汇总关系与模型 checkpoint 指纹，但**不能仅凭 Git 中的文件独立重算72个 unit 的 MRR/Hit@K**。完整数据集、逐集排名和聚合 JSON 留在维护者本地私有目录；其完整 SHA-256 由本地私有证据保管。不得把本报告描述为独立第三方复算或 CI 重现。

## 门禁裁定

| 门禁 | 状态 | 本次结果的影响 |
|---|---|---|
| Baikal RN50 闭集排序探索 | **PASS（限定72个单源 unit）** | 仅证明上述本地数据和方法下的排序指标 |
| RN50 真实 Provider / 生产向量路由 | **BLOCKED** | 本报告不构成模型准入或生产接入授权 |
| 拒绝阈值校准 / rejection reliability | **MISSING** | curated hard negative 仍为0；本轮未运行校准 |
| 跨项目泛化 | **UNKNOWN** | 本报告只有 Baikal 单项目结果 |
| query_type 覆盖 | **MISSING** | 本轮 query_type 为 unclassified |
| relevance Grade 0–3 完整分级 | **MISSING** | GOLD_EDIT_DERIVED 未升级为 Grade 3 |

## 后续执行边界

本结果可作为现有检索排序证据并入 T1 记录。它不授权修改 Matcher、Planner、Provider、tokenizer、生产路由、evaluator、calibrator 或 aggregator；不授权将 RN50 注册为默认 Provider。任何后续准入必须继续满足执行规约中的独立人工标签、数据隔离、指纹和对应评估门禁。
