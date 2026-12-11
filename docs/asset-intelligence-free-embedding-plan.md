# Asset Intelligence：零付费 API 的素材语义检索实施规约

> 状态：执行基线（状态同步至 2026-12-11；权威状态见第 11 节）
>
> T2 模型无关基础设施已获维护者明确授权并合入 main。2026-12-11 已另行授权并合入 RN50 ranking-only 生产候选召回；这不等同于 T1 全量模型准入、自动拒绝可靠性或跨项目泛化通过。
>>
> **MVP 执行授权（2026-12-11，优先于下文旧快照中的 T1 前置门禁）：** 维护者明确要求在现有系统中增加一个本地向量模型，用于提高 AI 导演的视频画面识别与素材匹配准确度。现有 RN50 CPU 实测、固定权重指纹、P0 镜头索引、T2 Provider/SegmentEmbedding/缓存及 P0' 多候选分配/UNMATCHED 已满足 ranking-only MVP 的基础条件。允许将 Chinese-CLIP RN50 接入现有候选召回并参与排序；无需等待新增人工 hard-negative、完整 0–3 分级或 calibration/held-out split。**这项授权只覆盖补充视觉候选排序，不授权使用未经校准的余弦阈值拒绝素材、宣称拒绝可靠性/跨项目泛化已通过，或改变现有 Planner、分配、UNMATCHED、云端路由和 UI。** 本地模型必须离线加载，沿用现有镜头索引与 embedding cache；模型缺失时原确定性/LLM 路径保持可用。
>
> **历史实施状态快照（截至 2026-12-08；其中“RN50 生产 Provider 仍 BLOCKED”等判断已被 2026-12-11 的 ranking-only MVP 实施覆盖。当前权威状态见第 11 节）：**
> - **P0**：镜头切分、逐段关键帧与持久化缓存已有实现；PR #285/#289 已补齐 Asset Catalog 按已保存资产身份读取 READY 镜头索引。此能力仍是镜头索引，不是语义向量检索。
> - **P0' / UNMATCHED**：PR #289 将 Director 无有效分配结果传到 CompositionIR `LayerType.unmatched`，保留需求、时长与原因，不再按素材顺序兜底；PR #284/#289 将该状态接入 FilmDocument。Timeline / Inspector / Preview（#226）、生产 QC（#234/#237）、默认正式导出阻断（#228）和显式 NON_FINAL 占位导出（#238）均已合并。
> - **T2**：PR #289 增加内容寻址缓存读取的 `expected_asset_id` 保护；该保护不等于真实模型 Provider 或生产调用链已接入。
> - **T1**：长旁白事实保真与 token 上限门禁已由贝加尔湖 5 集真实旁白、73 个 retrieval unit、42/42 required facts 人工复核及现有 evaluator 实跑取得 **PASS（仅限该评估范围）**，证据 PR #297 已合入。贝加尔湖源映射与人工剪辑核对 PR #299 已合入（`3dbb2acd`）；73-unit 关系证据 PR #301 已合入（`8c268624`）：73/73 个单元均有 `GOLD_EDIT_DERIVED` 剪辑选用源素材关系，E4-u05 保留 src3→src4 多源转场。该证据不自动产生 relevance grade 或 hard-negative；42/30/1 visual_relation 与 object_state/action/other query_type 仍为模型/代理建议，31 个 query_type 为空，未获 owner 确认。Grade 口径决策 PR #304 已合入（`17f3960f`）：0=无关、1=弱相关、2=相关但非直接命中、3=直接匹配；既有 12 条维护者确认的直接命中统一为 grade 3。贝加尔湖 73 个 source_asset 仍只是候选正例，须结合 query 的 visual_relation 与证据判定，不因被剪入成片自动赋 grade 3。query_type 覆盖、其余 0–3 分级及 curated hard-negative 仍 **MISSING**；RN50 生产 Provider 仍 **BLOCKED**；拒绝阈值校准仍 **MISSING**；跨项目泛化及完整历史迁移审计仍 **UNKNOWN**。不得将长旁白 PASS 或源映射核对外推为检索、拒绝、泛化或 Provider 准入。
> - PR #289 候选 SHA `e6ac2e98e124191440931775a14cfb9074e02a9f` 的 Full hosted regression、Studio gate、Parallel governance 均通过；候选之后的主线 Push Full 回归以对应 main SHA 的最新 Actions 结果为准。

## 1. 产品硬约束

1. 素材导入、基础分析、检索、匹配、时间线生成和导出不得依赖收费 API，也不得依赖任何云服务的免费额度。
2. 未配置云端 API Key、断网运行时，基础素材检索与匹配仍必须完整可用。现有文件名语义、概念桥接和确定性规则链路是当前零模型基线；不能因为引入 Embedding 而移除或弱化它。
3. 云端 FrameVision（OpenAI 兼容视觉 LLM）只能是用户主动配置的可选增强。它不能成为素材索引、基础检索或匹配成功的前置条件。
4. Twelve Labs Marengo 3.5 属于付费可选扩展，不得出现在默认 Provider、默认路由或基础验收依赖中。保留为可选 Legacy Provider；只有用户显式启用该扩展并配置 Key 后才允许调用。不得把免费额度当作免费产品能力。
5. 任何模型能力状态必须区分 configured、implemented、available；仅配置 Key 不能证明能力已实现。

## 2. 术语与向量语义

统一使用以下术语：

- `frame_aggregate`：对视频片段采样关键帧，使用同一跨模态模型对中的图像编码器逐帧编码，再按明确策略聚合。它是“关键帧聚合的视频片段向量”，不是原生视频时序向量。
- `native_video`：由原生视频编码器直接处理视频片段得到的向量。只有真正接入时才可使用此类型。
- `SegmentEmbedding.kind` 只能取 `frame_aggregate` 或 `native_video`。
- 文档、日志、UI、缓存不得将 `frame_aggregate` 标注为“视频时序向量”或暗示模型理解了帧间动作时序。

文本编码器与图像/视频编码器必须来自同一个模型对，并处于同一可比较的语义向量空间。禁止将不同模型、不同权重版本或不同预处理空间的向量直接计算余弦相似度。

## 3. 缓存与模型指纹契约（T2 模型无关基础设施已落地；真实模型绑定仍受 T1 门禁约束）

### 3.1 不复用旧 Marengo 缓存

- 先在 T0 只读确认现有 `semantic_cache.json` 的真实结构、读写入口、调用方和失效策略。
- 新本地向量缓存使用独立文件/命名空间和新的 schema 版本；旧 Marengo 条目不迁移、不复用。
- Marengo 旧缓存只允许其原 Provider 在明确匹配的模型指纹下读取；禁止新本地模型写入旧键值槽位。
- 若确认旧缓存只服务 Marengo，保留旧路径作为 Legacy Provider 私有缓存；若结构混杂，隔离旧缓存并通过测试证明不会被本地路径读取。

### 3.2 逐帧向量保留

缓存必须保留片段内逐帧向量及每帧对应时间戳，不得只保存平均向量。聚合策略（max、mean、top-k 等）应可替换和比较，避免丢失镜头内部的时间定位能力。

### 3.3 缓存键与记录元数据

缓存键至少覆盖：

- 素材内容 SHA-256；
- 片段起止时间；
- 镜头切分算法/参数版本；
- 采样策略（帧数、采样时间、间隔、缩放尺寸）；
- 图像预处理版本；
- Provider、模型 ID、模型版本；
- 权重文件哈希或可信版本标识；
- 向量维度、归一化标志、dtype；
- `SegmentEmbedding.kind`。

推荐记录结构（字段可在 T2 设计评审时细化）：

```json
{
  "schema_version": 2,
  "cache_key": "<sha256>",
  "asset_sha256": "<sha256>",
  "segment": {"start_ms": 12000, "end_ms": 18500},
  "kind": "frame_aggregate",
  "frames": [
    {"timestamp_ms": 12500, "vector": [0.01, 0.02]},
    {"timestamp_ms": 16000, "vector": [0.03, 0.04]}
  ],
  "embedding_meta": {
    "provider": "local",
    "model_id": "<selected-after-T1>",
    "model_version": "<verified-version>",
    "weights_sha256": "<verified-hash>",
    "dimension": 512,
    "normalized": true,
    "dtype": "float32",
    "preprocess_version": "<version>",
    "sampling_policy": "<policy-id>",
    "shot_split_version": "<version>"
  }
}
```

示例中的模型名、维度和策略仅展示结构，不代表已选型或已实测。

执行相似度计算前必须校验模型对/模型指纹、维度、归一化和 dtype 契约；不一致时结构化拒绝或重算，不得强行计算。缓存 schema、模型指纹和采样指纹任一变化均视为缓存失效。

