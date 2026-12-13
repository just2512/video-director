# Video Director 专业影片工程能力增强实施方案

**状态：** 执行基线（个人本机使用）
**编制日期：** 2026-12-12
**Video Director 基线：** `606e0609dcaef9be5a7ff947cc8d9561cbc0292a`
**OpenFilm 参考基线：** `0055095baa10c9492d688dceb0f36aeb285e0b1d`
**配套约束：** [能力增强执行约束](video-director-capability-enhancement-contract.md)
**本地执行：** [Claude Code 本地执行 Runbook](claude-code-local-execution-runbook.md)

---

## 1. 目标与边界

本方案将前两轮差距分析合并为一套实施路线，目标是在现有 Video Director 上补齐专业影片制作和工程管理能力：

1. Edit：完整、稳定的专业时间线编辑。
2. Screening：影片审看、逐帧控制、画面标注和 AI 指向式修改。
3. Color：独立调色工作台和预览/导出一致的色彩管线。
4. Project History：完整影片工程的版本保存、比较、分支、恢复和格式升级。
5. Asset Graph：全局素材身份、工程依赖闭包、离线/丢失检测和历史版本资源保护。
6. Plugin Host：可安装、启停、版本兼容、权限受控的本地扩展体系。

**产品定位不变：** AI Director 仍负责理解文案、语义匹配、镜头规划、旁白主轴和自动导演；专业编辑工作台负责审看与精细控制。不能把产品退化成普通 NLE，也不能为了对标 OpenFilm 重建已经工作的功能。

**使用范围：** 本项目是维护者个人本机使用。设计不包含账号体系、多人协作、云端工程同步、公共分享、社区素材市场、插件商城、商业交付或面向第三方的授权流程。不要为这些场景增加代码、服务或验收项。

允许按需直接移植和复用 OpenFilm 中适合个人本机使用的模块。优先复用成熟的实现、数据契约、测试和交互；不要求逐文件复制整仓，也不要求将 OpenFilm 作为运行时服务。不得将许可审查或公共分发流程加入技术门禁。

## 2. 设计总原则

### 2.1 唯一影片事实源

`film.html` / FilmDocument 是项目初始化后的唯一影片编辑和渲染权威。AI Director、Edit、Screening、Color、History 和插件必须围绕同一份 FilmDocument 工作。

- CompositionIR 继续作为导演规划和旧项目迁移输入；不再拥有已初始化项目的第二条可写时间线。
- 所有持久化影片修改必须变成稳定 ID 寻址、revision 绑定的 FilmOperation 或等价事务。
- AI 只能先生成提案；预览、确认和应用必须绑定相同的 base revision。
- 不允许工作台直接绕过 FilmDocument API 写入 `film.html`。
- 不允许 Edit、Color 或插件各自维护一份与 FilmDocument 竞争的时间线。

### 2.2 工程完整性高于 UI 数量

一个工程版本必须能够恢复实际可播放、可预览、可导出的完整影片，而不只是恢复 `film.html` 字节。历史版本必须包含影片依赖的场景页面、样式、脚本、字体、LUT、字幕 sidecar、项目级状态和确实引用的媒体内容。

### 2.3 预览与最终导出共用语义

- 使用相同的影片时间轴、clip ID、素材源区间、调色数据和 revision。
- Render 前必须建立稳定资源快照；原始文件在快照期间变化时拒绝继续。
- 预览帧、Screening 截图和 MP4 采样帧必须能追溯到同一个 revision 与时间点。
- 不宣称任意 HTML/WebGL 都天然逐帧确定；能力边界必须由实测矩阵说明。

### 2.4 增强已有系统，不复制已有系统

已有 React Studio、FilmStore、时间线剪辑数学、Preview、Film Runtime、Film Renderer、Asset Catalog、Project Manifest 和 SceneResourceSnapshot 是本方案的基础。实施前先以当前 main 做能力盘点，不得仅凭功能名称判断缺失。

## 3. 当前基线：已有能力与真实缺口

以 Video Director main `606e0609dcaef9be5a7ff947cc8d9561cbc0292a` 为基线。

