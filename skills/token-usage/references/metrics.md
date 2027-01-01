# 口径、归一与校验

## 账本结构

- `source_calls` 与 `calls` 视图：`source_calls` 主键 `(client, conversation_id, call_id, source_file)`，保留跨文件来源关系；`calls` 视图按 `(client, conversation_id, call_id)` 取最新 `(ts, source_file)` 记录，删除任意重复来源文件都不会丢失仍在场的调用。
  - 计数：`input_uncached`（未缓存输入）、`cache_read`（缓存读）、`cache_write`（缓存写）、`output`（输出，已含思考）、`total`（上述四项之和）。
  - 参考：`reasoning`（思考 token，可能已包含在 `output` 内）、`cost_reported`（客户端上报金额）、`cost_est`（本地价目估算）。
  - 归类：`client`、`conversation_id`、`model`、`provider`、`project_path`、`agent_role`（`main` / `subagent` / `auto-review` / `bridge`，ZCode 另有 `session_title`、`compact`）。
  - ACP：`bridge` 保存桥接 provider（如 `antigravity-acp`），`suppressed=1` 表示已由上游原生记录覆盖。
- `conversations`：会话标题（截断 80 字符并遮盖常见密钥形态）与项目路径；没有标题时报表显示 `（未命名）+ 会话 id 前 8 位`。
- `files`：来源文件（或数据库）的签名与更新时间，用于增量判断。
- `meta`：`last_sync`、最近一次同步统计。

## 统一公式

```text
input_total = input_uncached + cache_read + cache_write
total       = input_total + output
cache_hit_rate = cache_read / input_total
```

- 思考 token 统一计入 `output`：Claude、Codex、WorkBuddy、Alma、ZCode、DSH 的思考/推理字段是 output 的**子集**，直接记 `reasoning`，不重复加总；OpenCode 的 `reasoning` 独立于 `output`，入库时 `output = output + reasoning`。
- 缓存口径由适配器声明：

| 口径 | 客户端 | 归一方式 |
|---|---|---|
| input 不含缓存 | Claude Code、Qoder、Antigravity、OpenCode、DeepSeek Harness | `input_uncached = input`，`cache_read` / `cache_write` 单独取 |
| input 含缓存 | Codex、WorkBuddy、ZCode、Alma | `input_uncached = max(0, input - cache_read - cache_write)`；若客户端 `total_tokens` 明确等于 `input + cache_write + output`（网关单独上报缓存写），则不从 `input` 中再减 `cache_write` |
| 思考独立 | OpenCode；ZCode 若 `computed_total` 显示独立则并入 | `output += reasoning` |
| 思考为子集 | Claude、Codex、WorkBuddy、Alma、ZCode（默认） | 仅记录 `reasoning` |

- 校验方法：与本机真实数据核对各客户端自带的合计字段。
  - WorkBuddy `totalTokens = inputTokens + outputTokens`（22,396 条全部一致）；
  - Codex `total_tokens = input_tokens + output_tokens`（input 已含 cached）；
  - OpenCode `total = input + output + reasoning + cache.read + cache.write`（5 条样本一致）；
  - DeepSeek Harness `totalTokens = inputTokens + outputTokens + cacheReadTokens + cacheWriteTokens`（144 条全部一致）；
  - Alma `total_tokens = (input_tokens - cached_input_tokens) + cached_input_tokens + cache_write + output_tokens`（24 条全部一致）；
  - ZCode `computed_total_tokens = input_tokens + output_tokens`，`input_tokens` 已含 `cache_read_input_tokens`。

## 去重