## 4. 文本编码与长文本处理

CLIP 类模型通常有较短的文本 token 上限，但具体上限必须以 T1 最终选定模型的 tokenizer、配置和实测为准，不得写死未经核验的通用数字。

长旁白不能直接无提示截断。应在编码前生成镜头检索短句，保留主体、动作、场景、物体和可见结果等画面可证实信息；短句来源及压缩结果应可追溯。若无法可靠压缩，应拆分检索意图，而不是静默丢弃尾部内容。

## 5. 检索与拒绝策略

### 5.1 多路候选召回

P0' 先实现素材级多候选召回，不依赖镜头索引；P0 完成镜头级片段索引后，只替换 Retriever 实现，不改全局分配逻辑。

目标窄接口：

```python
CandidateRetriever.retrieve(shot_requirement) -> list[Candidate]
```

Candidate 至少包含：

- `asset_id`；
- `start` / `end`（素材级阶段可使用整段素材边界）；
- `score_components`（关键词、文件名/元数据、Embedding、OCR、ASR 等分项；缺失项明确标记）；
- `provenance`（召回来源、索引版本和证据）。

CI 使用 Fake Retriever / Fake Embedder 验证数据流、排序、分配和拒绝，不下载真实模型。

### 5.2 不以固定余弦阈值单独决定拒绝

余弦相似度未必跨查询、跨模型标定。拒绝决策应综合：

- top-1 与 top-2 的分差（margin）；
- 与干扰素材集合或查询自身分布的相对分数；
- 关键词、OCR、ASR、元数据命中及其来源；
- MPT 必须呈现/禁止呈现条件；
- 使用带相近干扰项的测试集标定的阈值。

阈值必须与模型及权重指纹、预处理/采样策略和标定集版本绑定。未完成标定时不得宣称具有可靠的自动拒绝能力；先保留确定性规则链路并将不确定状态显式暴露。

### 5.3 UNMATCHED 产品行为契约与实施状态


**实施状态更新（2026-12-08）：** 产品行为现已按独立 `unmatched` 状态落地，不再是待定表示。PR #289 将 Director 的缺失/无效分配转为 `LayerType.unmatched`，携带需求、显式时长和结构化原因，并在正式渲染前阻断；PR #284 将该层迁移为 FilmDocument 一等 unmatched slot。下游 Timeline / Inspector / Preview、生产 QC、默认正式导出阻断和显式 NON_FINAL 占位导出分别由 PR #226、#234/#237、#228、#238 实现并合入。CompositionIR `gap` / FilmDocument intentional gap 仍与 `UNMATCHED` 不同。**这不代表所有既有项目的历史迁移数据已完成全量审计；该项仍为 UNKNOWN。**

取消顺序兜底属于行为变更。不得静默用第一个素材凑数。

**已确认的迁移分叉（本地 Windows T0 证据，2026-12-01）：**

- 旧 CompositionIR 渲染器 `renderer.py:331-337` 将 `LayerType.gap` 作为一等可渲染段，生成黑色视频帧。这只证明旧 CompositionIR 渲染路径支持 gap。
- FilmDocument 迁移路径 `film_document.py:5494-5495` 对 `kind == "gap"` 执行静默 `continue`，没有保留对应视觉片段，也没有发出迁移警告。
- 对已迁移且以 `film.html` 为权威事实源的项目，不能把旧 CompositionIR 渲染器的 gap 行为当作 FilmDocument 的能力。纯 gap 场景迁移后，该时间区间不会自动得到黑帧片段，也没有 UNMATCHED 语义。
- 本地审计确认样本项目同时存在 `plans/composition.json`、`film.html`、`migration/source-composition.json` 和 `film-migration.json`；已迁移项目的编辑/导出必须以 FilmDocument 路径验收。
- 本地基线测试：`test_matcher_provenance`、`test_material_match_planner`、`test_source_usage_policy`、`test_visual_qa_default_chain`、`test_vision_provider_matrix` 共 18 passed。此结果仅证明现有测试通过，不证明 FilmDocument 的 UNMATCHED 行为已经实现。

因此，**不得将 `LayerType.gap` 直接复用为已迁移项目的 UNMATCHED 占位方案**。FilmDocument 层的表达方式仍是未决设计：可以评估显式未匹配 clip/tag、具有确定黑帧内容的占位 clip，或其他可无损迁移/序列化的表示；本文件不预先替实现选定其中一种。任何候选方案必须验证保存/重新打开、时间线编辑、预览、迁移往返、QC、渲染和导出，不得静默丢弃时长或状态。

T0 必须检查 `matcher.py`、`planner.py`、CompositionIR、FilmDocument、时间线模型、QC、导出器和 Studio UI。随后明确：

- 匹配状态及结构化原因；
- 未匹配项是否在时间线上生成等长占位槽；
- FilmDocument 中未匹配状态的正式表示（不得假定旧 CompositionIR gap 会自动迁移）；
- 未匹配表示在保存/重新打开、时间线编辑、预览、迁移往返、QC、渲染和导出中是否无损；
- 占位槽是否允许预览、保存和导出；
- 哪些情况阻断导出，哪些情况仅告警；
- UI 的定位、补素材/手动指定入口和诊断信息。

产品行为确认后，再更新相关旧测试：区分原本验证规划结构的测试与专门验证顺序兜底的测试。补齐真实命中素材夹具；对被改变的旧语义显式修改断言并记录理由。禁止删除测试或降低旧测试的业务约束来换取通过。

## 6. Marengo 处理与防误调用测试

决策：保留 Marengo 作为显式可选 Legacy Provider，不直接删除现有能力和测试；默认配置移除收费 Provider 的启用状态。

必须落地的防线：

1. 默认 `model_config` 不将 `semantic_rerank` 指向 Marengo，也不自动注入收费 Provider Key/URL/model。
2. 显式配置开关与 Key 缺一不可；默认无 Key 时状态应为 `LOCAL_EMBEDDER_UNCONFIGURED`、`MISSING` 或其他准确状态，绝不调用 Twelve Labs。
3. 默认配置下运行完整素材分析、检索、匹配链路，并屏蔽出站网络（例如 patch socket/网络传输入口）；基础链路必须通过。
4. 测试断言默认配置不含收费 Provider；同时断言 Marengo 调用函数在默认流程中未被触发。
5. 现有 Marengo Mock 测试若保留可选路径则继续保留，并增加“显式启用才允许调用”的门禁测试。若未来移除，必须单独记录决策及测试变更原因。
6. 云端 FrameVision 同样必须通过显式配置才能调用；无配置/断网时不影响基础检索和匹配。

## 7. 分阶段任务与准入门

### T0 — 只读代码审计（先做）

核实并记录源码证据、调用链和当前测试：

- `visual_qa.py`：`semantic_rerank()`、`marengo_embed_text()`、`marengo_embed_video()`、`verify_scene_candidates()` 的调用顺序、错误降级和实际候选数量；
- `semantic_cache.json`：真实 schema、键、读写位置、版本/失效机制、是否仅服务 Marengo；
- `model_config.py`：默认角色、环境变量回退、持久化配置、默认路由；
- `vision.py` / FrameVision：云端调用入口、抽帧行为、无 Key 行为；
- `matcher.py` / `source_usage_policy.py` / `planner.py`：召回候选数量、分配策略、顺序兜底及下游契约；
- CompositionIR 与 FilmDocument 的事实源分叉；特别核实 `film_document.py` 对 `kind == "gap"` 的迁移处理，不能把旧 `renderer.py` 的 gap 渲染能力外推到 `film.html` 项目；
- FilmDocument、时间线、QC、预览、渲染、导出和 Studio UI 对缺失素材/未匹配状态的行为；
- 对应旧测试及 CI 工作流。

T0 只读，不改生产代码、不删测试。审计结论必须区分 PASS / REJECT / MISSING / UNKNOWN，并附文件/函数证据。

### T1 — 个人本地模型准入实测（T2 的前置条件）

项目使用边界已由维护者明确：**仅个人本地使用，不向他人分享或再分发，不进行商业销售**。因此 T1 不再把模型代码、权重、tokenizer、预处理资产或依赖的许可证逐项审查作为准入门槛；不再输出许可证矩阵，也不因许可证字段缺失而排除可在个人环境本地运行的候选。仍需记录模型来源、revision 和权重 SHA-256，但目的仅为复现与文件完整性，不作为许可证审核。

目标环境：Windows 11、16GB RAM、无独立 GPU。候选模型必须支持本地推理；基础检索不能依赖收费 API、云服务免费额度或运行时联网。模型权重只保存在仓库外的本机模型目录，严禁提交到 Git。