| 领域 | 当前已有基础 | 真正需要补齐 |
|---|---|---|
| Edit | React Studio、FilmStore、多轨时间线、稳定 ID、Move/Trim/Roll/Slide/Slip、Insert/Overwrite、Ripple Delete、吸附、关键帧、Bezier、音量包络、Undo/Redo、revision 冲突保护 | 对照 OpenFilm Cut 做语义级差距审计；补齐仍缺失的 Source Monitor/Program Monitor 工作流、剪辑操作边界、属性批量应用、操作组合回归；不重写现有时间线 |
| Screening | Film Runtime、Preview、Look、逐帧捕获、资源就绪等待、帧回执、渲染 QC | 独立审看工作区、胶片条/逐帧浏览、revision A/B 比较、画面局部标注、时间范围标记、将截图与 clip/time/revision 绑定的 AI 提案上下文 |
| Color | 文字/背景色、透明度和部分 CSS filter/视觉属性；预览和导出有各自运行路径 | 视频级一级调色、色轮、曲线、HSL、LUT 链、调色文件持久化、色彩空间约束、预览和 MP4 同源计算 |
| History | `.film-history.json` 最近 200 项 Undo/Redo；`director_history.db` 会话/草稿；外部修改历史、事务日志 | 完整项目文件快照、媒体内容寻址、版本图、命名版本、差异查看、恢复、历史格式升级和全量项目迁移 |
| Asset | 全局 Asset Catalog、SHA 内容去重、缩略图/镜头索引、项目 Manifest、SceneResourceSnapshot | 统一跨项目引用图、场景依赖递归闭包、素材离线/丢失诊断、原位重新连接、历史版本引用保护和安全清理 |
| Plugins | Capability Registry / Manifest、MCP 工具入口、现有服务和工作台模块 | 真正的本地 Plugin Host：发现、启停、版本/API 兼容、配置持久化、工作台扩展位、服务扩展和明确权限边界 |

### 3.1 现有代码的复用入口

- Edit / Studio：`studio_ui/`、`remotion_runtime/src/film-store.ts`、`remotion_runtime/src/film-timeline-contract.ts`、`remotion_runtime/src/film-timeline-gesture-controller.ts`、`webui/static/js/film-studio.js`。
- FilmDocument / Runtime / Render：`video_director/film_document.py`、`video_director/film_scene_runtime.py`、`webui/static/js/film-runtime.js`、`video_director/film_render.py`。
- Assets / dependencies：`video_director/asset_catalog.py`、`video_director/project_manifest.py`、`video_director/film_resource_snapshot.py`。
- Migration：`build_film_from_composition()`、`initialize_project_film()`、`docs/composition-ir-migration-field-audit.md` 和既有迁移测试。
- History / watcher：`video_director/film_document.py` 的 Undo/Redo、事务和 `video_director/film_watch.py`。
- Plugin / AI tools：`video_director/capability_registry/`、`video_director/film_mcp_server.py`、`video_director/agent_gateway/`。

### 3.2 OpenFilm 可直接复用的参考模块

参考仓库固定在 `0055095baa10c9492d688dceb0f36aeb285e0b1d`。后续实现若选择更新的 OpenFilm commit，必须在任务卡中记录新的源 SHA 和具体路径。

| 能力 | 优先复用的 OpenFilm 路径 | 移植说明 |
|---|---|---|
| Edit 工作台 | `plugins/cut/src/components/Timeline.tsx`、`LayersPanel.tsx`、`InspectorPanel.tsx`、`SourcePreview.tsx`、`ProjectView.tsx`、`plugins/cut/src/editor/`、`plugins/cut/src/lib/` | 优先移植缺失交互和纯函数；通过本项目 FilmDocument adapter 写入，不能引入第二个 film state |
| Screening | `plugins/cut/src/components/ViewerBar.tsx`、`ViewerZoom.tsx`、`FilmFullscreenBar.tsx`、`FramePicker.tsx`、`export/FilmStrip.tsx`、`plugins/film/lib/look.mjs` | 复用 viewer、帧选择和审看交互；截图和标注必须附着到本项目 revision/clip ID |
| Color | `plugins/cut/src/components/inspector-color.tsx`、`plugins/cut/src/adjust/Wheels.tsx`、`CurveEditor.tsx`、`plugins/cut/src/lib/clip-color.ts`、`color-files.ts`、`plugins/film/lib/video-lut.mjs`、`plugins/film/lib/color/` | 优先移植调色控件、文件链和 LUT 解析/处理；把持久化和预览/导出接入本项目统一 revision/renderer |
| Project History | `packages/openfilm/studio/server/history.mjs`、`history-store.mjs`、`history-migrate.mjs`、`history-view.mjs`、`plugins/film/server/closure.mjs`、`packages/openfilm/studio/ui/src/lib/project-history.ts`、`ProjectHistoryControls.tsx` | 优先复用 Git object/history、内容寻址媒体、依赖闭包和历史格式升级思路；适配本项目路径、Windows 和项目锁 |
| Plugin Host | `plugins/*/plugin.json`、`packages/openfilm/studio/ui/src/lib/plugin-api.ts`、`packages/openfilm/studio/server/plugin-hooks.mjs`、`plugins/cut/plugin.json` | 复用 Manifest、Workbench/block、能力声明和扩展点结构；不引入社区市场或共享服务 |
| Film Protocol | `plugins/film/SPEC.md`、`plugins/film/lib/film-doc.mjs`、`plugins/film/server/ops.mjs` | 以协议语义和测试为参照；本项目现有 FilmDocument 为权威，需做兼容适配，不能同时存在两种写入权威 |

