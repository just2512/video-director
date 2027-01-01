# Video Director Agent Memory

> 本目录仅属于 `just2512/video-director`。它不是跨项目知识库，也不向其他仓库提供共享记忆或共享技能。

## 边界

- 只记录 Video Director 自身的约束、架构事实、决策、经验和证据索引。
- 不导入、不引用、不同步其他仓库的项目记忆、执行技能、任务状态或验收结果。
- 本仓库的执行技能独立存放在 `.claude/skills/`；本目录不依赖外部共享技能仓库。
- 现有权威文件优先于本记忆：`AGENTS.md`、`CLAUDE.md`、能力增强 contract、实施 plan、parallel execution protocol 和 local runbook。
- 记忆是辅助索引，不得覆盖代码、权威合同或 GitHub 当前状态。

## 可信度状态

- `VERIFIED`：该条所述内容由列明来源直接支持。必须说明验证对象；文档条款得到验证，不代表运行时实现已验证。
- `INFERRED`：从代码或证据推导，尚未直接验证。
- `UNKNOWN`：缺少足够证据。
- `STALE`：原结论曾成立，但其基线、代码或环境已变化。保留旧内容和失效原因。

禁止将测试配置、计划描述、PR 文案或模型推断直接升级为运行时 `VERIFIED`。

## 更新规则

1. 新信息先进入 `pending/`，附来源、时间、适用范围和候选状态。
2. 只有核对来源和适用范围后，才能进入正式记忆。
3. 新证据与旧记忆冲突时，将旧条目标记为 `STALE`，保留历史和失效原因，不静默覆盖。
4. 不自动删除核心约束、决策历史或证据记录。
5. 证据原件保留在 GitHub PR、Actions、测试报告或本地受控位置；本目录只保存可定位的摘要和引用，不复制日志、私人媒体、密钥或用户数据。
6. 每次记录代码/测试结论，必须绑定完整 40 位 commit SHA；CI 还必须记录 Run ID。Blob SHA 不得冒充 commit SHA。

## 文件索引

- [index.md](index.md)：入口与当前记忆状态。
- [project/constraints.md](project/constraints.md)：项目不可违反的边界。
- [project/architecture.md](project/architecture.md)：权威文档描述的目标架构；不代表所有能力已实装。
- [project/decisions.md](project/decisions.md)：有来源的架构与执行决策。
- [evidence/index.md](evidence/index.md)：证据登记规则和空白模板。
- [pending/index.md](pending/index.md)：尚未核验的记忆候选。
- [stale/index.md](stale/index.md)：失效记忆登记。
