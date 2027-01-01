# 客户端来源与字段

`token-usage` 只读取当前用户目录下的本地文件；路径以 `~` 表示用户主目录（Windows 为 `%USERPROFILE%`）。每个来源都支持用环境变量覆盖根目录，便于测试或迁移。格式属于各客户端内部实现，升级后可能变化；解析失败的来源保留其他数据并在 `sync` 的 `errors` 中报告，不猜测字段。

## 已接入客户端

| client key | 默认数据源与覆盖变量 | 读取位置与关键字段 | 去重键 | 备注 |
|---|---|---|---|---|
| `claude-code` | `~/.claude`；`CLAUDE_CONFIG_DIR` | `projects/**/*.jsonl` 中 `type=assistant` 的 `message.usage`（`input_tokens`、`cache_creation_input_tokens`、`cache_read_input_tokens`、`output_tokens`、`output_tokens_details.thinking_tokens`）与 `message.model` | `message.id`，同 id 取最后一条（流式快照覆盖） | `isSidechain=true` 记为 `subagent`；输入不含缓存 |
| `qoder` / `qoder-cn` | `~/.qoder` / `~/.qoder-cn`；`QODER_HOME` / `QODER_CN_HOME` | 与 Claude Code 同构的 `projects/**/*.jsonl` | `message.id` | 实测本机 Qoder CN 4,432 条 usage 全部为 0（本地模型/免费额度），因此不产生记录；有非零值时按同规则入库 |
| `codex` | `~/.codex`；`CODEX_HOME` | `sessions/**/rollout-*.jsonl` 与 `archived_sessions/**`：`token_usage_record`（主源，含 `response_id`、`thread_id`、`model`、`usage`）；`event_msg.raw_response_completed`（补 `codex-auto-review` 守护调用）；仅当文件没有前两者时回退到 `event_msg.token_count.info.last_token_usage` | `response_id` | 输入含缓存：`input_tokens` 包含 `cached_input_tokens`；`reasoning_output_tokens` 是 `output_tokens` 的子集 |
| `antigravity-cli` / `antigravity-app` | `~/.gemini/antigravity-cli` / `~/.gemini/antigravity`；`GEMINI_HOME`、`ANTIGRAVITY_CLI_HOME`、`ANTIGRAVITY_APP_HOME` | `brain/<会话 id>/.system_generated/logs/transcript_full.jsonl`（无则 `transcript.jsonl`）中的 `PLANNER_RESPONSE`：`created_at`、`model`、`input_tokens`、`cache_read_tokens`、`output_tokens`、`response_id`；按会话 ID 读取 `conversation_summaries.db` 中的标题、唯一工作区与父子关系，缺标题时依次用注释文件、标注为子代理的祖先标题。元数据改变会刷新对应会话 | `response_id`（缺失时 `step-<step_index>-<created_at>`） | 输入不含缓存；`conversations/*.db` 的 protobuf 与 `chunks/` 不读取（前者无 usage，后者是片段）；旧会话可能只有 `transcript.jsonl` |
| `workbuddy` / `workbuddy-ai` | `~/.workbuddy` / `~/.workbuddy-ai`（国际版）；`WORKBUDDY_HOME` / `WORKBUDDY_AI_HOME` | `projects/**/*.jsonl` 中 `providerData.usage`：`inputTokens`、`inputTokensDetails[].cached_tokens`、`outputTokens`、`outputTokensDetails[].reasoning_tokens`、`totalTokens`；模型取 `providerData.model`，项目取 `cwd`，优先 `ai-title`，回退到清洗过的 `message/role=user` 或旧格式用户消息 | `providerData.messageId` | 输入含缓存；`providerData.agent` 为 `cli`/`main` 记 `main`，其余（如 `general-purpose`）记 `subagent`；`context-usage` 类型记录与 `workbuddy.db` 的 `session_usage` 是上下文/配额，不是用量，不读取；国际版目录本机未安装，按社区文档实现，装后需实测校准 |
| `opencode` | `~/.local/share/opencode/opencode.db`；`OPENCODE_HOME` | `session_message`（新表，`type='assistant'`，`data.tokens` = `input/output/reasoning/cache.read/cache.write`、`data.model`、`data.cost`、`data.time.created`）与旧表 `message`（`data.tokens`、`modelID`、`providerID`） | 表主键 id；同一会话有新表记录时忽略旧表，避免双计 | 输入不含缓存、`reasoning` 独立于 `output`，入库时把 `reasoning` 并入 `output`；会话标题、目录和父会话优先取 `session_v2`，其次取 `session`。活跃 WAL 用快照 |
| `zcode` | `~/.zcode/cli/db/db.sqlite`；`ZCODE_HOME` | `model_usage` 表逐请求：`input_tokens`、`output_tokens`、`reasoning_tokens`、`cache_creation_input_tokens`、`cache_read_input_tokens`、`provider_total_tokens`/`computed_total_tokens`、`model_id`、`provider_id`、`started_at`、`session_id`、`query_source` | `model_usage.id` | 输入含缓存；`provider_id` 以 `account:` 开头是内部计费账号，清空不当作供应商；`query_source=subagent/session_title/compact` 写入 `agent_role`；项目取 `session.directory`，重试是不同 `id`，各有 tokens 才计入 |
| `deepseek-harness` | `~/.dsh/sessions/**/session.v*.jsonl[.zstd]`；`DSH_HOME` | `request/header.data.header.config`（`provider`、`model`），`assistant/message.data.usage`：`inputTokens`、`outputTokens`、`cacheReadTokens`、`cacheWriteTokens`、`totalTokens`，时间取记录 `time`，优先读取 `session` 的 id、cwd、delegationDepth，兼容 data 内嵌字段与多帧压缩 | `data.message.id`（缺失用 `seq`） | 输入不含缓存；`.zstd` 需要 Python 3.14 原生 `compression.zstd`、`zstandard` 或 `zstd` 命令行，缺失时该文件报错跳过 |
| `alma` | Windows `%APPDATA%/alma/chat_threads.db`；macOS `~/Library/Application Support/alma`；Linux `~/.config/alma`；`ALMA_HOME` | `usage_records`（`model`、`provider_id`、`thread_id`、`input_tokens`、`output_tokens`、`cached_input_tokens`、`cache_write_input_tokens`、`reasoning_tokens`、`total_tokens`、`timestamp`）左连 `agent_op_traces` 取 `started_at`/`ended_at`；标题取 `chat_threads.title` | `usage_records.id` | 输入含缓存；`reasoning_tokens` 是 `output_tokens` 的子集；`provider_id` 以 `-acp` 结尾记为桥接，默认去重；`aux_usage_records`（辅助调用）暂未纳入 |