首轮候选仅用于对照，不代表选型结论：

- OFA-Sys Chinese-CLIP RN50：77M 参数、224 输入，作为低资源中文图文双编码器基线。固定 revision 为 b6105b749b09abbca05625f362e2c91920e9e816，权重文件 clip_cn_rn50.pt，预期 SHA-256 为 b196ee3ee528b70be1158ab1aafb1d2f1c801ad2d9ffb3bae31b0d305f82fc88。
- SigLIP 2 Base（`google/siglip2-base-patch16-224`）：轻量级多语言图文双编码器对照组。只使用图像编码器逐帧编码并按 mean 聚合，类型为 `frame_aggregate`；不具备本规约所称的 `native_video` 接口。中文检索质量、token 上限、CPU 内存和延迟均以本机实测为准。
- Qwen3-VL-Embedding-2B（`Qwen/Qwen3-VL-Embedding-2B`）：T1 初始优先对照候选，支持文本/图像/视频输入。通过官方本地视频文件输入接口直接编码时标记 `native_video`；逐图编码后 mean 聚合时另标记 `frame_aggregate`。维护者于 2026-12-04 在 16GB RAM / CPU-only 环境实测，进程内存超过 4GB、单查询达到分钟级，纯 CPU 适配结论为 **REJECT**；此前的 UNKNOWN 状态由本节后文的三模型实测结论更新，不代表 GPU 环境也已评估。
- 可继续增加其他能够在本机离线运行的模型。参数量、模型卡宣称或公开 benchmark 均不能替代本项目真实数据测试。

T1 必须完成：

1. 固定候选模型来源、revision、文件名、权重 SHA-256 和预处理参数；下载后本地重新校验。不得将模型权重、缓存或真实媒体数据提交到 Git。
2. 在目标 Windows 环境记录冷启动加载时间、加载前后 RSS/Working Set、推理峰值内存、重复运行内存变化。
3. 分别测单张关键帧图像编码、单条中文文本编码、批量吞吐和完整片段多帧编码耗时；记录 CPU 型号、线程配置、Python、推理运行时、模型精度和 batch size。
4. 使用本项目真实关键帧、中文旁白和 hard-negative 干扰集，对比现有关键词基线与向量检索；输出 HitRate@1/5/10、MRR、分级相关性 nDCG@1/5/10、top1/top2 margin、hard-negative top1、完整候选排序/分数、误匹配和失败样本。不得以公开 benchmark 代替项目数据。
5. 验证文本与图像编码器来自同一模型对、处于共享投影空间；核对向量维度、归一化、dtype 和图像预处理一致性。
6. 核实 tokenizer 上限。长旁白必须生成可追溯检索短句或拆分意图；超限时明确报错或拆分，禁止静默截断。
7. 区分模型能力边界：逐帧图像编码后聚合只能标记 frame_aggregate；只有直接处理视频时序的编码器才能标记 native_video。

仓库内首个 RN50 本机测量工具为 tools/benchmark_cn_clip_cpu.py。它要求权重已存在于本机，不负责下载；在模型加载、warm-up 和编码调用期间屏蔽常见 Python TCP/UDP socket 连接入口（不是操作系统级网络防火墙）；评测数据由维护者在本机准备，报告不写入查询原文和媒体绝对路径。调用示例：

```powershell
python tools/benchmark_cn_clip_cpu.py `
  --checkpoint "D:\models\chinese-clip\clip_cn_rn50.pt" `
  --dataset "D:\asset-eval\dataset.json" `
  --output "D:\asset-eval\cn-clip-rn50-report.json" `
  --batch-size 1 --repeats 3 --threads 8
```

评测 JSON 至少包含 assets 与 queries。一个候选片段可用 frames 数组提供多帧及递增的 timestamp_ms；单张图像可用 image 字段作为单帧快捷形式。每个 query 需提供 query_id、中文文本、relevant_asset_ids 和 hard_negative_asset_ids；可选提供 keyword_baseline_ranked_asset_ids，以及 `relevance_grades` 对象（asset_id 到 0–3 整数等级，0=不相关、1=弱相关、2=相关、3=直接匹配）。 新增 query 分类字段 `query_type`，每条 query 只标记一个主要区分维度：`surface_texture`（表面质感）、`action`（动作）、`spatial_relation`（空间关系）或 `object_state`（物体状态）；其他类型可填 `other`。旧数据缺少该字段时归入 `unclassified`，不阻断兼容，但 `query_type_coverage.missing_required_types` 会列出缺少的四个必测维度。等级大于 0 的素材必须与 relevant_asset_ids 完全一致；未提供等级对象时，旧数据向后兼容，相关素材统一按 1 级二值相关性计算。工具逐帧编码后按 mean 向量聚合并重新 L2 normalize，明确标记 frame_aggregate，不声称原生视频时序理解。报告包含片段 ID、帧数/时间戳、模型指纹、数据集 SHA、冷启动/逐帧编码/聚合耗时、CPU 型号、内存采样、完整逐查询候选排序/分数、MRR、HitRate@K、nDCG@K 及关键词基线指标，不写入原始查询文本和媒体路径。 同时按 `query_type` 汇总 HitRate@K、MRR、nDCG@K 和 hard-negative top1；关键词基线使用同样分组，以便识别各类样本的质量短板。 其中 `hit_rate_at_k` 的定义固定为：全部 query 中，Top-K 至少命中一个 relevant_asset_id 的 query 比例；没有正样本的 query 计为未命中，不表示按相关素材总数计算的传统 Recall。可通过 --min-top1-score 和 --min-margin 显式提供探索性拒绝阈值，报告 false_accept / false_reject / correct_accept / correct_reject；不指定阈值时拒绝评估状态为 NOT_EVALUATED。任何阈值都必须在独立 hard-negative 集上校准，不得把工具提供阈值参数误解为模型已具备可靠拒绝能力。当前工具只对接 Chinese-CLIP RN50，不代表其他候选已实现或已通过测试。

候选模型共用评测工具为 `tools/benchmark_local_embedding.py`，仅接受已存在的本机模型目录和本地数据路径，不下载权重、不调用云端服务：
- SigLIP 2 Base：`--model siglip2 --input-mode frame_aggregate`，目录需包含 Transformers 模型与 Processor 文件。
- Qwen3-VL-Embedding-2B：`--model qwen3-vl`，并通过 `--qwen-code-root` 指向本地 Qwen3-VL-Embedding 源码 checkout；`--input-mode frame_aggregate` 使用单张图片编码后 mean 聚合，`--input-mode native_video` 则将本地视频文件直接交给官方视频输入接口。工具显式强制 CPU、记录模型目录 SHA-256 和源码 commit（可取到时），并在编码前检查文本长度，避免上游默认截断。
- 两种模式使用相同的 `assets` / `queries` 标签结构和公共检索指标；`native_video` 数据集的 asset 使用 `video` 本地文件路径，`frame_aggregate` 使用带递增 `timestamp_ms` 的 `frames` 数组。禁止 URL 输入。

示例（模型目录、权重和模型运行依赖均在仓库外准备）：

```powershell
python tools/benchmark_local_embedding.py --model siglip2 --input-mode frame_aggregate --model-path "D:\models\siglip2-base-patch16-224" --dataset "D:\asset-eval\dataset.json" --output "D:\asset-eval\siglip2-report.json" --batch-size 1 --repeats 3 --threads 8
python tools/benchmark_local_embedding.py --model qwen3-vl --input-mode native_video --model-path "D:\models\Qwen3-VL-Embedding-2B" --qwen-code-root "D:\src\Qwen3-VL-Embedding" --dataset "D:\asset-eval\video-dataset.json" --output "D:\asset-eval\qwen3-vl-native-report.json" --fps 1 --max-frames 16 --max-length 8192 --dtype bfloat16 --repeats 3 --threads 8
```

Qwen 的同一检索 instruction 必须同时用于文本、图片和视频向量编码，并随模型配置写入报告；禁止只给 query 加 instruction、让素材向量落在不同提示条件下。上游视觉预处理若记录 ERROR 并回退到 NULL 文本，适配器必须拒绝该次评分，禁止把回退向量当作有效图像/视频 embedding。候选工具本身不包含 `torch`、`transformers` 或 Qwen 的安装器；需在本机单独准备相应运行环境。Qwen 的 `--dtype bfloat16` 可降低 2B 模型的内存占用，但实际 CPU kernel 支持与速度必须在目标机器验证；不兼容时改用 `float32`。CI 只对 Fake Adapter 与数据契约运行测试，不安装或下载真实模型。SigLIP 2 的视频片段仅能以 `frame_aggregate` 报告；Qwen 原生视频路径才可以报告 `native_video`。

