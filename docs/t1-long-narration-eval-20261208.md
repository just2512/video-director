# T1 长旁白信息保真证据（脱敏）

- 状态：**PASS**
- manifest_sha256：`d59b6de3e44f9ec393e8f21d98532176014a2d9afda4927a7d468122427565fe`
- 评估范围：`LONG_NARRATION_HUMAN_FACT_PRESERVATION_AND_TOKEN_LIMIT_ONLY`

## 摘要
- query 数：5（5 集旁白，全部超过 max_text_tokens=50）
- retrieval unit 数：73
- required facts：42 条，preserved 42/42（rate=1.0）
- 超上限 unit：0；分词截断 unit：0
- 未完成人工复核的 query：0
- 指纹缺失字段：无

## 模型/分词指纹（摘要）
- model_id：`OFA-Sys/chinese-clip-rn50`，revision：`b6105b749b09abbca05625f362e2c91920e9e816`
- preprocessing_version：`cn_clip_1.6.0_FullTokenizer_vocab_v1`
- tokenizer_id：`cn_clip.FullTokenizer`，tokenizer_sha256：`727557eb855a71de086e8f95fb7df378613fd22afd3237ddf5aeb38c082a9400`
- max_text_tokens：`50`

## 脱敏边界
本证据只含状态、计数、指纹与 dataset SHA；**不含**旁白原文、源媒体路径、fact source_quote、人手标注文本或模型权重。原始 manifest 与审计数据仅存维护者本地评估目录，不进 Git。

## non_claims
本 PASS 仅覆盖「长旁白事实保真 + 分词上限」；不证明 embedding 检索质量、hard-negative 拒绝可靠性、跨项目泛化或生产 Provider 准入。