## 暂未接入

| 客户端 | 原因 |
|---|---|
| Kimi Code | 有 CLI，但本机尚无真实会话；已知格式为 `~/.kimi-code/sessions/<目录>/<会话>/agents/*/wire.jsonl` 的 `StatusUpdate.token_usage`（turn 级，session 级是累计值），待有会话后补适配器 |
| MiniMax Code | 本机未安装；已知数据根 `~/.minimax`（`MINIMAX_DATA_DIR`/`MAVIS_DATA_DIR`）下 `v2/sessions/YYYY/MM/DD/<会话>/messages.jsonl`，待有样本后接入 |
| Trae / Trae IDE | 只有 CLI 会话汇总 `tokens_used`（本机为空），IDE 数据库加密，无法按调用统计 |
| Cursor / Kiro / Grok | 本地存储没有 usage 字段；只能靠本地代理补，不在离线读取范围 |
| Gemini CLI | 会话文件（`~/.gemini/tmp/*/chats/*`）当前没有可用的逐次 usage；后续有样本再评估 |

## 目录与环境变量

| 变量 | 作用 |
|---|---|
| `TECHNE_HOME` | 技能数据根（默认 `~/.techne`），token-usage 使用其下 `token-usage/` |
| `TOKEN_USAGE_HOME` | token-usage 数据目录（默认 `$TECHNE_HOME/token-usage`），优先级高于 `TECHNE_HOME` |
| 各客户端变量 | 上表所列 `CLAUDE_CONFIG_DIR`、`QODER_HOME`、`QODER_CN_HOME`、`CODEX_HOME`、`GEMINI_HOME`、`ANTIGRAVITY_CLI_HOME`、`ANTIGRAVITY_APP_HOME`、`WORKBUDDY_HOME`、`WORKBUDDY_AI_HOME`、`OPENCODE_HOME`、`ZCODE_HOME`、`DSH_HOME`、`ALMA_HOME` |

账本位于 `~/.techne/token-usage/usage.db`（SQLite WAL）；`~/.techne/token-usage/pricing.json` 可覆盖内置价目；`session-ref` 索引位于 `~/.techne/session-ref/index.db`，两者互不写入对方文件。