**复用方式：** 先选定需要的文件/算法/组件，固定来源 SHA，移植到本仓库并补本项目适配与回归；优先复用成熟逻辑和测试，不要求引入整个 OpenFilm monorepo 的 package graph、服务端或社区模块。需要引入 Node 运行依赖时，先证明现有 Python/React/FFmpeg 环境无法合理复用，再由维护者决定。

## 4. 目标架构

```text
AI Director / 人工操作 / 本地 Agent
             |
       Studio Workbench Host
  +----------+----------+-----------+
  |          |          |           |
 Edit     Screening    Color      Plugins
  |          |          |           |
  +----------+----------+-----------+
             |
        FilmDocument
   stable IDs / revision / operations
             |
   Project Manifest + Asset Graph
             |
    Dependency Closure / Snapshots
             |
   Project History (Git object store)
             |
   Shared Runtime / Color Pipeline
             |
       Preview / Look / MP4 / QC
```

### 4.1 关键实体

| 实体 | 责任 | 不承担的责任 |
|---|---|---|
| FilmDocument | 当前影片时间线、轨道/片段、clip 属性、调色引用、稳定 ID、revision | 不保存插件 UI 临时状态，不取代导演规划历史 |
| Project Manifest | 项目元数据、项目资产引用、格式版本、工作台/插件状态的引用清单 | 不另存一份时间线 |
| Asset Graph | project → film → scene/clip → asset/file 的引用边和内容指纹 | 不复制 Asset Catalog 的权威元数据 |
| Dependency Closure | 计算一个影片版本真正依赖的文件集合 | 不把 renders、cache、日志当成影片依赖 |
| Project History | 版本提交、文件树、媒体对象、父子关系、恢复和升级 | 不替代每次编辑的 Undo/Redo |
| Plugin Host | 插件 Manifest、加载、API 兼容、权限和生命周期 | 不允许插件绕过 FilmDocument 或独立改写项目权威状态 |
| Shared Render | 同 revision 的 Preview/Screening/Color/MP4 运行语义 | 不允许某个工作台私有渲染一份不一致的影片 |

### 4.2 Project History 目录建议

```text
<ProjectRoot>/
  film.html
  scenes/
  assets/
  looks/
  project.json / manifest.json
  .video-director/
    history/
      format.json
      git/             # 项目专属 Git 数据库；不碰项目根目录 .git
      media/<sha256>   # 大型媒体内容寻址存储
    reviews/
    plugin-state/
```

目录名最终以当前项目存储约定为准。不得假定用户一定使用 Git 管理项目根目录；历史引擎必须有独立 `gitDir`，所有 Git 调用显式指定 `--git-dir` 和 `--work-tree`，不得读取或修改项目根目录的个人 Git hooks/config。

## 5. 六个领域实施设计

## 5.1 Edit：专业时间线编辑

### 已有能力保护

保留现有 React Studio / FilmStore 和 revision-checked operation adapter。不得为复用 OpenFilm Cut 而整体替换当前 UI，也不得同时保留两套时间线状态。

### 增强内容

1. Source Monitor 与 Program Monitor 分离：素材源时间和影片时间分别显示、定位和记录；Source 入点/出点转成 FilmDocument 插入操作。
2. 补齐操作语义矩阵：Insert/Overwrite、Lift/Ripple Delete、Trim/Roll/Slip/Slide、Speed、Transition、Track Sync、Group/Clipboard、Copy Attributes 等逐项对照 OpenFilm Cut 和现有实现。
3. 完善多片段属性复制/应用、轨道同步编辑、替换素材预览和区间导出。
4. 统一 Frame Clock：所有 UI gesture 使用统一帧吸附和边界函数；当前持久化 seconds 格式向后兼容，不做未经全链验收的时间单位大迁移。
5. UI 缺口优先直接移植 OpenFilm Cut 对应 React 组件/纯函数，再接本项目 adapter；只有无法适配时才重写。

### 验收

- 每种支持的剪辑操作都有：前置条件、纯函数数学、预览结果、FilmOperation、Undo/Redo、渲染结果测试。
- 一次用户手势/一次批量 AI 提案只产生一个可撤销事务。
- Preview 和 pointer-up commit 使用同一个解析结果。
- Stale revision、锁轨、缺失 clip ID、素材源范围不明时 fail-closed。
- React Studio 是唯一正式时间线 UI；fallback 仅保持兼容，不再增加第二套产品交互。

