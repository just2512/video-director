# T1 query_type 收口与 spatial_relation 结论（脱敏，2026-12-08）

本轮只做数据核验，不改生产代码 / 评估器 / 校准器。

## 1. Baikal 31 条原空类型单元
逐条读取 31 条无 preserved-fact 单元的旁白原文后确认：**全部是短旁白连接句 / 观点 / 设问**（如"有人说这是天意""任务完成后""是克格勃？""现在问题来了"），不是任何具体视觉描述。

→ 全部建议 `other`（`MODEL_OR_AGENT_SUGGESTION`）。Baikal query_type 建议分布更新为：object_state=15 / action=10 / other=48；**未决=0**（仍有 31 条是代理建议，非 owner 确认）。

## 2. spatial_relation 跨项目审计（关键结论）
三项目合计 query_type 建议分布：action=14 / other=52 / surface_texture=1 / object_state=18 / **spatial_relation = 0**。

- 金字塔：Jerry 已把原两条"空间关系"改判为 action / object_state。
- 常遇春墓：7 条无 spatial_relation。
- 贝加尔湖：31 条空单元均为叙事连接句，无 spatial_relation。

→ **spatial_relation 覆盖无法由现有三项目数据满足**。这是真实数据边界，不是开发问题。门禁保持 MISSING，直到提供一条真实 spatial_relation query（需新素材/人工确认），不得为凑覆盖伪造 query。

## 3. 校准门槛（维持 BLOCKED）
四项缺口未变：① spatial_relation 覆盖 0（已确证现有数据无此类）；② 除 17 条直接命中正例外全量 0–3 分级缺失；③ curated hard-negative 0（12 条为未签核候选）；④ 校准指纹缺版本化 `preprocess_version`/`sampling_policy`。→ **未运行 calibrator**。

## 门禁
| 项 | 状态 |
|---|---|
| query_type 建议（含 73 单元分类） | 已分类（代理建议，非 owner 确认） |
| spatial_relation 覆盖 | MISSING（现有数据不存在此类） |
| 全量 0–3 分级 | MISSING |
| curated hard-negative | MISSING |
| 拒绝阈值校准 | BLOCKED |
| 跨项目泛化 | UNKNOWN |
| RN50 生产 Provider | BLOCKED |

## 本地产物 SHA-256
- `baikal-label-candidates.json` = `086f63e49a56cb1dc834d3e048a2d63ae52180b7c63f03e66e512f18bbf4b785`
- `t1-data-integrity-report.json` = `f4df2934848592ed4de1d1e0055a260cb606ca9800c38862aea1f02ec2d16d33`

原始旁白、媒体、逐条标注、权重均在本地，不进 Git。