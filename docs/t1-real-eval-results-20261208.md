# T1 真实评估结果与准入结论（脱敏，2026-12-08）

用**现有数据**直接运行已合入的 evaluator / calibrator / cross-project aggregator。未重跑 embedding、未重标注、未改任何工具。

## 1. 检索指标（`tools/compare_embedding_reports.py`，既有 4 份报告聚合）
- **RN50**：2 项目 / 12 查询，query-weighted **MRR = 0.6980**；hard-negative Top-1 = **5/12（0.417）**。
  - pyramid 5 查询 MRR 0.4352；changyuchun 7 查询 MRR 0.8857。
- **EmbeddingGemma2**：MRR = 0.6104；hard-negative Top-1 = 7/12（0.583）。
- 聚合器资格（工具原文）：`model_admission=BLOCKED`、`rejection=MISSING`、`generalization=UNKNOWN`、`query_type=MISSING`。

## 2. 拒绝阈值校准（`video_director/rejection_calibration.py`，既有 per-query 分数，无重编码）
- 12 样本，按项目分组（无源视频泄漏）。
- 双向独立校准（各项目互为校准/held-out）：
  | 方向 | 阈值 top1_score | CA | FA | CR | FR | FNR | FPR |
  |---|---|---|---|---|---|---|---|
  | pyramid → changyuchun | 0.5554 | 0 | 0 | 1 | 6 | **1.0** | 0.0 |
  | changyuchun → pyramid | 0.5360 | 1 | 2 | 2 | 0 | 0.0 | **0.5** |
- 分数分布：pyramid top1 ∈ [0.4969, 0.5554]；changyuchun ∈ [0.5006, 0.5361]，**几乎完全重叠**。
- **结论：单一绝对分数阈值跨项目不可靠**（一个方向把正确全拒、另一方向放过一半错误），与设计文档"余弦分数未必跨查询/跨模型标定"一致。→ **rejection reliability = MISSING**。
- 指纹：`preprocess_version` / `sampling_policy` 使用从本地真实包与数据恢复的**描述性版本 ID**（`cn_clip_1.6.0_image_transform_224_bicubic_rgb_normalize` / `dataset_defined_3_frame_mean_l2_v1`），是恢复而非模型发布版本；weights/model_id/revision 均为真实值。

## 3. 准入结论（真实，不升级）
| 门禁 | 状态 | 依据 |
|---|---|---|
| RN50 本机检索基线 | PASS（限定本机测量） | MRR 0.698 / hard-neg Top1 5/12 |
| 模型指纹（模型/权重/维度） | 可复现 | b196ee…、dim 1024、res 224、ctx 52 |
| 版本化 preprocess/sampling | 描述性恢复（非发布版本） | 见上 |
| 拒绝阈值可靠性 | **MISSING** | 双向实测阈值不可泛化 |
| 跨项目泛化 | **UNKNOWN** | 2 项目 12 查询，方向性失败证据 |
| query_type 四类覆盖 | **MISSING** | spatial_relation=0（现有数据无） |
| RN50 生产 Provider | **BLOCKED** | 上述未达标 |

## 4. 关键价值
本轮不是"又一份盘点"，而是**用现有数据跑出了真实结果**：拒绝阈值在两个独立项目间方向性失败（FNR 1.0 / FPR 0.5），这是"缺一个绝对值阈值"的实证，而非主观论断。据此，生产拒绝能力必须等独立校准集，不能用现有 12 条样本通过。

## 产物 SHA-256（本地私有）
- cross-project aggregate = `1a01e4236c428c8d956400ac36a505900c82b40152632f53713b98e3fbffae8f`
- calibration (one direction) = `25b624562446ef1e6fe308c4947867cf8de27f9fd161c1a1d306ed98108a4597`
- calibration (both directions) = `d0c87dc1037e0ddd6bfd849674ce9b37dc0e7a863540a8da375270cb792bee24`
- fingerprint recovery = `1ad13be8eb87641ec0b9a7ffcc5bb5fa46848e71db5adaf15005cbfc03c81468`

原始媒体、旁白、逐查询私有标注与完整 manifest 均在本地，不进 Git。