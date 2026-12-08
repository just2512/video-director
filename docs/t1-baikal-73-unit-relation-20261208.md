# T1 贝加尔湖 73 单元检索关系（脱敏，2026-12-08）

规模：73 个 retrieval unit（5 集 × source group 1..5，每集 8 个源 clip）。

## 来源分级
- `source_asset`（该段剪辑选用的源 clip）：**73/73 GOLD_EDIT_DERIVED**（帧级 pHash vs 人工剪辑版）；唯一多源 **E4-u05 = src3→src4 转场**。
- `visual_relation`：SUPPORTS_NARRATION=42 / CONTEXT_ONLY=30 / NARRATION_ONLY=1（MODEL_OR_AGENT_SUGGESTION，非 owner 确认）。
- `query_type` 建议（来自 fact kind，MODEL_OR_AGENT_SUGGESTION）：object_state=15 / action=10 / other=17 / 空=31。
- `relevance_grade` 0–3：全部 UNRESOLVED（未分级）。
- `hard-negative`：全部 UNRESOLVED（同组未选用仅作候选池，未挑易混淆项）。

## 例外
- E4-u05：src3→src4 转场（唯一非单一源判定）。

## 泄漏检查
- 三项目源媒体不相交（pyramid=hufu-real-ep01；changyuchun=V1..V8；baikal=贝加尔湖1..5）。
- 贝加尔湖内按 episode/source_group(1..5) 分组可做到无源视频泄漏；跨项目 held-out 用 pyramid / changyuchun。
- 结构可行；因尚无 0–3 grade 与 curated negatives，属未完成分配。

## SHA-256
- `baikal-73-unit-relation-table.json` = `edc932153c786e1d5d92cb215aad3556cdb57625ec6ced511f6ba84fc12825ce`
- `baikal-calibration-heldout-leak-check.json` = `22a6c2547041211be059f6e142f834e4bf5889e57ba7cd2ba79189727745ef6f`
- `retrieval_unit_visual_fact_review.private.json` = `4a9b52d452a56794c30ef77c84872c12ad539197b4c48214e46604c3229a1852`
- `baikal_frame_level_match.v1.private.json` = `cbc47e8a6e792bbe3cae28100eaea13d42899606ee8c032d105d5d0edaf6cd3d`

原始媒体、旁白原文、绝对路径、逐单元原始标注与模型权重均留在本地，不进 Git。