## 5.2 Screening：影片审看与画面指向

### 新增工作区

1. 全屏播放、帧步进、时间码定位、缩放和平移。
2. 胶片条/联系表，按 clip 和时间索引帧；可从胶片条跳转到 Program Monitor。
3. Revision A/B：比较两个已保存 Project History revision 的同一时间点；若 clip 映射变化，明确显示不可直接比较。
4. 局部标注：矩形、点、自由圈选，坐标使用 0–1 归一化画布坐标，并保存 frame time、clip ID、FilmDocument revision。
5. 时间范围审看：对片段/区间写评论和问题项；标注本身是 review metadata，不是另一条时间线。
6. AI 指向修改：把截图、选区、clip ID、frame time、revision 与用户指令组成只读 evidence packet；AI 生成 revision-bound proposal，用户确认后经 FilmDocument 操作应用。

### 持久化边界

- Review marker/review item 存于项目级 review state，和 Project History 一起快照。
- 不把截图二进制直接塞入 `film.html`；保存相对路径、SHA-256、frame time 和来源 revision。
- 外部文件或 FilmDocument revision 改变时，旧提案标记过期；历史审看记录保留，不自动迁移到不相同的 clip。

### 验收

- 任何截图能回溯到 exact project revision、clip ID、frame time 和资源快照。
- 选区坐标在窗口缩放/全屏切换后仍准确。
- AI 提案未确认前不写入 FilmDocument。
- Revision A/B 不可对应时拒绝伪比较。
- Screening 截图和 MP4 同时间采样画面通过真实 Chromium/导出帧对照。

## 5.3 Color：独立调色工作台和共享色彩管线

### MVP 范围

首阶段锁定 SDR Rec.709，不同时做 HDR/Log 完整工作流。实现：

- Basic：曝光、对比度、色温、Tint、饱和度、Vibrance、高光、阴影、白场、黑场。
- Wheels：Lift/Gamma/Gain 或 Shadows/Midtones/Highlights。
- Curves：Master/R/G/B 曲线。
- HSL：按颜色区间控制 Hue/Saturation/Lightness。
- LUT：`.cube` 导入、校验、内容哈希、预览、应用、移除。
- Clip Grade：单片段和多选批量应用；复制/粘贴调色。
- Scopes：Waveform、RGB Parade、Histogram、Vectorscope；必须读取真实帧像素。

### 色彩数据与渲染

1. 以版本化的结构化 Grade 数据作为可验证配置；LUT/曲线文件保存为项目相对文件并加入 Asset Graph。
2. Grade 写入必须绑定 clip ID 和 FilmDocument revision。文件写入与 FilmDocument 样式/引用变更组成同一撤销事务。
3. 直接复用 OpenFilm `clip-color.ts`、`color-files.ts`、`inspector-color.tsx`、Wheels/CurveEditor 和 LUT 解析/变换逻辑；适配本项目的 Film API、文件写入、revision 和 undo。
4. 统一处理顺序：输入色彩转换 → 一级调色 → 曲线/HSL → LUT 链 → 输出转换。
5. Browser/WebGL Preview 和 FFmpeg Render 必须使用同一个规范化调色配置/同一 LUT 结果。不能一个走 CSS filter、另一个走不同 FFmpeg 滤镜组合。
6. 调色文件变化必须触发 watcher、revision/依赖快照更新；历史版本必须能还原旧 LUT/Grade。

### 验收

- 同一素材、同一时间和同一 Grade 的 Preview/Screening/MP4 对照通过。
- LUT 导入拒绝非法、NaN/Infinity、尺寸或范围错误；同内容按 hash 去重。
- Undo/Redo 同时恢复 FilmDocument 引用和调色文件。
- 缺少 LUT 或色彩文件时明确失败，不静默用默认颜色代替。
- 示波器从真实画面数据计算；无帧数据时不得展示伪造波形。

## 5.4 Project History：完整工程版本管理

### 核心设计

优先直接复用 OpenFilm History 的核心结构和实现思路：

- `history.mjs`：版本生命周期、状态、保存、checkout、恢复。
- `history-store.mjs`：Git object/tree、内容哈希、媒体对象、文件读写。
- `history-migrate.mjs`：历史格式升级、分支/标签转换、原子替换。
- `history-view.mjs`：当前文件夹和历史快照的统一只读视图。
- `plugins/film/server/closure.mjs`：影片依赖闭包。
- `project-history.ts` / `ProjectHistoryControls.tsx`：版本图、查看和恢复 UI。

