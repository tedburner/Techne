# 来源适配矩阵

`session-ref` 只读取当前用户目录下的本地会话文件。路径以 `~`（用户主目录）表示；Windows 下即 `%USERPROFILE%`，macOS/Linux 为 `$HOME`。所有来源均支持用环境变量覆盖根目录，便于测试或迁移。

| 来源 key | 客户端范围 | 主要路径 | 解析格式 | 已知限制 |
|---|---|---|---|---|
| `antigravity-app` | Antigravity 桌面端 | `~/.gemini/antigravity/conversation_summaries.db`、`~/.gemini/antigravity/conversations/<id>.db` | 摘要表 + FTS5 `user_body`/`agent_body`；无 FTS 正文时读会话库 `steps` 的 protobuf（仅稳定提取用户输入） | 助手正文仅 FTS 覆盖的会话可得；其余提供标题/用户输入/预览；不写回 |
| `antigravity-cli` | Antigravity CLI（`agy`） | `~/.gemini/antigravity-cli/…` | 同上 | 同上 |
| `claude-code` | Claude Code CLI / IDE 扩展 | `~/.claude/projects/<slug>/<session>.jsonl` | JSONL：`type=user/assistant`，`message.content` 文本块；过滤 `isSidechain` | 无标题时取首条用户消息；不包含 claude.ai 网页版 |
| `codex` | Codex CLI / IDE / 桌面端 Codex 视图 | `~/.codex/sessions/**/rollout-*.jsonl`、`~/.codex/archived_sessions/**`、`~/.codex/session_index.jsonl` | JSONL：`session_meta` + `response_item` 中 `payload.type=message` | 过滤 `user` 角色注入的 AGENTS.md/环境上下文；归档默认隐藏 |
| `qoder` | Qoder / Qoder CN | `~/.qoder/projects/<slug>/<id>.jsonl`、`~/.qoder-cn/projects/…` | 与 Claude Code 同形的 JSONL；仅取 `origin.kind=human` 的用户消息 | 忽略 attachment、sidechain、工具注入 |
| `workbuddy` | WorkBuddy | `~/.workbuddy/projects/<project>/<session>.jsonl` | JSONL：`type=message` 的 `content` 块 + `ai-title` 记录 | 用户消息剥离 `system-reminder`，优先取 `<user_query>` |
| `kiro` | Kiro IDE / CLI | `~/.kiro/sessions/*.json` + `sessions.json`；IDE 目录见下 | `history[].message`（content 为字符串或文本块数组） | 未绑定工作区的会话项目为“未标注” |
| `grok` | Grok Build / Grok Bot | `~/.grok/agent-host-daemon/sessions/<id>/{session.sqlite,meta.json}` | SQLite `cursorDiskKV` 的 `agentKv:blob:*` JSON（role/content）；meta 提供标题与归档 | 只取 user/assistant 消息；系统提示与工具噪声跳过 |
| `zcode` | ZCode | `~/.zcode/cli/db/db.sqlite` | SQLite：`session` + `message` + `part`（`part.data.type=text`） | 带 WAL 时复制快照再读；子代理默认不在搜索里 |
| `opencode` | OpenCode | `~/.local/share/opencode/opencode.db` | SQLite：新版 `session_v2` + `session_message` + `session_part`（助手文本合并 `content` 文本块与 `type=text` 分片）；兼容旧版 `session` + `message` + `part` | 带 WAL 时复制快照再读；`session_v2` 与旧表按会话 id 去重，新版优先；子代理默认不在搜索里 |
| `deepseek-harness` | DeepSeek Harness | `~/.dsh/sessions/<项目>/<会话>/session.v*.jsonl`（或 `.jsonl.zstd`） | 追加式事件日志：`session` 头 + `user/message` + `assistant/message`（仅取 text 块）+ `session/title`（末条为准） | `.zstd` 依赖 Python 3.14+、`zstandard` 或 `zstd` 命令，缺失时报 warning；过滤 `Current runtime context` 与 `system-reminder` 注入；子代理默认不搜索 |
| `trae` | Trae IDE（摘要）/ Trae CLI | `~/.trae-cn/memory/projects/<slug>/<日期>/session_memory_<sid>.jsonl`；`~/.trae/cli/state_5.sqlite` 的 `threads` + `rollout_path` | IDE：把每日 memory 摘要聚合为 `kind=digest` 会话；CLI：按 rollout JSONL 解析 | IDE 主会话库 `ModularData/ai-agent/database.db` 为加密格式，不解析；仅摘要时不能当逐字原文 |
| `cursor` | Cursor Agent | `~/.cursor/projects/<project>/agent-transcripts/<sid>/<sid>.jsonl` | JSONL：`{role, message.content}` | 仅发现本地已有 transcript 的会话；项目路径从目录名回推 |

## 平台路径补充

