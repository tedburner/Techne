# Cross-Client Harness Adapter Guide

本仓库面向 **Claude Code**、**Codex**、**Antigravity** 等多客户端设计。当某个技能提到“交互式选项确认”“子代理”“步骤列表”或“规则目录”时，按本表映射到当前客户端能力；若当前环境缺失对应能力，则使用最后一列的通用兜底方式。

## 能力映射表

| 能力 | Claude Code | Codex | Antigravity | 通用兜底 |
|---|---|---|---|---|
| **用户级 Skills 目录** | `~/.claude/skills/`（不扫描 `.agents/`） | `~/.agents/skills/`（项目级 `.agents/skills/`；`~/.codex/` 存配置与子智能体） | `~/.gemini/config/skills/`（优先）或 `~/.agents/skills/`（项目级 `.agents/skills/`） | Claude 用 `~/.claude/skills/`；Codex / Antigravity 用 `~/.agents/skills/` |
| **用户级 Rules 目录** | `~/.claude/rules/*.md` | `~/.codex/AGENTS.md`（标记块） | `~/.gemini/config/rules/*.md` | 写入全局自定义指令 |
| **Plugin 清单** | `.claude-plugin/marketplace.json` | `.agents/plugins/marketplace.json` + `.codex-plugin/plugin.json` | 根目录 `plugin.json` | 手动复制 `skills/<name>` |
| **交互式选项确认** | `AskUserQuestion` | `request_user_input` | `ask_question` | 正文列出清晰编号选项供回复 |
| **子代理委派** | `Agent` | `spawn_agent` | `invoke_subagent`（`self` / `research`） | 串行执行或调用 `/maestro` |
| **进度步骤清单** | Todo 工具 | Plan / Checklist | `update_steps` | 在回复中维护简短阶段列表 |
| **本地脚本执行** | `Bash` | Shell 工具 | `run_command` | 按各技能“降级兜底”手工核查 |

## 生命周期 Hook 差异

三端都有命令型 Hook，但**配置位置、事件名和注入 JSON 不同**；可共用同一个脚本，按客户端参数切换输入/输出方言，不需要维护多份逻辑。

| 能力 | Claude Code | Codex | Antigravity | 通用兜底 |
|---|---|---|---|---|
| 配置位置 | `~/.claude/settings.json` 的 `hooks`（插件为 `hooks/hooks.json`） | `~/.codex/hooks.json`、`config.toml` 的 `[hooks]` 或插件 `hooks/hooks.json` | `~/.gemini/config/hooks.json`、工作区 `.agents/hooks.json` 或插件根 `hooks.json` | 不安装 Hook，由技能流程显式执行 |
| 结构 | 事件 → matcher 组 → `hooks[]` | 同 Claude Code | 命名钩子组 → 事件 → 扁平 handler 数组（工具事件才分组） | — |
| 启动时事件 | `SessionStart` | `SessionStart` | `SessionStart` | 首次调用脚本时懒初始化 |
| 提交/调用前事件 | `UserPromptSubmit`（stdin `prompt`） | `UserPromptSubmit`（stdin `prompt`） | `PreInvocation`（stdin `lastUserInput`，每次模型调用都会触发） | 解析用户消息里的引用后手动执行脚本 |
| 注入上下文 | `hookSpecificOutput.additionalContext` | 同 Claude Code | `injectSteps[].ephemeralMessage` | 读取后自行纳入回答 |
| 生效前提 | 配置即生效 | 需在 `/hooks` 审核并信任（按命令哈希） | 插件安装或全局配置加载 | — |
| 重复触发处理 | 每次提交一次 | 每次提交一次 | 需按 `conversationId` + 提示哈希去重 | — |

## Codex 特别说明

- Codex 会忽略 `SKILL.md` frontmatter 中的 `disable-model-invocation: true`。凡声明该字段的技能，必须在 `agents/openai.yaml` 中同步配置 `policy.allow_implicit_invocation: false`（由 `scripts/validate_skills.py` 强制检查）。
- `agents/openai.yaml` 中的 `interface.default_prompt` 须包含 `$<技能名>`，以便在 Codex 中显式触发。
