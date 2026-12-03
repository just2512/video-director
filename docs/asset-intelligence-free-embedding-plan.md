# Asset Intelligence：零付费 API 的素材语义检索实施规约

> 状态：执行基线草案（2026-12-01）
>
> 本文固化技术边界、任务顺序、文件所有权和验收要求。它不是代码完成声明；T0/T1 未通过前，不得把候选模型或接口标记为已实现。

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

## 3. 缓存与模型指纹契约（T1 通过后实施）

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

### 5.3 UNMATCHED 是待确认的产品行为契约

取消顺序兜底属于行为变更。不得静默用第一个素材凑数，也不得在没有核查下游行为前直接断言占位槽可兼容。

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

### T1 — Windows 本机模型准入实测（T2 的前置条件）

在 Windows 11、无独立 GPU、16GB RAM 的目标机器上，使用仓库外的临时验证脚本评估候选模型。CI 不下载大模型，权重不进入 Git。

必须核查：

1. **许可证**：代码仓库、模型权重、tokenizer、预处理资产分别核实许可证和商业使用/再分发条件；保留来源链接、许可证文本和核查结论。
2. **内存**：实测加载前后进程 RSS/Working Set、冷启动峰值、推理峰值、释放后内存表现。
3. **延迟**：实测文本编码，以及一个片段多帧编码、聚合的实际耗时；记录硬件、Python/推理运行时、线程配置、模型精度和样本。
4. **中文跨模态质量**：用本地真实素材和中文查询构造正样本、近似干扰项，比较关键词基线与向量检索排序；记录失败案例和纯动作时序边界。
5. **可复现性**：模型权重运行时下载，校验固定 SHA-256；记录 tokenizer/model revision、依赖版本和下载来源。

任何速度、内存和质量结论均以目标 Windows 机器实测为准。未通过许可证或本机实测，不进入项目依赖，不进入默认能力目录。

### T2 — Embedding Provider 与新缓存（仅 T1 通过后）

- 新建独立 Embedding Provider 模块和模型无关缓存 schema。
- 先实现模型对一致性、逐帧向量、指纹隔离、校验和 Fake Embedder 测试。
- `visual_qa.py` 只做最小接线；它含 Marengo 现有调用与缓存，不与其他任务并行修改。
- 不提前写死具体模型名、维度、token 上限或性能数据。
- 真实模型文件按需下载并校验哈希，不进 Git；CI 仅运行 Fake Embedder 测试。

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
- 免费 Embedding：当前尚未选型、尚未本机验证、尚未接入；T1 是 T2 的硬前置条件。
- `frame_aggregate` 与 `native_video`：必须区分，缓存不得混用。
- T0/T1/T2/P0/P0'：按本文件顺序和准入条件执行；P0 与 P0' 可在文件所有权确认后并行。
- UNMATCHED：旧 CompositionIR gap 渲染与 FilmDocument 迁移行为存在已证实分叉；FilmDocument 表达及端到端行为仍为 BLOCKED，不能以旧链路测试替代新链路验收。
- 本文件提交不代表任何代码任务已完成，也不代表本地工作区状态已核实。
