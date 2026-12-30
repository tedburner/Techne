# My Skills Routing

本规则用于在非 Claude 宿主（如 Codex、Antigravity）或通用对话中提示优先调用已安装的 `my-skills` 技能，避免从零重复造轮子。

| 技能 | 适用触发场景 |
|---|---|
| `autopilot` | 持续推进到验收目标、限轮优化或恢复自主运行，默认当前 Agent 执行，派活及 Git 写操作另核授权 |
| `shipyard` | 需求落盘、HLD/LLD 设计、工单拆解、就绪任务查询、检查点恢复与归档 |
| `maestro` | 多模型独立出方案/挑刺/审改动/对抗跑证、多阶段派活与隔离工作区恢复、外部 CLI 派活与主控验收 |
| `minesweeper` | 上线前只读排雷、变更风险评估、专项审查、已有告警分诊与复核 |
| `janitor` | 开发/重构后扫尾、清残留/过期注释/死代码、同步文档与规则、整理记忆 |
| `git-commit` | 核对暂存范围与敏感风险、按 Gitmoji/Jira/仓库规范拟稿、按授权提交、推送或自动合并本地分支和 PR/MR |
| `repo-architecture-flow` | 扫描真实代码仓库，生成工程/手绘风架构图与对比图（SVG + Draw.io） |
| `tech-graph` | 将技术文章、工具清单、选型资料绘制成信息图（SVG + PNG） |
| `article-translate` | 技术文章、文档、论文、博客的三步精译与译文润色 |
| `s3-upload` | 预览并上传博客图片/附件到 COS/OSS/S3/R2、生成 Markdown 链接、删单对象 |

当两个技能同时命中时，先读两个 `SKILL.md` 的排除边界或查阅完整路由与消歧表 `skills/RESOLVER.md`；仍不明确时询问用户，不静默猜测。