- **同一次调用的多条快照**：Claude Code 会把同一条 assistant 消息分多次写入（usage 逐步增大），按 `message.id` 保留文件内最后一条；Qoder 同理。WorkBuddy 按 `providerData.messageId`、Codex 按 `response_id`、Antigravity 按 `response_id`、OpenCode 按表主键、ZCode 按 `model_usage.id`、DSH 按 `message.id`、Alma 按 `usage_records.id`。
- **辅助来源不直接累加**：Codex 的 `raw_response_completed` 只补 `token_usage_record` 缺失的 `response_id`；`token_count` 仅在文件完全没有前两类记录时兜底；Claude 的 `cost-state`、WorkBuddy 的 `context-usage`、`zcode` 的 `turn_usage` 都不参与求和，避免同一笔被计多次。
- **文件级替换**：同一 `source_file` 的调用先删后写（同一事务），重扫不会累积陈旧行；多个文件出现同一调用（如 Antigravity 的 `transcript*.jsonl`）由主键合并，只计一次。
- **删除清理**：客户端根目录存在时，消失的文件及其调用会被清理，并删除没有调用的会话；根目录不存在（未安装/被移除）时保留历史，不误清空。

## ACP 桥接去重

- 现象：Alma 通过 `antigravity-acp` 把请求转给本机 Antigravity 执行，Alma 在自己的 `usage_records` 里按“一轮对话”汇总写入，Antigravity 同时在自己的 transcript 里逐次记录。**计费只有一次，但本地两处都有记录。**
- 实测（本机）：Alma 24 条非零 `usage_records` 全部为 `antigravity-acp`，每条在其 `agent_op_traces.started_at ~ ended_at` 时间窗内，都能找到同一 Antigravity CLI 会话的若干次原生 `PLANNER_RESPONSE`，且**原生会话的 output 之和逐条等于 Alma 的 output**（24/24）。Alma 的 `step_count` 不总等于实际调用次数，输入的缓存口径也不同，因此不能按 token 逐项匹配。
- 策略：`provider_id` 以 `-acp` 结尾记为桥接，映射到上游客户端（`antigravity-acp → antigravity-cli / antigravity-app`）。同步末尾重算 `suppressed`：桥接记录时间窗 ±5 秒内，若某个上游会话的原生调用 `sum(output)`（或单条 output）与桥接 output 相差 ≤1，则标记 `suppressed=1`。
- 报表策略（`--bridge-policy`）：
  - `dedupe`（默认）：排除 `suppressed=1`；找不到上游原生记录（如记录被清理）的桥接行仍作为兜底计入，避免丢数据。
  - `count`：全部计入（不推荐，会与上游重复）。
  - `exclude`：所有桥接行都不计入。
- 其他跨客户端调用（如 Maestro 调 Claude Code / Codex）由被调用方原生记录保存，本技能不做跨端猜测去重，只对已确认的 ACP 桥接生效。

## 技能分析

用 `report --by skill` 汇总，或用 `report --skill git-commit --json` 查看一项。技能页支持与总览相同的时间、客户端、项目、模型、桥接策略。会话搜索框与 CLI 的 `--q` 只筛选会话列表，按标题、ID、项目子串匹配，不改变全局统计。指定 `--conversation` 才会限定整个报表。

- 识别范围包括 WorkBuddy、Claude 系日志、Antigravity 与 Codex。以有效用户消息划分轮次，关联同一来源内的 usage。仅记录白名单技能名、计数、轮序和布尔标记，不保存提示词、工具参数或返回内容。没有轮次或用量证据时保留用量、跳过归因。
- `invocations` 统计原生 Skill 请求，`reads` 统计指向技能目录的 SKILL.md 读取请求。二者可以重叠。`turns` 按技能、来源、会话和轮序去重。`natural_turns` 是其中未在有效用户文本中出现技能英文名的轮次。系统注入、脚本检索和复合命令可能影响识别，读取请求无法证明执行成功。
- 只有用户提及或关键词匹配的轮次进入 `inferred`。仅推断与多技能轮次均不分配 token。`tokens` 是仅出现一个有证据技能的轮次中，符合筛选的调用总量，包含同轮其他活动，不能当作技能自身开销。
- `clients` 与 `daily` 是证据轮次的客户端和活跃日分布。每日归属于筛选后首条调用的本地日期。`followup_turns` 记录之后出现其他工具请求的轮次。`git-commit` 另统计脚本前的 Git 检查和同轮重复同类检查，必要复查也会出现，需结合流程判断。
- 看板会话详情沿用列表的时间、项目、模型与去重策略。切换完整会话可解除时间、项目和模型限制，保留去重策略。

