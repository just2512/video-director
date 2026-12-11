# FilmDocument 迁移保真审计（只读，2026-12-08）

范围：CompositionIR → FilmDocument 的 `gap` / `unmatched` 迁移保真。遵守 `docs/film-document-unmatched-product-contract.md`。**未修改任何生产代码或测试**（无可复现缺陷）。

## 结论
在 gap / unmatched 迁移保真范围内，**未发现可复现的生产缺陷**。现有实现满足契约；32 项迁移相关测试通过。无需制造代码改动。

## 核对项（基于真实执行探针，非仅读代码）
1. **gap 迁移**：`at = scene.start + layer.start`（绝对起点）；`data-gap-duration` 显式；`data-source-id` / `data-source-scene-id` / `data-source-track-id` 保留；`locked` → `data-clip-locked`；无 `src` / `data-asset-id`。✅
2. **unmatched 迁移**：稳定 `id`；`data-unmatched-requirement` / `data-unmatched-reason` / `data-unmatched-duration` 显式；来源元数据保留；无 `src` / `data-asset-id`。✅
3. **gap ≠ unmatched**：独立 tag 与迁移分支；gap 不进入 UNMATCHED QC / 导出阻断统计；`export_blocked_by_unmatched` 只计 unmatched。✅
4. **保存 / 重开往返**：`serialize_film → parse_film` 后 gap/unmatched **专属字段逐一致**（排除下述通用 `attrs.id`）；`serialize` 幂等（两次序列化 HTML 相同）。✅
5. **事务**：trim start/end 同步更新 `data-gap-duration` / `data-unmatched-duration`，并拒绝零/负时长。✅
6. **测试**：`test_film_intentional_gap_migration_guard` 等 4 个迁移测试文件 **32 passed**。

## 一处通用观察（非 gap/unmatched 缺陷，未修改）
`parse_film` 会把 HTML 的 `id` 属性连同其它属性一起保留进 `attrs`，因此**任何 clip 类型**（video/img/gap/unmatched…）解析后都会出现 `attrs.id`（与 clip 级 `id` 同值）。这是通用解析行为、幂等（`attrs.id` 不增长），且**不丢失任何 gap/unmatched 数据**；严格 attrs 相等因此不成立，但不构成迁移保真问题。改动它会影响所有 clip 类型，超出本任务范围，故不修改。

## 未验证范围（维持 UNKNOWN，原因=数据缺失，非已知 bug）
- 本机真实项目（`web-15a47519`、`web-a529673c` 等）的 `film.html` 与 `composition.json` **均不含任何 gap / unmatched** 片段。
- 因此"真实历史 gap/unmatched 项目的迁移验收"**没有可用真实数据**。历史迁移全覆盖仍为 **UNKNOWN**，但这是数据缺失，不是已复现缺陷。
- 不得因本次审计通过而把历史迁移全覆盖升级为 PASS。

## 状态
- 生产代码：未改动。
- 若未来出现含 gap/unmatched 的真实历史项目，再据其做精确 SHA 的迁移验收。
- 本审计不改变 T1 / Provider / 拒绝可靠性等其它门禁。