**RN50 本机实测基线（维护者提供，2026-12-03）：** 本机权威文件 `D:\asset-eval\cn-clip-rn50-report-final.json` 的 summary 锁定为 MRR=0.4352、`hit_rate_at_k`=`{"1":0.2,"5":0.8,"8":1.0}`、hard-negative top1 rate=0.8。该权威文件没有 nDCG 字段；nDCG@5=0.436 是另存于 `cn-clip-rn50-truth-compare.json` 的离线补算结果，只作为补充证据，不得写成 report-final.json 已包含的字段，也不为补齐字段而重跑 embedding。另有本机测量：8 段视频、24 帧、5 条中文旁白；图像编码约 92ms/帧、文本约 40 条/秒、峰值 RSS 约 950MB。mean 聚合 MRR=0.4352，高于 max 聚合 MRR=0.282。人工标注真值由 Jerry 标注；生产 `match_assignments` 不是人工真值，标记 REJECT。该数据仅来自 1 个项目、5 条旁白；本轮三模型对照选出 RN50 作为当前 CPU 主力基线候选，但跨项目泛化能力仍为 UNKNOWN。细粒度质感、动作、空间关系和物体状态样本仍需扩充。新增比较集应由人工真值标注；每个维度需覆盖多个独立片段/旁白，不能以单帧重复采样或程序 `match_assignments` 代替人工正负样本。真实数据集、帧和报告保留在维护者本机，未提交仓库。

验收输出：

- MODEL_CANDIDATE_MATRIX：候选模型、本机可运行性、体量、输入限制、向量空间/能力类型、实测内存与速度。
- MODEL_FINGERPRINT：模型来源、revision、文件名、SHA-256、预处理版本、tokenizer/context length。
- CPU_BENCHMARK：硬件与运行时、冷启动、峰值 RSS、单次延迟、批量吞吐、重复运行内存记录及原始日志。
- RETRIEVAL_EVAL：数据集版本、样本数、正样本与 hard negatives、关键词基线、top-k、MRR、margin、误匹配及拒绝统计。
- LONG_TEXT_EVAL：token 上限、旁白压缩/切分方案和信息损失检查。

T1 各项验收状态只允许 PASS / REJECT / MISSING / UNKNOWN。维护者已于 2026-12-04 明确关闭本轮三模型对照；阶段关闭是范围管理决定，不等于 T1 整体 PASS，也不把未评估项升级为 PASS。具体实测结果与未完成项见下节。许可证不作为个人使用场景的准入项。

### T1 维护者实测结论与阶段关闭（2026-12-04）

同一份 Jerry 人工真值、同一目标机器条件（Windows 11、16GB RAM、CPU-only、无独立 GPU）完成 RN50、SigLIP 2 Base 与 EmbeddingGemma 2 对照；Qwen3-VL-Embedding-2B 的纯 CPU 运行因资源与延迟不适配而停止。该表是本机测试结果，不是公开 benchmark 的横向分数。

| 模型 | MRR | HitRate@5 | 图像编码耗时 | 峰值内存 | 本轮结论 |
|---|---:|---:|---:|---:|---|
| Chinese-CLIP RN50 | 0.4352 | 0.8 | 约 92 ms/帧 | 约 950 MB | 当前 CPU 主力基线候选 |
| SigLIP 2 Base | 0.3419 | 0.6 | 约 191 ms/帧 | 约 1.1 GB | 实测完成；中文检索指标低于 RN50，本轮不选 |
| Qwen3-VL-Embedding-2B | 未完成 | 未完成 | 单查询分钟级 | 超过 4 GB | **REJECT（纯 CPU 环境）**；进程已终止并释放内存，不补造检索分数 |
| EmbeddingGemma 2 | 0.4317 | 0.80 | 约 10 s/帧 | 约 2.6 GB | 实测完成（PR #185）；检索指标与 RN50 持平但 CPU 成本高约两个数量级，不选 |

结论与边界：

- 本轮选出 RN50 作为当前个人 CPU 环境的比较基线，不表示已接入生产 Retriever/Embedding Provider，也不证明跨项目泛化。
- SigLIP 2 的运行与测量完成，但其本轮中文检索排序弱于 RN50，因此不作为当前主力候选。
- Qwen3-VL 的纯 CPU 适配记 REJECT；不再在本轮启动重复测试。模型支持原生视频输入的接口能力，不改变其本机 CPU 资源结论。
- EmbeddingGemma 2（PR #185）对比结果补入本表：MRR 0.4317 / HitRate@5 0.80 与 RN50 持平，但单帧编码约 10 s、峰值内存约 2.6 GB，本轮不选。该结果来自同一批 8 段素材、24 帧、5 条查询，不推断其他项目表现。
- 关键区分力信号：RN50 与 EmbeddingGemma 2 在 5 条查询的 hard-negative 上均有 4/5 的 Top-1 被困难负例占据。当前核心短板不是模型接口而是相似干扰下的区分能力；应先扩充真实标注集，而不是继续增加模型适配器。
- Hugging Face 下载路径受阻，本轮使用 ModelScope 镜像获取所需文件；模型与数据仍保留在仓库外，不进入 Git。
- 两份已完成报告中的拒绝指标均为 `NOT_EVALUATED`：自动拒绝阈值尚未校准，记 **MISSING**。真实 `query_type` 四类覆盖、长旁白压缩/切分及信息损失检查仍为 **MISSING/UNKNOWN**；当前人工真值仅覆盖 1 个项目、8 段素材、24 帧和 5 条中文查询，跨项目泛化仍为 **UNKNOWN**。
- 因此：`RN50_CPU_BASELINE=PASS`（仅指本机对照基线测量）；`SIGLIP2_CPU_COMPARISON=PASS`（仅指测量已完成，模型选择结果为不选）；`QWEN3_VL_CPU_ONLY=REJECT`；整体 T1 模型准入与生产接入不改写为 PASS。T1 对照工作按维护者决定关闭；**T2 模型无关基础设施已获明确授权并合入 main，但不改变 T1 的 MISSING/UNKNOWN 状态。**

### A1 多项目补充实测与当前裁定（2026-12-05）

维护者补充第二项目“常遇春墓”的 RN50 / EmbeddingGemma 2 同集对照。两项目报告均来自 Windows 11、CPU-only、本地权重与本地媒体；模型报告分别绑定各自数据集 SHA-256。下表按原始 per-query 排名/人工真值报告复核，数值只代表对应项目和这批查询，不代表生产检索质量。

| 项目 | 模型 | Query / Asset / Frame | MRR | HitRate@1 | nDCG@5 | Hard-negative Top-1 |
|---|---|---:|---:|---:|---:|---:|
| 金字塔 | Chinese-CLIP RN50 | 5 / 8 / 24 | 0.4352 | 0.20 | 原始主报告未提供 | 4/5 |
| 金字塔 | EmbeddingGemma 2 | 5 / 8 / 24 | 0.4317 | 0.20 | 0.4895 | 4/5 |
| 常遇春墓 | Chinese-CLIP RN50 | 7 / 8 / 24 | 0.8857 | 0.8571 | 0.8701 | 1/7 |
| 常遇春墓 | EmbeddingGemma 2 | 7 / 8 / 24 | 0.7381 | 0.5714 | 0.7665 | 3/7 |

