# T1 Grade 口径决策（脱敏，2026-12-08）

维护者决策：**「直接命中」= Grade 3**，与契约一致。

0–3 relevance grade 定义（契约原文）：
- 0 = 不相关
- 1 = 弱相关
- 2 = 相关（非直接命中）
- 3 = 直接匹配（直接命中）

## 影响
- 既有 12 条人工正例（pyramid S01–S05；changyuchun Q1–Q7）为「直接命中」→ 统一记 **grade 3**。「grade 2」记录系与契约冲突，作废。
- grade 2 留给「相关但非直接命中」，可区分贝加尔湖 SUPPORTS_NARRATION（≈2/3）与 CONTEXT_ONLY（≈1）。
- 贝加尔湖 73 单元的 `source_asset`（剪辑选用）= **候选正例，不自动写 grade 3**；其等级仍需由 visual_relation + 复核确定。

## 待办（doc 一致性）
- `docs/asset-intelligence-free-embedding-plan.md` 中「人工正例 … 直接命中（grade 2）」应改为「直接命中（grade 3）」，以消除与同文档 0–3 契约（3=直接匹配）的矛盾。