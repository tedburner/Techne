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
| **Autopilot 入口** | `/autopilot` | `$autopilot` | 在请求里点名 `autopilot` | 读取已安装的 `autopilot/SKILL.md`，按当前会话能力执行 |
| **本地脚本执行** | `Bash` | Shell 工具 | `run_command` | 按各技能“降级兜底”手工核查 |

### Autopilot 跨客户端恢复

三端使用同一份技能正文和本地检查点，不依赖专属调度字段、Hook、子代理或后台服务。切换客户端时打开同一工作树，提供运行编号，先核实状态与当前授权。没有共享工作树时依据原工单和验收证据人工恢复。按需同时安装 `shipyard`、`maestro`、`git-commit`，使用各自的技能目录解析脚本。

## 安装器与路径

终端入口 `install.sh` 和 `install.ps1` 检测 Python 3.9+ 后，将参数传给 `scripts/installer.py` 并返回它的退出码。两个卸载入口追加 `--uninstall`。安装器复制技能目录，通过 `scripts/harness.py` 复用 Session Ref 的客户端路径和 Hook 定义。检测只看本地命令与配置目录，未检测到时可手动指定客户端。

| 目标 | 可覆盖的配置目录 | Rules 的写入范围 |
|---|---|---|
| `claude` | `CLAUDE_CONFIG_DIR` | `rules/<规则名>.md` |
| `codex` | `CODEX_HOME`（技能仍在 `~/.agents/skills/`） | `AGENTS.md` 中的 `my-skills:rule` 标记块 |
| `antigravity` | `ANTIGRAVITY_CONFIG_DIR`，其次为 `GEMINI_HOME/config` | `rules/<规则名>.md` |

Codex CLI、桌面端 Codex 模式和 IDE 扩展共用一个安装目标。只需给 `codex` 配置一次。共用目录不代表所有界面都已信任或触发 Hook。

安装器用 `~/.techne/manifest.json` 核对所有权。预览不创建目录。更新和卸载按记录选择范围，路径变化、同名未托管项目、本地修改或损坏的配置会阻止整批写入。写入时逐文件原子替换，发生异常时尝试回滚。若进程被强制终止，先确认没有安装进程，再检查 `~/.techne/manifest.lock` 和实际文件。

Agent 使用 `--json` 读取 `actions`。退出码 0 表示命令完成，`--status` 仍需检查是否有 `modified`。退出码 1 表示冲突或写入失败，2 表示参数、确认或输入错误。预览和状态输出不包含现有配置正文。

### 技能路由规则改名

`--rules skill-routing` 和旧参数 `--rules my-skills-routing` 选择同一条规则。安装或更新时，已托管的旧规则在预览里显示为 `migrate`，并列出 `previous_item` 和 `previous_path`。Claude Code 和 Antigravity 将旧文件替换为 `skill-routing.md`。Codex 在原位置替换规则块，保留 `my-skills:rule:` 前缀及块外内容。新记录与其他写入一起提交或回滚。`--status` 显示实际安装名，`--uninstall` 按当前记录直接移除，无需先迁移。

## 发布包校验

发布者使用 `python -B scripts/package_skills.py` 生成 ZIP，另行提供版本号和可信的 SHA-256。使用者可从可信仓库运行以下入口，把占位符替换成发布者提供的值。

```sh
python -B scripts/install_release.py --version "<版本号>" --sha256 "<64位校验值>" --archive "<本地ZIP路径或HTTPS地址>" --harness codex --skills session-ref --dry-run
```

省略 `--archive` 时按 `v<版本号>/my-skills-<版本号>.zip` 从 Techne 的 GitHub Releases 下载，前提是该版本已发布对应附件。下载与解压上限各为 64 MiB。先校验完整 ZIP 和包内 `VERSION`，再调用包内安装器。预览同样要读取并临时解压发布包，但不会写入客户端配置。确认后将 `--dry-run` 改为 `--yes`。脚本不会自动发布版本。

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