对应本机报告：
- 金字塔数据集 SHA-256：`5fcd8505b1ca7189d62a83551d515bb9fdfeeb71f8f7d3e327009b23c74144e3`。
- 常遇春墓数据集 SHA-256：`2c365bea0b09376fa47d6a57b2140d404cf0d8e6f5897e34c18f0583902042db`。
- 报告文件、真实媒体、人工标签及 manifest 均保留在维护者本机 `D:\asset-eval\`，不得提交仓库。

对两项目现有查询做描述性合并，按 query 数加权的 MRR 为 RN50 0.6980、EmbeddingGemma 2 0.6104；按项目等权的宏平均 MRR 分别为 0.6605、0.5849。12 条查询中，RN50 hard-negative Top-1 为 5/12，Gemma 为 7/12。该汇总用于检查现有证据，不是独立跨项目泛化测试：项目只有两个、查询只有 12 条，且查询类型/难度分布没有完成分层控制。

**聚合证据存在明确缺口：**
- 12 条查询全部仍标记为 `unclassified`；`surface_texture`、`action`、`spatial_relation`、`object_state` 四类必测覆盖全部 MISSING。
- 两项目的原始报告均为 `rejection_metrics.status=NOT_EVALUATED`。
- 模型指纹字段仍不完整：RN50 报告未提供可供跨项目核验的预处理版本、采样策略及显式输入模式；Gemma 报告未提供 model revision、预处理版本和采样策略。因此合并结果只能标记 `EXPLORATORY_ONLY`，不能据此声称模型指纹完全一致。
- RN50 金字塔报告的权威 `report-final.json` 未包含 nDCG 字段；补充文件中的 nDCG 不能回填为原始报告已有字段。当前 RN50 nDCG@5 的项目覆盖为 1/2，不能计算完整两项目平均 nDCG。

### 拒绝机制：工具已合入，真实校准仍未完成（2026-12-05）

两项目的 top-1 正误分数有重叠。维护者对现有 7 条常遇春墓查询做的探索性阈值检查显示：RN50 在零 False Accept 的阈值附近只有 CA=2、FR=4；EmbeddingGemma 2 只有 CA=2、FR=2。该结果只有 7 条样本，未使用独立校准集和 held-out 集，不能称为可靠阈值或正式校准结果。

PR #214 已合入 main（合并提交 `4903bd04dd74db43947f1eca401bc91910dd5b4f`），新增模型无关的拒绝校准评估器，修正标准 FPR/FNR 分母，按项目/源视频分组拆分校准与 held-out 数据，并把阈值绑定模型权重、预处理、采样和输入类型指纹。该交付只是评估工具：
- 未生成 RN50 或 Gemma 生产阈值；
- 未接入 Matcher / 生产路由；
- 没有可用的独立、足量人工 hard-negative 校准集；
- 当前拒绝可靠性继续记 **MISSING**，不得把探索性 CA/FR 结果提升为 PASS。

### 最新 T1 / UNMATCHED 状态复核（2026-12-08）

本节取代 2026-12-05 的历史状态快照。代码交付状态以主线合并记录为准；T1 数据证据以维护者本机 `D:\asset-eval\t1-evidence-consolidation-20261208.json` 和对应脱敏 Markdown 为准。原始媒体、文案、人工标注和数据集仍保留在本机，不进入 Git。

**UNMATCHED 产品链路：已合入；历史迁移全覆盖仍 UNKNOWN。**

- Director 无有效分配 → CompositionIR `LayerType.unmatched` → FilmDocument 的生产传递由 PR #284/#289 合入。
- Timeline / Inspector / Preview（#226）、生产 QC（#234/#237）、默认正式导出阻断（#228）、显式 NON_FINAL 占位导出（#238）已合入。
- 不得把 `UNMATCHED` 等同于 `IntentionalGap`，不得为占位对象伪造 `asset_id`。
- 当前状态：上述已实现产品链路 PASS（限定已合入路径）；历史项目迁移全覆盖审计 UNKNOWN。CI 通过不改变历史迁移状态。

**长旁白事实保真与 token 上限门禁更新（2026-12-08；PR #297 已合入）：**

- 本地使用已合入的 `tools/evaluate_long_narration.py` 对贝加尔湖 5 集真实旁白执行评估；5/5 条均真实超过模型原始文本上限（max_text_tokens=50），采用 split 策略。
- 共 73 个 retrieval unit；42/42 条人工确认 required facts 均被保留，fact preservation rate=1.0。
- 0 个 unit 超限、0 个 tokenizer truncation、0 条人工复核未完成；缺失模型/Tokenizer/preprocessing 指纹字段为 0。
- manifest SHA-256：`d59b6de3e44f9ec393e8f21d98532176014a2d9afda4927a7d468122427565fe`。
- 脱敏报告：`docs/t1-long-narration-eval-20261208.md` 与 `docs/t1-long-narration-eval-20261208.sanitized.json`；原始旁白、媒体路径、人工标注文本及本地 manifest 不进入 Git。
- 证据范围仅为长旁白事实保真与 token 上限，不证明 embedding 检索质量、hard-negative 拒绝可靠性、跨项目泛化或 RN50 Provider 准入。#231 已按六项验收关闭；#232 保持独立开放。

**贝加尔湖人工剪辑源映射核对（PR #299 已合入，2026-12-08）：**

- 脱敏证据：`docs/t1-baikal-source-verification-20261208.md`；合并提交 `3dbb2acd8d13770f9ff2ca411cc30f9f9c5ffaa4`。
- PR #299 的初步源身份核对为 72/73 单源确认；后续 PR #301 结合逐单元人工剪辑映射，将 73/73 单元的剪辑选用源素材关系均标记为 `GOLD_EDIT_DERIVED`，E4-u05 保留 src3→src4 多源转场。后续以 PR #301 的逐单元关系表为准。
- 每集实际采用源 clip：ep1、ep2、ep4 均采用 1–8；ep3 未采用 5；ep5 未采用 1。
- 可从既有人工剪辑版与本地映射恢复的“单元—旁白意图—实际采用源 clip”关系，作为候选正例证据；同一 source group 内未采用的 clip 仅作为候选负例池。
- **不得自动把候选负例池升级为 hard negatives；不得把 pHash/源身份确认或剪辑采用关系直接等同于 0–3 relevance grade、模型检索命中或拒绝质量。** 原有 42/30/1 语义关系仍独立保留，不得转换为 grade。
- PR #301 的本地泄漏检查报告确认三个项目的源媒体身份不相交，贝加尔湖可按 episode/source_group 形成无源视频交叉的分组结构；这只证明 split 结构可行，不代表已有足够的 0–3 grade、curated hard negatives 或独立 held-out 评估，跨项目泛化仍 UNKNOWN。
- 本地后续批次直接复用上述已完成的源身份核对，不再重复核对已确认的 clip 身份；只处理 unit 级 query 映射、转场边界和现有材料无法证明的例外。
- PR #304 Grade 决策证据：`docs/t1-grade-semantics-decision-20261208.md`，合并提交 `17f3960f02372505bcbfcef0d842ed0ca3d85fb3`。
- PR #301 脱敏证据：`docs/t1-baikal-73-unit-relation-20261208.md`，合并提交 `8c268624c219f5e6d65587bbd3a5045a1bff78ae`。本地完整版 `baikal-73-unit-relation-table.json` SHA-256：`edc932153c786e1d5d92cb215aad3556cdb57625ec6ced511f6ba84fc12825ce`；泄漏检查 `baikal-calibration-heldout-leak-check.json` SHA-256：`22a6c2547041211be059f6e142f834e4bf5889e57ba7cd2ba79189727745ef6f`。完整数据及原始标注不进入 Git。
- 73/73 `source_asset` 均为 `GOLD_EDIT_DERIVED`，其中 E4-u05 是 src3→src4 多源转场；这是剪辑选用源素材的身份/映射证据，不是 query relevance grade，也不是模型检索命中。
- `visual_relation` 42 SUPPORTS / 30 CONTEXT / 1 NARRATION 全部属于 `MODEL_OR_AGENT_SUGGESTION`，非 owner 确认；`query_type` 建议 object_state=15 / action=10 / other=17 / 空=31，同样不是正式人工标签。
- 0–3 relevance grade 全部未定；hard-negative 尚未挑选，组内未采用素材只保留为 candidate pool。唯一例外 E4-u05 已按多源表示，无需重新确认。
- 三项目源媒体身份不相交（pyramid / changyuchun V1–V8 / baikal 1–5）；贝加尔湖内部按 episode/source_group 分组在结构上可避免 source-video 泄漏。该报告只证明分组结构可行，不代表已有合格的 calibration/held-out 标签分配，也不使 cross-project generalization 从 UNKNOWN 升级。
- 原始媒体、旁白、绝对路径及逐单元私有标注仍只保留本地；Git 中只保存脱敏摘要及文件 SHA。

**T1 本地证据收敛（2026-12-08）：**

**T1 三通道构建批次更新（PR #308，2026-12-08）：**

- 脱敏证据已合入：`docs/t1-three-lane-build-20261208.md`，merge SHA `cfc9723d2ee1720851f9b5b690e90b9998b465c2`。本批仅更新数据证据，无生产代码、评估器或测试变更；PR head 的 Parallel governance PASS，不代表合并 SHA 的生产回归 PASS。
- Lane A：12 条 query / 17 个维护者确认 Grade 3 正例；12 条真实帧视觉混淆候选尚未 owner 确认。V3/V8 排除。
- Lane B：73 units 中 72 个 GOLD_EDIT_DERIVED 单源候选正例；E4-u05 为 src3→src4 多源转场。不得自动赋 Grade 3；31 条 query_type 未决，42/30/1 关系建议不是人工标签。
- Lane C：CN-CLIP 1.6.0、model revision、weights SHA、frame_aggregate、dim=1024、res=224、context=52 和预处理配方已由本地包核验。版本化 `preprocess_version` / `sampling_policy` 仍缺，另缺 `prompt_instruction` / vector dtype；原始配方不等同于版本 ID。分组结构可避免源视频泄漏，但尚未形成正式人工标签集及实际 calibration/held-out 结果。
- 正式 calibration 继续 BLOCKED；rejection reliability MISSING；cross-project generalization UNKNOWN；RN50 Provider BLOCKED。未运行正式 calibrator。


- 人工正例：12/12 条可复用。维护者已在 PR #304 明确决策「直接命中 = Grade 3」；金字塔项目 S01–S05 和常遇春墓项目 Q1–Q7 的正例统一记为 grade 3，历史 grade 2 记录作废。该结论只确认现有直接命中正例，不代表查询分类、其余分级相关性或拒绝校准完成。
- `query_type`：Pyramid + Changyuchun 的 12/12 query_type 已由 Jerry 确认，action=4 / other=4 / surface_texture=1 / object_state=3；spatial_relation=0（维护者确认当前现有语料无此类）。Baikal 73-unit 中 object_state=15 / action=10 / other=17 仍为 MODEL_OR_AGENT_SUGGESTION，31 条 UNRESOLVED。Issue #232 要求 spatial_relation 覆盖，因此整体 query_type acceptance 仍 MISSING；不得为覆盖率创造 query 或伪造标签。
- hard negatives：Pyramid + Changyuchun 已基于真实帧 SHA、时间戳和视觉混淆理由形成 12 条候选；状态为 `AGENT_VISUAL_CANDIDATE_NOT_OWNER_CONFIRMED`，正式 curated hard-negative 仍为 0，需 owner 审核。闭集机械补集和 Baikal 同组未采用素材仍只是候选池，不得自动升级。V3/V8 永久排除；其他正式 hard negatives 必须有真实视觉混淆证据和人工确认。
- 0–3 relevance grade：统一定义为 0=无关、1=弱相关、2=相关但非直接命中、3=直接匹配。现有 12 条确认正例为 grade 3；其余 query-asset 关系仍未完成分级，不得仅凭剪辑采用关系自动补齐。
- **Grade 口径已统一（PR #304，2026-12-08）**：维护者决定「直接命中」= grade 3；0=无关、1=弱相关、2=相关但非直接命中、3=直接匹配。既有 12 条维护者确认正例从历史 grade 2 统一按 grade 3 解释；历史 grade 2 记录作废。贝加尔湖 `GOLD_EDIT_DERIVED` 只证明人工剪辑选用了该 source clip，不足以单独决定 query 对它是 grade 2 还是 grade 3；需根据 query 与真实视觉内容关系及已有证据分级。
- 长文本候选：COZE 文档和敦煌 storyboard 虽超过 token 上限，但没有真实源视频绑定且不是合格的生成后原始旁白，仍不得作为长旁白保真样本。贝加尔湖既有 5 集真实旁白现已满足独立 source-video 绑定与人工事实复核要求，详见下方已合入的 #231 证据。
- 数据完整性：维护者本地报告确认数据集 SHA-256 与既有验证报告一致。具体完整哈希及本地路径只保留在脱敏本机证据文件，不写入仓库。

| 门禁 | 当前状态 | 依据 |
|---|---|---|
| RN50 本地比较基线 | PASS（仅限既有两项目探索性测量） | 不能外推为生产准入 |
| RN50 真实模型 Provider 准入 | **BLOCKED** | model/revision、weights SHA、input_mode、dim/res/context 与原始预处理配方已核验；`preprocess_version`、`sampling_policy` 版本化 ID、`prompt_instruction`、vector dtype 仍 MISSING |
| 拒绝阈值校准 / rejection reliability | **MISSING（NOT_EVALUATED）** | 没有独立人工 hard-negative 校准集及 held-out 结果 |
| 跨项目泛化 | **UNKNOWN** | 三项目源媒体身份不相交，但尚无合格的分级标签、curated hard negatives 和独立 held-out 评估 |
| query_type 覆盖 | **MISSING** | 12 条 query_type 已确认，但 spatial_relation=0；Baikal 31 条 UNRESOLVED，其他类型建议非 owner 标签；Issue #232 要求的 spatial_relation 覆盖未满足 |
| 长旁白事实保真与 token 上限 | **PASS（限定贝加尔湖 5 集 / 73 units）** | PR #297 脱敏报告；42/42 required facts preserved；manifest SHA 已记录 |
| UNMATCHED 已实现产品链路 | PASS（限定已合入路径） | #226、#228、#234/#237、#238、#284/#289 |
| 历史项目迁移全覆盖 | **UNKNOWN** | 尚无完整历史项目迁移审计 |

长旁白评估器本身（PR #217）及拒绝校准评估器（PR #214）已合入；当前缺少的是合格的独立人工数据，不是 CLI、评估器或更多 Mock 测试。以上本地数据收敛不产生生产代码交付，不授权修改 Matcher、Planner、Provider、tokenizer 路由或评估器。后续只有在独立人工数据证据满足准入条件且维护者明确授权后，才可启动真实 Provider / 生产向量路由工作。所有 MISSING、BLOCKED、UNKNOWN 均不得因文档更新、自动化测试或 CI 通过升级为 PASS。
### T2 — Embedding Provider 与新缓存（模型无关基础设施已落地；真实模型接入仍受 T1 准入约束）

**已落地范围（维护者 2026-12-05 明确授权）：**

- `video_director/segment_embedding.py`：逐帧向量数据模型，区分 `frame_aggregate` 与 `native_video`。
- `video_director/embedding_cache.py`：schema-v3 独立 `embedding_cache/` 命名空间，缓存指纹覆盖资产、片段、采样、预处理和模型元数据；每条缓存记录增加规范化 JSON 的 `payload_sha256`，读取时校验完整记录，发现有限向量数值被静默改写也会拒绝并重算；不复用 Marengo 缓存。schema-v2 条目因版本和缓存键变化自动失效，不迁移。
- `video_director/embedding_provider.py`：Provider Protocol、注册表及本地 Provider 状态。
- `visual_qa.py`：增加 `local_semantic_score()` 注入点；没有 Provider 时返回 `None`，不替代默认确定性基线。
- `tests/test_embedding.py`：Fake Embedder 测试；CI 不下载真实模型。
- PR #204 已合入 main：源 HEAD `82d8fbaf614a2331638dcd86b822b03b37fd2224`，main 合并提交 `f3655b42533fe3cb350a485af620a289ac60e65c`。该 SHA 的 Full hosted regression、Studio gate、并行工作流、Product IA、Windows native publication 和 workflow syntax 检查均为 PASS（2026-12-05）。

**尚未落地 / 不可推定的范围：**

- 当前没有默认注册的真实模型 Provider；没有已注册实现时，状态仍为 `LOCAL_EMBEDDER_UNCONFIGURED`。注入函数不证明默认检索链路已经启用向量召回。
- RN50、SigLIP、Qwen 尚未成为已准入生产 Provider；具体权重、维度、token 上限和性能参数未写死。
- T1 整体模型准入仍 BLOCKED；拒绝阈值校准与四类 query 覆盖仍 MISSING；跨项目泛化仍 UNKNOWN。长旁白事实保真与 token 上限门禁已在贝加尔湖限定数据范围内 PASS，不代表 embedding 检索质量或模型准入。T2 合入不改变其他门禁状态。
- 真实模型适配、注册和生产调用须满足 T1 证据并另行获得维护者授权；模型文件与本机数据不得进入 Git。

CI 继续只用 Fake Embedder 验证数据契约，不下载真实模型。

### P0 — 镜头级索引

目标：FFmpeg 镜头边界检测、片段时间戳、关键帧、增量缓存与失效管理。

初步文件所有权：

- 可改：新增独立 `video_director/shot_index.py`（优先独立模块）；必要时扩展 `asset_catalog.py` 或 `vision.py`，但应先证明无法通过新模块接入。
- 测试：新增 `tests/test_shot_index.py`。
- 禁止修改：`matcher.py`、`planner.py`、`source_usage_policy.py`、`visual_qa.py`。

P0 不实现 Embedding 模型，不将镜头索引描述为语义理解。

### P0' — 多候选召回、全局分配与拒绝

目标：先在素材级别完成候选召回、全局分配/重复惩罚和显式无匹配状态；不依赖 P0 镜头索引。P0' 的 UNMATCHED 状态机可以先实现为匹配层结构化结果，但在 FilmDocument 表达和下游行为契约通过验收前，不得将其宣称为已贯通时间线/预览/导出，也不得用旧 CompositionIR gap 充当新链路占位。

初步文件所有权：

- 可改：`matcher.py`、`source_usage_policy.py`；`planner.py` 仅在产品行为契约确认后适配未匹配状态。
- 测试：`tests/test_material_match_planner.py` 及必要的新测试。
- 禁止修改：`vision.py`、`asset_catalog.py`、`visual_qa.py`。

P0' 先使用素材级 Retriever；后续 P0 只替换 Retriever 实现，不重写全局分配逻辑。

## 8. 文件所有权、并行和集成纪律

1. 开始 P0/P0' 前，必须由本地工作区提供当前 branch、HEAD、`git status --short`；远端 GitHub 状态不能代替本地状态。
2. 一个文件同一时间只能有一个活动修改者。发现工作区已有未提交修改、分支已有同文件改动或本地 Claude Code 正在修改时，不得覆盖或抢占。
3. P0 与 P0' 只有在确认文件所有权无重叠后才能并行。若 `asset_catalog.py` 必须修改，先调整边界或串行执行。
4. T2 涉及 `visual_qa.py` / `model_config.py`，不得与任何修改这两个文件的任务并行。
5. 每个批次独立分支、小批量 PR；测试必须绑定实际提交 SHA。CI 未对该 SHA 完成，不得标记 PASS 或完成。
6. 集成时以最新主线为基线，检查 diff、测试和主线 Push CI；不盲目同步、不删除测试、不降低门槛。

## 9. 验收证据格式

每个任务逐项标记：

- **PASS**：代码、测试和对应 SHA 的 CI 证据齐全；
- **REJECT**：存在明确违反约束的实现或测试；
- **MISSING**：所需代码、测试或证据尚不存在；
- **UNKNOWN**：证据不足，不能作出判断。

不得用文档完成、函数存在、Mock 测试通过或模型可下载，替代真实能力验收。

## 10. 当前基线裁定

- Marengo 3.5：保留为显式可选 Legacy Provider；默认禁用，不能成为基础链路依赖。
- FrameVision：云端可选增强；无 Key/断网时基础检索与匹配仍须完整工作。
- T2 模型无关基础设施：**PASS（限定范围）**。PR #204 已合入 main；数据模型、Provider Protocol/注册表、schema-v2 独立缓存、`visual_qa.local_semantic_score` 注入点、Fake Embedder 测试及对应 main SHA 的 CI 均已通过。PR #289 另增加 `expected_asset_id` 缓存读取约束。该状态不代表真实模型 Provider 已注册或生产向量检索已启用。
- 真实本地 Embedding 模型接入：**BLOCKED / MISSING / UNKNOWN**。RN50 仍只是个人 CPU 比较基线候选；T1 整体准入、拒绝校准和跨项目泛化未通过。PR #204 合入不代表真实模型 Provider、权重或生产路由已经完成。
- `frame_aggregate` 与 `native_video`：必须区分，缓存不得混用。
- T0/T1/T2/P0/P0'：T2 模型无关基础设施与 P0 镜头索引/Asset Catalog 回读已合入；P0' 的 Director → CompositionIR → FilmDocument UNMATCHED 路径及其 Timeline/Preview/QC/导出下游已分别合入。真实模型 Provider、权重、生产向量检索和拒绝校准仍受 T1 MISSING/BLOCKED 门禁约束。
- UNMATCHED：Director 缺失/无效分配经 CompositionIR `LayerType.unmatched` 进入 FilmDocument 的生产路径已合入（PR #284/#289）；Timeline/Inspector/Preview、生产 QC、正式导出阻断及显式 NON_FINAL 占位导出已分别合入（#226、#234/#237、#228、#238）。历史项目迁移全覆盖审计仍为 **UNKNOWN**，不得因单次迁移测试或 CI 通过改为 PASS。
- 本文件提交不代表任何代码任务已完成，也不代表本地工作区状态已核实。

### FilmDocument UNMATCHED downstream implementation contract

???????? [`film-document-unmatched-product-contract.md`](film-document-unmatched-product-contract.md)????? canonical `tag="unmatched"` ?????? intentional gap ??????????????????????????????????????? NON_FINAL ?????????????????????????????????


### T1 执行方向修订：复用既有人工剪辑金标准，不重复标注（2026-12-08）

本节优先级高于本文件此前快照中关于“先补齐四类 query_type / 全量人工分级后才可运行任何评估”的执行描述。旧快照保留为历史证据，不再作为重复人工工作的指令。

**空间关系类别：当前三项目数据无样本，不作为现有语料评估的阻断门槛。** PR #311 的跨项目核验确认 action=14 / other=52 / surface_texture=1 / object_state=18 / spatial_relation=0；Baikal 31 条原空类型单元均为叙事连接句、观点或设问，建议归入 other。不得为满足类别覆盖而创造查询或伪造标签。该结论只描述当前语料，不宣称模型已具备空间关系能力。

**已有金标准必须直接用于检索评估：**
- Pyramid / Changyuchun 既有维护者确认的直接命中正例继续按 Grade 3 使用。
- Baikal 73/73 retrieval unit 的 `GOLD_EDIT_DERIVED` 关系是人工剪辑实际选用 source clip 的金标准证据，必须用于评估候选排序与剪辑目标命中；E4-u05 的 src3→src4 多源转场保持多源语义。
- `GOLD_EDIT_DERIVED` 不自动等同于 query-asset Grade 3，也不自动产生 hard-negative。评估报告应保留该证据原始语义，不得为了凑齐 0–3 标签而转换。

**下一阶段先做可完成的真实检索评估，不等待拒绝校准门禁：**
1. 本地 Claude Code 复用已有本地标注、人工剪辑成片、73-unit 映射、12-query 数据、逐帧证据、模型文件/缓存及历史报告；不得要求维护者重复标注、重新核对已确认素材、重抓媒体、重下模型或重复已完成的 benchmark。
2. 使用既有 `tools/benchmark_local_embedding.py`、`tools/evaluate_long_narration.py`、PR #214 evaluator 和 PR #216 cross-project aggregator；只按工具真实支持的数据契约运行，不重写或另造评估工具。
3. 先输出现有金标准可支持的 HitRate@K、MRR、适用时的 nDCG、完整候选排名/分数、失败样本，并按项目、source-video group 和 `frame_aggregate` / `native_video` 分开报告。
4. 对可由真实配置、模型文件、缓存及历史报告恢复的指纹字段自动恢复；缺失的版本化字段如实标记，不编造 `preprocess_version` 或 `sampling_policy`。
5. 拒绝阈值校准与 held-out 拒绝可靠性是独立结论：只有已有数据真实满足 hard-negative、grade、分组隔离和指纹契约时才运行。若不满足，拒绝可靠性仍为 MISSING，但不得因此阻断现有金标准上的检索排序评估。

**禁止重复工作：** 不再启动全量 query_type 人工复标、全量 0–3 人工分级或人工剪辑金标准重做；不将 12 条视觉混淆候选或机械补集擅自升级为正式 curated hard negatives；不重建 evaluator/calibrator/aggregator；不修改 Matcher、Planner、Provider、tokenizer 或生产路由。

本修订仅调整数据评估顺序与现有语料门禁解释，不降低已有拒绝校准的统计验收标准，也不宣称真实 Provider 或生产向量路由已准入。

### T1 Baikal RN50 首次闭集检索排序结果（2026-12-09）

本节记录 PR #324 合入的脱敏证据：`docs/t1-rn50-baikal-first-retrieval-20261209.md`。该结果完成了此前“先运行已有金标准支持的真实检索排序评估”这一执行步骤；它只更新 Baikal 排序探索状态，不改变其他 T1 门禁。

- 72 个单源 `GOLD_EDIT_DERIVED` unit 计分；E4-u05 src3→src4 多源转场保留但不计分。
- 每集8个源片段组成闭集；5集、170帧；RN50 CPU逐帧编码、mean-pool，再做文本余弦排序。
- 72-unit micro MRR **0.5093**（精确值 0.509276，72个unit等权）；5-episode macro MRR **0.5110**（精确值 0.511026，5集等权）；Hit@1 **22/72（0.3056）**；Hit@5 **53/72（0.7361）**；best_rank>5 失败 unit **19**。
- 逐集 MRR：ep1 **0.4528** / ep2 **0.5621** / ep3 **0.5284** / ep4 **0.4065** / ep5 **0.6053**。
- checkpoint SHA-256：`b196ee3ee528b70be1158ab1aafb1d2f1c801ad2d9ffb3bae31b0d305f82fc88`；revision：`b6105b749b09abbca05625f362e2c91920e9e816`。
- `GOLD_EDIT_DERIVED` 仅用于 binary source-clip hit，不升级 Grade 3；query_type 为 unclassified；正式 curated hard-negative 仍为0。

**本次完成项：** Baikal RN50 闭集排序探索 **PASS（限定72个单源 unit）**。

**保持不变：** RN50 真实 Provider / 生产向量路由 **BLOCKED**；拒绝可靠性 **MISSING**；跨项目泛化 **UNKNOWN**；query_type 覆盖及完整 Grade 0–3 分级 **MISSING**。本报告不含逐 unit 查询、候选排名/分数或私有数据，不能从 Git 脱敏摘要独立重算；不授权修改 Matcher、Planner、Provider、tokenizer、生产路由、evaluator、calibrator 或 aggregator。

**执行顺序修正：** Baikal 首次排序评估已完成，不再要求重复抽帧、重跑 RN50 或重做已完成的 benchmark。后续仅在新增的、满足本规约的独立人工数据可用时推进拒绝校准或准入工作；不得为制造代码交付而放宽门禁。

## 11. 当前主线实施与质量验收状态（2026-12-11）

本节是当前权威状态，优先于本文件此前的历史快照。**“ranking-only MVP 已落地”与“T1 全量模型质量准入已通过”是两个不同结论，禁止混写。**

### 11.1 当前主线与代码交付

- 当前主线（含状态文档同步）：`c56b7d2b506402da15946375cf1a212118925228`；生产代码基线为 PR #442 合并提交 `4b450ace1d4ae3dda66286f73374504efd017b32`。
- [PR #430：RN50 视觉候选进入现有 Matcher 并与确定性候选 RRF 融合](https://github.com/just2512/video-director/pull/430)，合并提交 `ec72a18abf2bd1de1efa4a8c9378d3decc627a01`。复用既有 FFmpeg Shot Index、Embedding Cache、CandidateRetriever、全局分配和 LLM 选择路径；只增加 ranking-only 视觉候选，不用未校准余弦阈值拒绝素材。模型缺失时保留原确定性/LLM 路径。
- [PR #433：使用 Director 已选定的 visual_intent 作为本地向量查询](https://github.com/just2512/video-director/pull/433)。简洁的 `visual_intent` 仅进入本地 embedding query；原始 narration 仍保留给 LLM 和确定性匹配，不做静默截断，不改变 Planner 或分配逻辑。
- [PR #436：拒绝校准阈值绑定完整向量身份](https://github.com/just2512/video-director/pull/436)，合并提交 `415a35a1f0ff1214d8e8fd132767cd64fb9ebe78`。阈值身份包含输入模式、模型/权重、revision、预处理/采样、dtype、向量维度和归一化；这是校准身份契约，不代表拒绝可靠性已经通过。
- [PR #438：RN50 Provider 指纹契约测试](https://github.com/just2512/video-director/pull/438)，合并提交 `35e5f7a2cb0b6c101b71f7c5853d20902e4d2ad5`。锁定真实 Provider 的 model/revision/weights SHA、1024 维、float32、归一化、预处理、采样和镜头切分指纹，并测试不兼容向量表示拒绝。
- [PR #442：Benchmark 指纹与报告聚合防错](https://github.com/just2512/video-director/pull/442)，合并提交 `4b450ace1d4ae3dda66286f73374504efd017b32`。报告记录实际加载 dtype、维度、归一化、输入模式和文本指令身份；不同向量表示不按同一模型标签混算；缺少任一推理身份字段的报告按项目隔离，保持 `MISSING / EXPLORATORY_ONLY`，不把未知当成相同。

### 11.2 全规约实施状态

| 范围 | 状态 | 当前裁定 |
|---|---|---|
| T0 只读代码审计 | PASS（限定既有源码与测试审计范围） | 现有 Provider、缓存、Matcher、Planner、FilmDocument、QC、Preview/Export 调用关系已有记录；不代表历史项目迁移全覆盖 |
| T2 Provider / SegmentEmbedding / 独立缓存 | PASS | 模型无关数据契约、缓存指纹、逐帧向量、缓存完整性和资产身份校验已合入 |
| P0 镜头级索引 | PASS | FFmpeg 镜头切分、关键帧、持久化索引、失效和缓存完整性已有实现与测试 |
| P0' 多候选召回 / 全局分配 | PASS | 现有素材级召回、全局唯一分配、显式 UNMATCHED 已贯通 |
| UNMATCHED 下游产品链路 | PASS（限定已实现路径） | Timeline / Inspector / Preview / QC / 默认正式导出阻断 / NON_FINAL 占位导出均已实现 |
| Marengo / FrameVision 显式可选与离线基线 | PASS（限定自动化覆盖范围） | Marengo 不进入默认路径；无 Key 离线基础检索/匹配测试已存在；FrameVision 是可选云增强 |
| RN50 本地 Provider 与生产候选召回 | PASS（ranking-only MVP） | PR #430 已接入现有 Retriever/Matcher；不等于开放式召回质量、自动拒绝或完整模型准入均已通过 |
| Director visual_intent 短查询接入 | PASS | PR #433 将短视觉意图只传给本地向量查询，原旁白仍用于 LLM/确定性匹配；不宣称长文本被 RN50 直接完整编码 |
| RN50 Provider 指纹契约 | PASS | PR #438 及其精确 head 的 Full Python/browser、Studio gate、governance、workflow syntax 均通过 |
| 校准阈值向量身份绑定 | PASS（仅身份契约） | PR #436 已合入；不等于已有可靠阈值 |
| Benchmark / 聚合身份完整性 | PASS（代码与 CI 契约） | PR #442 已合入；实际私有旧报告仍需本机重新聚合以确认缺失字段 |
| RN50 两项目历史排序报告 | PASS（仅各项目既有排序实验）；跨项目合并值 EXPLORATORY_ONLY | 旧报告 query-weighted MRR 0.6980 / hard-negative Top-1 5/12 是 PR #442 前的历史合并快照。报告缺失部分推理指纹字段；PR #442 已按项目隔离不完整身份。不得将 0.6980 当作有效跨项目 PASS，待本机按新身份契约重新聚合 |
| Baikal RN50 闭集排序 | PASS（限定 72 个单源 unit） | micro MRR 0.5093、Hit@1 22/72、Hit@5 53/72；不证明开放候选池召回或生产质量 |
| 长旁白事实保真 | PASS（限定 5 集 / 73 units） | 42/42 required facts 保留；不外推为检索、拒绝或泛化 PASS |
| 独立 curated hard-negative 校准数据 | MISSING | 现有 12 条视觉混淆项仍是候选，不能自动升级为正式人工确认负例 |
| 拒绝可靠性 / held-out | MISSING | 现有双向阈值实验已显示单一绝对阈值跨项目失败；不得启用未校准自动拒绝 |
| 跨项目泛化 | UNKNOWN | 现有两项目/12 查询证据不足，不能证明泛化 |
| query_type / 0–3 分级完整覆盖 | MISSING（数据范围边界已知） | 当前 spatial_relation=0 是现有语料无样本，不阻断其余既有语料评估；不得创造标签或样本 |
| 历史 FilmDocument 项目迁移全覆盖 | UNKNOWN | 尚无完整真实历史 gap/unmatched 项目样本审计；已有代码测试不等于全量迁移审计 |

### 11.3 当前剩余执行动作

1. **本机只做既有报告重新聚合，不重跑模型。** 在 PR #442 合入后，使用当前 `tools/compare_embedding_reports.py` 读取维护者本机已有 manifest 和历史 JSON 报告；输出新的脱敏聚合报告、manifest SHA、各报告 SHA、缺失指纹字段及输出 SHA-256。不得重新下载权重、重抓媒体、重编码、重标注或重复已完成 benchmark。
2. **检查已有 hard-negative 的签核证据。** 只接受现有数据中明确的 owner-confirmed / curated 证据和可追溯分组；不能把 12 条视觉候选、闭集机械补集或非 gold 素材自动升级为正式 hard negatives。不存在签核证据时拒绝可靠性仍为 MISSING。
3. 若现有本机产物没有新的、独立且合格的人工校准/held-out 数据，则停止重复计算旧阈值，继续将拒绝可靠性记为 MISSING、跨项目泛化记为 UNKNOWN。不得为了使状态变绿而更改标签含义或降低验收标准。
4. 不增加模型、不增加云服务、不修改 Planner/分配/UNMATCHED/UI，不新增校准算法或额外基础设施；任何超出本规约的功能必须另行取得维护者授权。

### 11.4 质量状态解释

当前已交付的是**本地 RN50 ranking-only 视觉候选增强**：它可以参与现有匹配排序，同时保留确定性/LLM 原路径。完整自动拒绝可靠性、跨项目泛化及全部人工标签门禁仍未通过。不能把上述 MISSING / UNKNOWN 说成代码没落地，也不能因代码和 CI 通过把这些数据质量门槛升级为 PASS。