移植后使用项目私有历史库目录；根项目的 `.git` 必须完全不受影响。仓库根目录的开发 Git 与项目内的影片历史 Git 是两个不同数据库。

### 每个版本包含

- `film.html`。
- 所有被影片引用的 `scenes/`、HTML/CSS/JS/SVG、字体和数据文件。
- LUT/Color grade 文件。
- 被引用的照片、视频、音频及必要 sidecar。
- Project Manifest、markers、review state、启用插件需要的持久化状态。
- 可验证的文件 SHA-256、大小、相对路径和依赖来源。

默认排除可重建的 render 输出、frame cache、thumbnail cache、临时工作目录、日志、模型权重和无关素材。排除规则必须可审计，不能因为“文件较大”就丢失实际被影片引用的内容。

### 存储与操作

- Git commits 保存版本树、父子关系、分支和标签。
- 视频/音频/图片/大文件使用 SHA-256 内容寻址对象；Git tree 保存指针，不把大视频 delta-pack 进 Git。
- 同内容只存一份；NTFS 不支持 reflink 时安全复制，不假定硬链接/克隆一定可用。
- 每次保存必须先计算依赖闭包，检测文件在读取期间变化。
- Restore 先校验所有对象，再写临时目录、复验 SHA、记录事务、原子切换；中断可恢复。
- Checkout 对脏工作区 fail-closed，除非用户明确选择保留/丢弃策略；不得静默覆盖未保存修改。
- 版本可命名、可比较、可预览、可恢复、可复制；分支只用于明确的个人试验版本，不引入多人协作语义。
- 历史库格式使用单独的 `format.json` 版本号；升级必须可重入，保留旧库直到新库 fsck/校验通过。

### 验收

- 保存版本后可恢复 film.html、场景文件、调色文件和引用媒体的字节级内容。
- 修改或替换原始素材后，旧版本仍恢复旧素材内容。
- 移动项目目录后历史库仍可用。
- 不读取/修改项目根目录 .git。
- Windows 路径、大小写、长路径、文件锁、原子替换和中断恢复均有本地验收。
- 历史库损坏时保留原目录并明确报错，不自动覆盖。

## 5.5 Asset Graph：完整素材与依赖管理

### 复用已有 Asset Library

`asset_catalog.py` 仍是全局素材目录权威；`project_manifest.py` 仍管理项目引用。不要新增第二套素材 Catalog。

### 增强为引用图

节点：
- Project
- FilmDocument / Revision
- Track / Clip
- Asset Catalog Asset
- Project-local file
- Scene page / CSS / JS / Font
- LUT / Grade resource
- Sidecar / Subtitle
- Plugin persistent resource

边：
- contains
- references
- imports
- renders-with
- sidecar-of
- version-pins

身份：
- Asset ID 为业务引用身份。
- SHA-256 为内容身份。
- 路径只是可变定位，不是唯一身份。
- SceneResourceSnapshot 可继续负责渲染期不可变快照；Asset Graph 负责可追溯的持久化引用关系。

### 依赖闭包

复用 OpenFilm `closure.mjs` 的解析范围，结合现有 `SceneResourceSnapshot`：
- film.html 直接引用。
- clip src 与媒体 source fragment。
- HTML 的 src/href/srcset、内联 style、script。
- CSS url()/@import。
- JS/JSON import map、相对引用和可识别模板路径。
- 字体、SVG、字幕 sidecar。
- 项目插件声明的持久化依赖。

无法静态解析的动态路径必须由页面/插件显式声明依赖；不能把整个目录都无条件复制进每个历史版本。

### 素材恢复与清理

- 文件移动/改名后先用 Asset ID，再用 SHA-256 校验候选，不凭相同文件名重新连接。
- 显示缺失素材被哪些当前影片/历史版本引用。
- 删除素材必须证明无活动项目或保留版本引用，且有明确用户确认。
- 仅删除可证明为无引用、可重建的缓存；历史对象的 GC 必须先计算所有 refs/reachable commits，再做 dry-run 和二次校验。
- 离线/缺失资源必须在 Project Health、Screening 和 Render 阶段可见。

### 验收

- 对一个包含嵌套 HTML/CSS/JS/font/LUT/sidecar 的影片计算闭包，文件集合与真实加载依赖一致。
- 同内容重复导入复用已有 Asset，不制造重复 ID。
- 移动资源后可通过 hash 安全重连。
- 历史版本依赖的旧文件不会因当前项目替换素材而被删除。
- 动态无法解析依赖显示 UNKNOWN/MISSING，不假报完整。

## 5.6 Plugin Host：本地插件与工作台扩展

### 定位