## 成本估算

`priced_tokens` 与 `unpriced_tokens` 的和应等于总量。未定价部分按模型名缺失（`unknown_model_tokens`）和其余未匹配价目两类列出。覆盖率用已有估价的 token 除以总 token，估价只计算匹配部分。


- 价目来源：`references/pricing.json`，由 models.dev 公开价目快照生成（USD / 百万 token），按无供应商前缀的小写模型 id 索引；官方供应商优先，过滤掉非文本输出模型。
- 匹配顺序：精确匹配 → 去掉 `-minimal/-low/-medium/-high/-max/-xhigh/-thinking` 等档位后缀 → 最长前缀（要求下一个字符是 `-`、`:`、`@`、`_`）；匹配不到返回 `—`，不计入费用。
- `cache_read` / `cache_write` 缺失时按 `input` 单价估算（偏保守），并在文档与报表中注明为“估算”。用户价目 `~/.techne/token-usage/pricing.json` 与内置同结构，覆盖同名模型。
- `cost_reported` 只取客户端自己上报的金额（当前 OpenCode 提供，USD 记账），不混合进 `cost_est`。
- 估算在同步写入时计算并存入 `cost_est`；更新价目后执行 `sync --full` 重新计算。

## 增量同步与时间

- 签名记录解析器版本、文件名、大小、mtime_ns 与归一化结果摘要；SQLite 来源把主库与 `-wal` 一起计入，**不含 `-shm`**（它只是共享内存索引，任何读取都会刷新其 mtime，计入会导致每次轮询都误判变化）。解析器逻辑变化时递增 `PARSER_VERSION`，旧文件会自动重扫一次。
- 按轮次汇总：`run_sync` 先批量比对签名（`files` 表），无变化时不解析、不写账本也不重算 ACP 去重，`stats["changed"]=false`；`meta.last_sync` 只在账本真正变化（或首次同步）时更新。源文件追加普通消息且归一化调用、技能证据与会话元数据未变时仅更新签名。暂空或解析失败的已知文件保留上次数据并在下轮重试。
- `serve` 期间由 `Watcher` 每 `--interval`（默认 3 秒）调用一次 `run_sync`，仅在 `changed` 时通过 `UpdateBus` 向 `/api/events`（SSE）发布更新，前端重新拉取报表与打开中的会话明细；无变化不产生事件。
- 时间统一存 UTC 毫秒；按天汇总与报表日期用本机时区；筛选按**调用发生时间**归因，而不是会话最后活跃时间。
- 路径与项目：项目路径统一正斜杠、去末尾 `/`，Windows 盘符首字母统一大写（避免 `c:/` 与 `C:/` 拆成两个项目）；会话标题做密钥形态遮盖与 80 字截断；账本 `raw_json` 只存白名单 usage 计数的完整 JSON（≤600 字），不存对话正文。
- 只读约束：JSONL 只读打开；SQLite 无 WAL 时只读打开，活跃 WAL 库复制到临时目录，校验复制前后的签名并自动清理；账本自身使用 WAL，`run_sync` 通过 `BEGIN IMMEDIATE` 事务串行化发现、解析、ACP 去重与提交，读查询在提交前可见上一完整快照，提交瞬间持锁保证单次报表视图一致。

## 已知限制

- 按轮次汇总而非流式：客户端在调用/轮次结束并落盘后才可见，看板在下次轮询（默认 3 秒）内刷新；流式过程中的中间 token、未落盘或被客户端清理的会话无法统计。
- 会话标题来自源文件首条用户消息或注释文件，可能被客户端注入的模板文本（如 Codex 的 `AGENTS.md` 提示）影响；本技能过滤常见注入前缀，仍可能显示为用户原文。
- 无唯一工作区或来源缺少路径时保留未标注。无标题且无可靠回退时保留未命名。
- Qoder CN 本地 usage 全为 0，属客户端行为而非解析遗漏；Kimi Code、MiniMax Code 尚未接入。
