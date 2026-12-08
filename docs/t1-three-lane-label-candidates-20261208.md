# T1 三项目统一标注候选（脱敏，2026-12-08）

按 #232 三工作流生成候选标注集（本地私有，脱敏摘要进 Git）。未修改生产代码、评估器、校准器。

## Lane A：Pyramid + Changyuchun
- 12 条 query（pyramid S01–S05；changyuchun Q1–Q7），正例 17 个（部分 query 多正例）。
- **直接命中统一 Grade 3**（维护者决策）；query_type 用 Jerry 已确认值（EXISTING_HUMAN_LABEL）。
- query_type 分布：action=4 / other=4 / surface_texture=1 / object_state=3；**缺 spatial_relation**。
- V3/V8 已排除（非混淆负例）。
- curated hard-negative：0（原 hard_negative 为闭集机械补集，仅候选池）。

## Lane B：Baikal 73 units
- 73/73 source_asset 为 GOLD_EDIT_DERIVED（E4-u05 = src3→src4 转场），**候选正例，不自动 Grade 3**。
- query_type 建议（MODEL_OR_AGENT_SUGGESTION）：object_state=15 / action=10 / other=17 / 空=31。
- 负例 grade 建议（visual_relation 推导，非 owner 确认）：SUPPORTS=2（42）、CONTEXT=1（30）、NARRATION=0（1）。
- curated hard-negative：0（同组未选用仅候选池）。

## Lane C：完整性 / 泄漏 / 指纹
- ID 唯一：laneA 0 重复、laneB 0 重复（query_id+unit_id）。
- grade 范围 0–3 合规；直接命中=3。
- 泄漏：三项目源媒体不相交，按 project/source-video 可设计无泄漏划分（结构可行，非完成分配）。
- **指纹缺失（不得编造）**：preprocess_version / sampling_policy / prompt_instruction / input_mode / vector_dimension / normalization / dtype。
- frame_aggregate 与 native_video 隔离（pyramid=frame_aggregate，video-dataset.json=native_video）。

## 校准门槛：BLOCKED
缺 spatial_relation 覆盖、curated hard-negatives、全量 0–3 分级、preprocess/sampling/input_mode 指纹。**不运行正式校准**。

## SHA-256
- `pyramid-changyuchun-label-candidates.json` = `b62f2576988eab9dec985eaf230873ed8d6e886ed0119bec58a6c5d38a301893`
- `baikal-label-candidates.json` = `637c8a270f620aec881dd9f62fd340512126efb47673a25b2ce7c962041e8386`
- `t1-data-integrity-report.json` = `cb1115994fc6b381c6723bde2f06c36aa4d21a66d493b2074be5cbbd4723bfb3`
- `t1-split-design.json` = `2c4e3b92ebf376594a79058d0bd05f1e80763445f294c7d157c8025be6acd12c`

原始媒体、旁白、逐单元标注、模型权重与完整 manifest 均留在本地，不进 Git。