Capability Registry 是 AI 工具能力目录；Plugin Host 是插件生命周期/扩展 UI/服务的运行容器。两者要打通，但不能混为一张列表。

### Manifest 最小协议

```json
{
  "id": "video-director.color",
  "version": "1.0.0",
  "api_version": "1",
  "type": "workbench",
  "entrypoint": "frontend/index.js",
  "capabilities": [
    "film.grade.read",
    "film.grade.preview",
    "film.grade.apply"
  ],
  "permissions": {
    "project_read": true,
    "project_write": false,
    "network": false
  }
}
```

插件类型：
- Workbench：Edit / Screening / Color 等视图。
- Service：本地/可选外部服务适配。
- Asset Provider：新增素材读取来源。
- Workflow：导演工作流步骤或能力。

### Host 机制

1. 插件从内置目录发现，解析 Manifest。
2. 校验 ID、版本、API 版本、entrypoint、依赖和权限。
3. 支持启用/禁用；关闭插件不破坏已经存在的影片内容。
4. Workbench 通过现有 React Studio 的扩展槽和同一个 root/Portal 加载；不允许插件创建竞争的 FilmStore。
5. 插件读写必须经过统一 Film API / typed operation，服务端检查 revision 和权限。
6. 插件状态进入 Project History；临时 UI 状态不进入工程版本。
7. 第三方/本地自写插件默认不授予网络或任意文件系统权限；由用户显式启用。
8. 不建设插件商城、公共下载、账号、评分、分享和远程安装。

### 验收

- 插件可发现、启用、禁用、升级和恢复配置。
- API 不兼容时拒绝加载并给出可读原因。
- 禁用 Color 或 Screening 后，已有 FilmDocument/工程仍能打开、播放和导出；缺失插件专属效果必须明确提示。
- 插件不能写入其他项目、不能绕过 revision、不能越过项目根目录。
- 内置插件和外部本地扩展有相同的 manifest/能力契约。

## 6. 历史 FilmDocument 全量迁移专项

历史迁移作为 P0 基础能力，与 Project History/Asset Graph 一起交付，不能被 Edit/Color UI 工作挤掉。

### 6.1 迁移对象全量盘点

同时扫描：
1. 项目索引/数据库全部项目记录。
2. 实际项目存储目录中的项目。
3. 存在 `film.html` 的项目。
4. 只有 CompositionIR 的项目。
5. 数据库有记录但目录丢失的项目。
6. 磁盘目录存在但数据库没有记录的项目。
7. 旧版本目录、迁移备份和未完成迁移事务。

盘点必须只读，不能先迁移再统计。扫描结果以 project ID、规范路径的脱敏标识、源格式、film.html 状态、Composition revision/hash、资产引用数为主，不输出用户媒体内容、文案、绝对私人路径或密钥。

### 6.2 状态分类

`N_total = N_native + N_migrated + N_warning + N_blocked + N_invalid + N_missing_asset + N_unknown`

每个项目**恰好落入一个**终态，分类按检测顺序互斥判定：ALREADY_FILM > INVALID_SOURCE > BLOCKED > MISSING_ASSET > UNKNOWN > MIGRATED / MIGRATED_WITH_WARNINGS。即源本身无法解析或不可迁移时记为 INVALID_SOURCE / BLOCKED，不再同时计入 MISSING_ASSET；AST 与 UNKNOWN 同样不得与其他状态并存。缺失素材与冲突叠加时，取首次命中的更严重状态，并在该项目记录中列出全部附带问题。

- ALREADY_FILM：原生 FilmDocument。
- MIGRATED：迁移成功且无未处理语义警告。
- MIGRATED_WITH_WARNINGS：已迁移，明确列出 ARCHIVED_ONLY 项。
- BLOCKED：源/目标冲突或能力不支持，需要保留原项目并明确原因。
- INVALID_SOURCE：损坏/无法解析。
- MISSING_ASSET：依赖素材不存在。
- UNKNOWN：状态无法确定，不能作为完成。

UNKNOWN 必须为 0 才能宣称历史项目盘点覆盖完成。BLOCKED/INVALID/MISSING_ASSET 可以存在，但必须逐项目有可读原因和原始数据保护措施；它们不能冒充 MIGRATED。

### 6.3 兼容适配

- 先识别原始 Composition schema/version。
- 每个历史格式使用确定性 adapter，先规范化为当前 CompositionIR。
- 再复用现有 `build_film_from_composition()`，不得复制第二套转换器。
- 保留原始 Composition 字节快照和 SHA-256。
- 记录版本、选中 Variant、映射/归档/拒绝字段、目标 FilmDocument revision。
- 不得将 ARCHIVED_ONLY 说成已执行的影片功能。
- 已有 film.html 永远不可被批量迁移覆盖；已有损坏 film.html 也不能被当成“未初始化”。
- 对所有源版本使用 fixture 覆盖，包括 gap、unmatched、多 Variant、旧 transform 扩展、音频轨道、字幕、overlay、watermark、关键帧和未知嵌套字段。

