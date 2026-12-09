# 跨项目真实检索排序聚合结果（脱敏，2026-12-09）

用现有 4 份模型 benchmark 报告运行已合入的 `tools/compare_embedding_reports.py`。未重抓媒体、未重下模型、未重标注、未重跑 embedding。

## 输入报告（文件名 + SHA-256；本地路径已脱敏）
| 项目 | 模型 | 报告文件 | 报告 SHA-256 |
|---|---|---|---|
| pyramid | RN50 | cn-clip-rn50-report-final.json | `dd1dc470ad66758fed649b1c4f29b96b890735e0165d5deb0ad791139619d1e5` |
| pyramid | EmbeddingGemma2 | embeddinggemma2-report-659a14af.json | `e65140084d5a464694af79449158511181e8e38f0d0095eebc67acc9f9357ffb` |
| changyuchun-tomb | RN50 | cn-clip-rn50-changyuchun-report.json | `eadd0cff8e546e31c6947aafe73ae00df117bbc206d963214c70e2be10f3aac6` |
| changyuchun-tomb | EmbeddingGemma2 | embeddinggemma2-changyuchun-report.json | `30b5328dcda7e011900ce620a3ff0cd69c29790890fcb6dbb8c7e23045708e62` |

- manifest（本地，路径脱敏）：4 条 `{project_id, model_label, path}`；manifest SHA-256 = `893dda98ae2b1834691ceb7ed86a7c33def7e8c0f2da9f6ca25a6a47c4a54349`。
- 聚合结果 `cross-project-retrieval-aggregate.json` SHA-256 = `1a01e4236c428c8d956400ac36a505900c82b40152632f53713b98e3fbffae8f`。

## 逐项目 / 模型指标
| 项目 | 模型 | q | dataset SHA | MRR | Hit@1/5 | nDCG@5 | hard-neg Top1 |
|---|---|---:|---|---:|---:|---:|---:|
| pyramid | RN50 | 5 | `5fcd8505…` | 0.4352 | 0.20/0.80 | 源报告无 | 4/5 |
| pyramid | EmbeddingGemma2 | 5 | `5fcd8505…` | 0.4317 | 0.20/0.80 | 0.4895 | 4/5 |
| changyuchun-tomb | RN50 | 7 | `2c365bea…` | 0.8857 | 0.857/1.00 | 0.8701 | 1/7 |
| changyuchun-tomb | EmbeddingGemma2 | 7 | `2c365bea…` | 0.7381 | 0.571/1.00 | 0.7665 | 3/7 |

## 汇总（跨项目）
| 模型 | 项目宏平均 MRR | 查询加权平均 MRR | hard-neg Top1 | 权重 SHA |
|---|---:|---:|---:|---|
| RN50 | 0.6605 | 0.6980 | 5/12 | `b196ee3e…` |
| EmbeddingGemma2 | 0.5849 | 0.6104 | 7/12 | `7376244e…` |

## query_type 分层能力与原始标注（分开记录）
- 这 4 份 benchmark 报告均未携带 `query_type` 字段，因此本次聚合**无法按 query_type 分层计算指标**；该项报告能力为 MISSING。
- 这不表示原始查询标注不存在。维护者已确认的 12 条查询标签为 action=4 / other=4 / surface_texture=1 / object_state=3 / spatial_relation=0。原始标签证据与报告文件字段是不同数据源，不得互相覆盖。
- 本次聚合未重新评估 query_type 覆盖门禁，也未新增 spatial_relation 样本；按执行计划，当前语料 spatial_relation=0 是已知边界，不得伪造补齐。

## 模型指纹缺失（保持 MISSING，不伪造）
- RN50：`preprocess_version`、`sampling_policy`、`input_mode`。
- EmbeddingGemma2：`revision`、`preprocess_version`、`sampling_policy`。

## 门禁（工具原文，不升级）
`model_admission=BLOCKED`、`rejection=MISSING`、`cross-project generalization=UNKNOWN`、`query_type coverage=MISSING`。

## 工具契约测试
`test_embedding_report_aggregation.py` + `test_long_narration_evaluation.py` → **18 passed**（仅证明工具契约，不代表模型准入）。

## 边界
- 排序指标（MRR 等）改善**不等于**拒绝可靠性或跨项目泛化通过。
- 未修改任何生产代码 / evaluator / calibrator / aggregator。
- 无生产代码缺陷需修复（聚合器与两份报告契约一致，exit 0）。