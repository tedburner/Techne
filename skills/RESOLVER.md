# Skills Resolver — 路由、消歧与串联指南

本文件为 `techne` 仓库（插件包名 `my-skills`）12 个技能的统一路由与消歧索引，由 `scripts/validate_skills.py` 校验覆盖一致性。新增、更名或调整技能边界时须同步更新本表。

---

## 快速路由表

| 技能 | 命令 | 典型触发场景 | 明确排除（Not for） |
|---|---|---|---|
| `autopilot` | `/autopilot` | 按目标持续推进到验收通过、限轮优化、恢复已暂停的自主运行 | 未要求自主迭代的单次修复、只查进度、仅派活或仅提交 |
| `shipyard` | `/shipyard` | 独立方案落盘、HLD/LLD 设计、工单拆解、就绪任务查询、检查点恢复与归档 | 沿用现有 OpenSpec 变更、口头讨论或无需文档的小改动 |
| `maestro` | `/maestro` | 跨平台调用多模型独立出方案/挑刺/审改动/对抗跑证、多阶段派活与隔离工作区恢复，或派给外部 CLI 实现并验收 | 极小改动可直接完成，或用户要求当前助手亲自编写 |
| `minesweeper` | `/minesweeper` | 上线前只读排雷、变更风险评估、专项审查、已有告警分诊与历史复核 | 单个已发生故障调试、过期注释清理、直接改代码 |
| `janitor` | `/janitor` | 开发/重构后跨目录盘点与扫尾、清残留/过期注释/死代码、同步文档与规则、整理记忆 | 常规功能开发调试、纯文稿润色、磁盘清理 |
| `git-commit` | `/git-commit` | 提交代码、提交推送、一次采集分支与脱敏风险、兼容旧称 git-commit-jira、按 Gitmoji/Jira/仓库规范拟稿、按授权提交、推送或自动合并本地分支和 PR/MR | 只读历史/差异查询、单纯解决合并冲突 |
| `repo-architecture-flow` | `/repo-architecture-flow` | 扫描真实代码仓库，生成工程/手绘风架构图与对比图（SVG + Draw.io） | 纯文章/清单类信息图（无代码仓库证据） |
| `tech-graph` | `/tech-graph` | 将技术文章、工具清单、选型资料绘制成信息图（SVG + PNG） | 从代码仓库提取真实架构拓扑 |
| `article-translate` | `/article-translate` | 技术文章、文档、论文、博客、Newsletter 的三步精译、长文续译或译文润色 | 单个词义查询或语法答疑 |
| `s3-upload` | `/s3-upload` | 预览并上传博客图片/附件到 COS/OSS/S3/R2、生成 Markdown 链接、删单对象 | 仅编辑本地文章或移除本地引用（不操作云端） |
| `session-ref` | `/session-ref` | 按标题搜索/回源引用 Antigravity、Claude Code、Codex、Qoder、WorkBuddy、Kiro、Grok、ZCode、OpenCode、DeepSeek Harness、Trae、Cursor 的本地历史会话，以 `agent:标题` 展示；支持技能入口与三端 Hook 解析 `@agent:标题`，支持歧义提示、历史索引脱敏、一次性迁移、空文件保护和跨项目时间线对比 | 修改/删除任意客户端会话、抓取 ChatGPT/Work 云端会话、把摘要当逐字原文 |
| `token-usage` | `/token-usage` | 汇总本机各 AI 客户端 token 用量，按客户端/模型/会话/项目/日期输出报表与本地看板，技能使用频率、文件读取、关联用量、定价覆盖率、按轮次刷新与 ACP 去重 | 恢复/引用历史会话正文（用 session-ref）、实时逐 token 监控、云端计费账单 |

---

## 高频冲突消歧

| 容易混淆的组合 | 决策准则 |
|---|---|
| `/autopilot` vs `/shipyard` / `/maestro` | 持续推进目标并根据验证结果决定下一轮用 Autopilot。设计和工单状态归 Shipyard，明确要求外部协作时用 Maestro。仅需单次 Git 操作直接用 Git Commit。 |
| `/minesweeper` vs `/janitor` | **评估能否交付（只读排雷、给风险分级与反证）**用 `/minesweeper`；**开发完成后清理残留、同步过期文档与规则（可授权写入）**用 `/janitor`。 |
| `/minesweeper` vs `/maestro`（`review` / `challenge`） | 由当前模型单兵做只读交付排雷用 `/minesweeper`；需要**外部模型独立视角**或**多模型并行跑证挑刺**用 `/maestro`。 |
| `/shipyard` vs `/maestro`（`plan` / `check`） | 需要把方案落盘为 `design.md` / `hld.md` / `tasks.md` 并跨会话跟踪用 `/shipyard`；需要让外部模型独立构思或对已有方案挑刺用 `/maestro`。两者常串联使用。 |
| `/repo-architecture-flow` vs `/tech-graph` | 证据来自**真实代码库**（模块、调用链、数据流）且需要可编辑 Draw.io 用 `/repo-architecture-flow`；素材来自**文章/清单/选型笔记**做知识卡片/信息图用 `/tech-graph`。 |
| `/janitor` vs `/git-commit` | 先用 `/janitor` 清代码残留、对文档和规则；确认工作树干净可控后，再用 `/git-commit` 拟稿、核查敏感风险并提交。 |
| `/session-ref` vs `/maestro` | 需要找回**本机历史会话的结论或出处**（跨客户端标题搜索、回源读取、`@agent:标题` 引用）用 `/session-ref`；需要**调用外部模型实时会诊或派活**用 `/maestro`。两者可串联：先 `/session-ref` 取回旧结论，再交 `/maestro` 挑刺。 |
| `/token-usage` vs `/session-ref` | 要**统计用量、看技能触发频率或客户端/模型/对话花了多少 token** 用 `/token-usage`；要**找回历史会话内容与出处**（标题搜索、回源引用）用 `/session-ref`。 |

---

## 典型研发交付串联链路

1. **中大型需求完整闭环**：`/shipyard`（设计落盘与拆单）→ `/maestro`（按需多模型方案挑刺或派活实现）→ `/minesweeper`（只读交付排雷）→ `/janitor`（收尾清理与文档同步）→ `/git-commit`（逐项核对提交、推送和合并授权，复用明确预授权）。
2. **已有改动快速把关**：`/minesweeper`（快速排雷）→ `/janitor`（清理残留）→ `/git-commit`（提交）。
3. **技术写作与发布**：`/article-translate`（精译/润色）+ `/tech-graph` 或 `/repo-architecture-flow`（配图）→ `/s3-upload`（上传图床生成链接）。
4. **限轮自主推进**：`/autopilot` → 读取现有 Shipyard 就绪项或独立目标 → 当前 Agent 实施或按授权调用 Maestro → 复验并更新检查点 → 按授权调用 Git Commit。