### 6.4 批量迁移协调器

- 每个项目单独加锁、单独事务、单独状态文件；一个项目失败不能中止其他项目。
- 每项目执行预览、素材校验、source hash/revision 复核、初始化、回读、历史快照和验收。
- 支持断点续跑和幂等；重复运行不能重复插入片段、重建项目或覆盖现有 film.html。
- 迁移前后 Composition 原始数据字节不变。
- 在所有项目状态已登记前，不允许清理旧数据。
- 全量报告以脱敏汇总为主；原始用户项目/媒体仍留在用户电脑。

### 6.5 迁移完成门禁

必须同时满足：
- 项目索引与磁盘目录双向扫描完成。
- 每个项目恰好落入一个最终状态。
- UNKNOWN=0。
- 所有 MIGRATED / MIGRATED_WITH_WARNINGS 的 FilmDocument 可严格解析、可预览、资源闭包可验证。
- 所有迁移来源快照 SHA 一致。
- 所有 warning 有对应字段/语义边界。
- 旧 Composition 数据仍在，且未被旧写入链重新激活。
- 迁移完成后的 Project History 可恢复迁移后的工程版本。

这不是要求把所有历史字段强行转换成可执行语义；目标是零漏项、零静默丢失、零静默覆盖、零状态不明。

## 7. 依赖关系与实施批次

### 7.1 执行顺序

| 批次 | 内容 | 结果 | 依赖 |
|---|---|---|---|
| B0 | 当前 main 能力盘点、文件所有权、源代码 SHA 固定、统一数据契约 | 只读差距矩阵和 task cards | 无 |
| B1 | Asset Dependency Closure / Graph | 可复现的项目依赖集合和缺失资源报告 | 现有 Asset Catalog / Manifest / SceneResourceSnapshot |
| B2 | Project History Engine | 完整工程快照、版本图、恢复、格式升级 | B1 dependency closure |
| B3 | 历史项目盘点、schema adapters、批量迁移、全量验收 | 历史项目总账和每项目终态 | B1 + B2 + 当前迁移器 |
| B4 | Edit 增强 + Screening | 专业剪辑与 revision-bound 审看链 | FilmDocument/Runtime |
| B5 | Color Pipeline + Color Workbench | SDR Rec.709 Grade/LUT/Scopes/一致导出 | FilmDocument、资源闭包、Renderer |
| B6 | Plugin Host / Workbench API | 本地插件发现、启停和扩展 | 统一 API、React Studio host |
| B7 | 集成回归与个人 Windows/媒体验收 | 最终集成状态 | 上述各批次 |

B1 可以与 B4 的只读 Edit 差距盘点并行；B4 UI 实现可以先做不修改共享 FilmDocument schema 的独立组件。B2 必须等待 B1 的依赖闭包契约。B3 必须等待 B1/B2。B5 依赖共享 Render/Resource。B6 的 Manifest/Host 可以先做只读设计和测试，加载实际 Workbench 必须依赖统一扩展 API。

### 7.2 仓库现有 CI lane 映射

不新增长期分支体系，也不把 W1–W8 改成长期工作分支。每个独立任务使用现有 CI 可识别的短期 `work/wN-*` 分支：

| 实际任务 | 首选现有 lane | 原因 |
|---|---|---|
| Edit、FilmStore、时间线手势 | W2 | 时间线事务和浏览器交互 |
| Project History、Asset Graph、迁移、Render/Color 的后端资源语义 | W3 | 生命周期、素材、渲染和 QC |
| Screening / Studio UI / Inspector | W2；涉及共享 shell 时由 W7 集成 | 浏览器交互和单一 Studio root |
| Plugin API / Workflow host 与 CI 变更 | W6；共享壳接入由 W7 | 执行治理和壳集成 |
| 只读盘点/测试准备 | 不为此自动新建分支 | 不修改共享文件时先做 GitHub 只读工作 |

一个任务只使用一个主 owner branch。只有文件所有权完全不重叠、依赖已满足且 CI lane 可验证时才并行开多个任务分支。不得为了“六个方向”机械建立六条分支。

### 7.3 每个任务卡必填