- **Kiro IDE**：Windows `%APPDATA%\Kiro\User\globalStorage\kiro.kiroagent\sessions`；macOS `~/Library/Application Support/Kiro/User/globalStorage/kiro.kiroagent/sessions`；Linux `~/.config/Kiro/User/globalStorage/kiro.kiroagent/sessions`。
- **Grok** 额外候选：应用数据目录下的 `Grok` / `Grok Bot` 中 `agent-host-daemon/sessions`。
- **Trae** 额外候选：`~/.trae/memory/projects` 与各平台应用数据目录 `Trae CN` / `Trae` 下的 `memory/projects`。加密库位置通常为 `<应用数据>/Trae CN/ModularData/ai-agent/database.db`（Windows 为 `%APPDATA%`，macOS 为 `~/Library/Application Support`，Linux 为 `~/.config`）。
- **WorkBuddy / Qoder / ZCode / Cursor / OpenCode / DeepSeek Harness**：均优先读取用户主目录下的点目录（OpenCode 为 `~/.local/share/opencode`；DeepSeek Harness 为 `~/.dsh`），Windows 与 macOS 路径规则一致（`~` 展开即可）。OpenCode 另识别 `XDG_DATA_HOME`（其下 `opencode/opencode.db`）。

## 环境变量覆盖

| 变量 | 覆盖范围 |
|---|---|
| `TECHNE_HOME` | Techne 技能数据根（默认 `~/.techne`），session-ref 用其下 `session-ref/` |
| `SESSION_REF_HOME` | 索引目录（默认 `$TECHNE_HOME/session-ref`，即 `~/.techne/session-ref`） |
| `SESSION_REF_HOME_DIR` | 模拟用户主目录（仅测试用） |
| `GEMINI_HOME` | Antigravity 的 `.gemini` 根目录 |
| `CLAUDE_CONFIG_DIR` | Claude Code 配置根目录（读取其下 `projects`） |
| `CODEX_HOME` | Codex 根目录（读取 `sessions`、`archived_sessions`、`session_index.jsonl`） |
| `QODER_HOME` | Qoder 根目录（读取其下 `projects`） |
| `WORKBUDDY_HOME` | WorkBuddy 根目录（读取其下 `projects`） |
| `KIRO_HOME` | Kiro 根目录（读取其下 `sessions`） |
| `GROK_HOME` | Grok 根目录（读取 `agent-host-daemon/sessions`） |
| `ZCODE_HOME` | ZCode 根目录（读取 `cli/db/db.sqlite`） |
| `OPENCODE_HOME` | OpenCode 数据根目录（读取其下 `opencode.db`；未设置时用 `XDG_DATA_HOME/opencode` 或 `~/.local/share/opencode`） |
| `DSH_HOME` | DeepSeek Harness 根目录（读取其下 `sessions/`） |
| `TRAE_HOME` / `TRAE_CN_HOME` | Trae CLI 与 Trae CN（含 memory）根目录 |
| `CURSOR_HOME` | Cursor 根目录（读取其下 `projects`） |

## 通用解析约定

- **用户文本清洗**：剥离 `system-reminder`、`environment_context`、`user_info`、`timestamp` 等包裹标签；存在 `<user_query>` 时只取其内容；跳过 AGENTS.md、权限说明等上下文注入。
- **消息角色**：`user`、`assistant`，以及 Trae memory 聚合出的 `digest`（仅摘要）。
- **指纹**：基础文件状态包含大小和修改时间。Codex 结合当前会话标题和归档位置，Kiro 结合清单中该会话的元数据，DeepSeek Harness 结合本次选中的日志文件名，Grok 结合 WAL 与元数据。ZCode/OpenCode 结合会话元数据、消息数和更新时间。Antigravity 结合摘要、归档标记、会话库文件状态与 FTS 正文指纹。摘要库或 WAL 变化时重新核对各会话正文，未变化的会话沿用索引。
- **回源选择**：Claude Code 和 Qoder 在同 ID 的多个文件中按同步时的规则选最新副本。DeepSeek Harness 优先检查原目录的最新日志版本，跨目录查找时隔离其他损坏的日志。
- **WAL 处理**：主库与活跃 WAL 复制到临时目录并校验复制前后的文件状态。SHM 由 SQLite 在临时目录重建，复制异常时保留已有索引。Antigravity 同一次扫描复用一个摘要快照，每批最多查询 100 条会话的 FTS 正文。
- **编码与容错**：管道使用 UTF-8。0 字节或无有效消息的合法空会话文件静默跳过，不视为损坏；独立会话文件损坏或读取失败时保留旧索引并报告，不删除同来源未见项。整库表结构不兼容时回滚该来源，其他来源继续。

## 未纳入的来源

- ChatGPT / Work 云端会话：无本地正文与官方历史读取接口，需要手动导出，本技能不处理。
- Trae IDE 加密会话库：不逆向、不猜密钥，仅用 memory 摘要与 CLI 会话。
- Claude 桌面版 / claude.ai 网页版：会话不在本地上述路径中。
