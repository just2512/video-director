# T1 贝加尔湖源映射核对（脱敏，2026-12-08）

reference_standard：人工剪辑版（金标准）。逐帧 pHash 与人工剪辑版比对。

## 结果
- 73 个检索单元源 clip 身份：**72/73 单一源确认**。
- 1 个转场边界：**E4-u05 = src3→src4**（暗场转场，非素材缺失）。

## 每集实际采用的源 clip（来自人工剪辑版）
- ep1：1–8 全用
- ep2：1–8 全用
- ep3：1,2,3,4,6,7,8（未用 5.mp4）
- ep4：1–8 全用
- ep5：2,3,4,5,6,7,8（未用 1.mp4）

## 推导（供 #232 复用）
- 金标准正例 = 该旁白段在人工剪辑中实际选用的源 clip。
- 候选负例 = 同 source_group 内未用于该段的其余 clip（非自动 hard-negative）。

## 边界（non_claims）
- 帧身份 / 剪辑选用 ≠ 0–3 relevance grade，≠ hard-negative 语义，≠ 检索质量。

## 文件 SHA-256
- `baikal-ground-truth-verified.json` = `f554cc33387dbbfa159c378da4fb83a0b39ee8958705af5eef634706c7a49963`
- `retrieval_unit_visual_fact_review.private.json` = `4a9b52d452a56794c30ef77c84872c12ad539197b4c48214e46604c3229a1852`
- `baikal_frame_level_match.v1.private.json` = `cbc47e8a6e792bbe3cae28100eaea13d42899606ee8c032d105d5d0edaf6cd3d`

原始媒体、旁白原文、绝对路径、模型权重与逐单元原始标注均留在维护者本地，不进 Git。