`TASK_ID`、`BASE_SHA`、`TASK_BRANCH`、`OWNER`、`OWNED_FILES`、`NO_TOUCH`、`SHARED_CONTRACTS`、`DEPENDENCIES`、`FOCUSED_TESTS`、`LOCAL_ACCEPTANCE`、`FINAL_CANDIDATE_SHA`、`CI_RUN_IDS`、`UNRESOLVED_ITEMS`、`NEXT_ACTION`。

一个文件一个活动写入者。共享接口/Schema 必须由一个 owner 先完成并合入，其他任务再基于新 main SHA 接入。

## 8. 质量门禁与交付标准

状态只允许 `PASS / FAIL / MISSING / UNKNOWN / BLOCKED / NOT_APPLICABLE`。

| 领域 | 最低验收证据 |
|---|---|
| Edit | 真实 Chromium 操作、exact FilmDocument revision、事务数量、undo/redo、Look/MP4 边界 |
| Screening | frame/clip/revision 对应、标注持久化、A/B 比较正确、AI 提案不提前写盘 |
| Color | grade schema、LUT hash、色彩空间、Preview 与导出采样帧差异报告、undo/redo |
| History | 全依赖快照、Git fsck/对象完整性、media hash、restore 后逐文件比较、Windows 路径/中断恢复 |
| Asset Graph | 引用闭包、重复素材、移动重连、缺失资源、GC dry-run 安全性 |
| Plugins | Manifest schema、API compatibility、权限隔离、启停、禁用后项目可读/可导出 |
| Migration | 项目总账、状态互斥、source hash、目标 revision、重复执行幂等、旧项目完整回读 |

所有 hosted PASS 绑定完整 40 位 SHA 和 Run ID。涉及 Windows、真实素材、FFmpeg、Chromium/Edge、文件锁和本地历史数据时，Linux CI 不能替代本机验收；未跑本机验收必须标记 MISSING，不得升级为 PASS。

## 9. 明确不做

除非维护者另外明确授权，本方案不增加：
- 多人实时协作、CRDT、账号/云端同步。
- 工程公共分享、社区/素材商城、插件商城。
- SaaS/商业多租户、商业授权管理。
- 独立的第二条时间线或第二套渲染权威。
- 新的付费模型/第三方 API 依赖。
- 与六个目标无关的生成、导演、检索或审核功能。
- 为了漂亮仪表盘而增加无实际验收用途的数据采集。

## 10. 最终完成定义

不是六个按钮都能打开，而是：

1. AI Director 可以继续自动导演和生成。
2. 人可以用 Edit 做精确剪辑。
3. 人可以用 Screening 逐帧审看、标注并把证据交给 AI。
4. 人可以用 Color 做专业调色，且预览和成片一致。
5. 任意已保存 Project History 版本都能恢复完整工程和媒体依赖。
6. Asset Graph 能准确说明项目使用了什么、资源在哪里、哪些历史版本仍依赖它。
7. Plugin Host 能扩展工作台，但插件不能破坏统一工程事实源。
8. 全部旧项目均有明确迁移终态，无遗漏、无静默丢失、无静默覆盖、无 UNKNOWN。

---

## 11. 参考源固定记录

### Video Director

- Main：`606e0609dcaef9be5a7ff947cc8d9561cbc0292a`
- 目标架构现状：`docs/openfilm-gap-and-target-architecture.md`
- FilmDocument 重构现状：`docs/openfilm-film-editor-refactor.md`
- 迁移审计：`docs/composition-ir-migration-field-audit.md`
- 历史 gap/unmatched 保真审计：`docs/film-document-migration-fidelity-audit-20261208.md`

### OpenFilm

- Main：`0055095baa10c9492d688dceb0f36aeb285e0b1d`
- Cut Plugin：`plugins/cut/`
- Film Protocol：`plugins/film/SPEC.md`
- Project History：`packages/openfilm/studio/server/history.mjs`、`history-store.mjs`、`history-migrate.mjs`
- Dependency Closure：`plugins/film/server/closure.mjs`
- Color：`plugins/cut/src/components/inspector-color.tsx`、`plugins/cut/src/lib/clip-color.ts`、`plugins/cut/src/lib/color-files.ts`

参考仓库链接：
- https://github.com/openfilm/openfilm/tree/0055095baa10c9492d688dceb0f36aeb285e0b1d/plugins/cut
- https://github.com/openfilm/openfilm/tree/0055095baa10c9492d688dceb0f36aeb285e0b1d/packages/openfilm/studio/server
- https://github.com/openfilm/openfilm/blob/0055095baa10c9492d688dceb0f36aeb285e0b1d/plugins/film/server/closure.mjs
- https://github.com/openfilm/openfilm/blob/0055095baa10c9492d688dceb0f36aeb285e0b1d/plugins/film/SPEC.md
