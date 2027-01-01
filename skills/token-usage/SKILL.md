---
name: token-usage
description: 汇总本机 AI 客户端的 token 用量并按客户端、模型、会话、项目与日期统计（Claude Code、Codex、Antigravity、WorkBuddy、Qoder、OpenCode、ZCode、DeepSeek Harness、Alma），支持技能使用频率、明确调用、文件读取及轮次关联用量分析，增量同步到本地 SQLite 账本、Markdown/JSON 报表、自包含 HTML 年度报告与零依赖本地看板；只读源日志、不联网、不存正文。
---

# Token Usage — 跨客户端用量汇总

把本机各 AI 客户端已经落盘的每次模型调用 usage 收进统一账本，回答“哪个客户端、哪个模型、哪次对话用了多少 token”，并提供可筛选的本地看板。

## 边界与红线

- **只读源数据**：不写回、不修改、不删除任何客户端日志或数据库；WAL 活跃库先复制快照再读。
- **不联网**：只有 `serve` 在本机回环地址提供页面；启动时校验 Host，同步接口要求本次服务生成的页内 token，防止 DNS rebinding 与跨站触发。
- **账本只存计数与元数据**：模型、时间、项目路径、脱敏截断的标题、技能名与轮次计数；不保存对话正文。
- **费用分口径**：`cost_reported` 是客户端上报，`cost_est` 是本地价目估算（models.dev 离线快照），匹配不到显示 `—`，不猜价。
- **ACP 转接不重复计费但会重复记录**：默认按上游原生会话去重，详见 [口径说明](references/metrics.md)。
- **按轮次汇总，不做流式计算**：客户端在调用/轮次结束并落盘后才可统计；`serve` 运行期间每 3 秒检查一次来源签名，有变化才增量汇总并经 SSE 推送页面刷新（不做毫秒级轮询或中间 token 计算）。
- **未接入的客户端不要编造数据**：Kimi Code、MiniMax Code、Cursor、Kiro、Grok、Trae IDE 暂不采集，见 [来源说明](references/sources.md)。

## 前置条件

- Python 3.9+（仅标准库），入口为 `scripts/token_usage.py`；安装时复制整个技能目录（含 `web/` 与 `scripts/usage_sources/`）。
- 账本默认在 `~/.techne/token-usage/usage.db`，环境变量 `TOKEN_USAGE_HOME` 或 `TECHNE_HOME` 可覆盖。
- 无 Python 时无法同步与统计：告知需安装 Python，不得手写估算数字冒充统计结果。

## 工作流程

### 1. 同步

```bash
python3 -B <skill-dir>/scripts/token_usage.py sync
```

- 按“解析器版本 + 文件大小 + mtime”判断变化，只重解析变化文件；暂空、解析失败时保留原记录重试；文件级删除后写入，幂等，重复运行不累加。
- SQLite 来源按库与 WAL 的签名判断变化；源文件删除会清理对应记录；客户端目录不存在时保留既有历史。
- `--full` 全量重扫；`--client codex,workbuddy` 只同步部分客户端；`--json` 输出各客户端扫描数、调用数与错误。

### 2. 命令行报表

```bash
python3 -B <skill-dir>/scripts/token_usage.py report --since 30d
python3 -B <skill-dir>/scripts/token_usage.py report --since 2026-12-01 --until 2026-12-31 --client workbuddy --json
```

- 默认先增量同步再输出 Markdown：总览、按客户端、模型 Top 10、会话 Top 10、每日趋势（存在多种角色时附按角色）。
- 时间：`today`、`yesterday`、`week`、`month`、`year`（今年）、`last-year`（去年）、`7d`/`30d`、`YYYY-MM-DD`、ISO8601；`--until YYYY-MM-DD` 含当天。
- 过滤：`--client`、`--model`（逗号分隔）、`--project`（路径子串）、`--conversation`、`--bridge-policy dedupe|count|exclude`；`--q` 搜索会话、`--sort total|recent|calls` 排序会话；`--no-sync` 跳过同步；`--json` 供脚本使用。指定 `--conversation` 时结果附 `calls` 与 Markdown 逐次调用表。

### 技能分析

```bash
python3 -B <skill-dir>/scripts/token_usage.py report --by skill --since 30d
python3 -B <skill-dir>/scripts/token_usage.py report --skill git-commit --json
```

用户问技能使用频率、自然语言触发、重复检查或技能关联用量时用此入口。区分原生调用、读取技能文件和仅推断，报告覆盖范围。只把有调用或读取证据且仅有一个技能的轮次与 token 关联，避免把整段会话归给某个技能。读取或后续工具请求无法证明任务成功。历史结论与原文引用使用 session-ref。

### 年度报告

```bash
python3 -B <skill-dir>/scripts/token_usage.py annual 2026
python3 -B <skill-dir>/scripts/token_usage.py annual 2026 --out ~/token-2026.html
```

用户要年度总结、年度报告或全年用量复盘时用此入口。年份省略默认上一个完整自然年；输出年度总览、年度之最（最忙月、单日峰值、最活跃时段、最长连续使用、Top 客户端/模型/项目/会话）、12 个月趋势、时段分布、排行与上年对比（上年无记录时如实说明）。`--out` 另存自包含 HTML（无脚本、无外部资源，可离线打开、分享或打印），`--json` 输出结构化数据，`--no-sync` 跳过同步，`--bridge-policy` 同 `report`。

### 3. 本地看板

```bash
python3 -B <skill-dir>/scripts/token_usage.py serve --port 8787
```

- 打开 `http://127.0.0.1:8787/`：筛选（时间 / 客户端多选 / 模型 / 项目 / ACP 策略，生效条件显示为可点击移除的标签）、指标卡（含迷你趋势线，大数字按亿/万简写、悬浮显示精确值）、用量热力图（天 × 4 小时时段，Token / 请求 / 费用切换）、模型活跃时间线（Top 8 × 天）、模型 Token / 费用环形图、模型用量表（点表头排序、展开全部、点击行筛选）、每日堆叠趋势、客户端与项目分布（点击行筛选）、会话明细（来源 + 可复制会话 ID、时间/调用/Token/费用排序、分页、点击展开逐次调用、CSV 导出）。
- 「技能分析」可按客户端、日期及模型筛选，点技能查看每日趋势。会话详情继承当前筛选，支持切换完整会话。
- 看板运行期间默认自动汇总：后台线程每 3 秒检查来源签名，发现客户端落盘的新轮次数据就增量同步，并通过 SSE 推送给页面自动刷新（打开中的会话抽屉同步更新）；「同步数据」按钮保留用于手动触发。
- `--interval 5` 调整检查间隔（最小 0.5 秒）；`--no-watch` 关闭自动汇总退回手动模式；`--no-open` 不弹浏览器，`--no-sync` 启动时不先同步一次。

### 4. 全局命令（可选）

要把 `token-usage` 当作全局命令在任意目录直接运行，先安装启动器（默认写入 `~/.local/bin/token-usage`，可用 `--dir` 或环境变量 `TOKEN_USAGE_BIN_DIR` 覆盖）：

```bash
python3 -B <skill-dir>/scripts/token_usage.py install-cli
```

- 安装后可直接运行 `token-usage sync`、`token-usage report --since 7d`、`token-usage annual 2026`、`token-usage serve --port 8787`，参数与脚本入口一致。
- 启动器每次运行时按 `TOKEN_USAGE_SKILL_DIR`、安装时所在技能目录、各客户端技能目录的顺序定位技能副本，技能更新后无需重装；安装目录不在 PATH 时安装输出会提示。
- `uninstall-cli` 只删除本工具生成的启动器；遇到同名手工文件会保留并报错。

### 5. 技能入口（`/token-usage` 或自然语言）

1. 用户问“用了多少 token / 哪个客户端或模型最多 / 某次对话花了多少”：先运行 `report --json`（未指定时间时用全部并说明范围），不要先手工扫日志。
2. 根据返回的 `totals`、`by_client`、`by_model`、`conversations` 作答；金额区分“估算费用”和“客户端上报”，同时报告 `unpriced_tokens` 和 `unknown_model_tokens`，区分模型缺失和未匹配价目。检查 `sync_errors`，提示可能过期的记录。
3. 查看某次会话：`report --conversation <会话 id> --client <客户端> --json`（返回 `calls` 逐次调用），或 `serve` 看板中点击该会话展开逐次调用。
4. 用户要看板时可用后台方式启动 `serve` 并给出地址；不要在前台长期占用终端。
5. 某客户端没有数据时，说明它未安装/无 usage 记录或记录用量为 0（如 Qoder CN 本地记录全为 0），不要编造。

## 口径与字段（摘要）

- 账本字段：`client`、`conversation_id`、`call_id`、`ts/ts_end`、`model`、`provider`、`project_path`、`agent_role`、`input_uncached`、`cache_read`、`cache_write`、`output`、`reasoning`、`total`、`cost_reported`、`cost_est`、`bridge`、`suppressed`。
- 统一公式：`input_total = input_uncached + cache_read + cache_write`，`total = input_total + output`；`output` 已含思考 token，`reasoning` 仅作参考展示。
- 是否含缓存由适配器归一：Claude/Qoder/Antigravity/OpenCode/DSH 的 input 不含缓存；Codex/WorkBuddy/ZCode/Alma 的 input 含缓存，需减去 `cache_read`。
- 去重：按各端原生调用 id（`message.id` / `response_id` / `messageId` / 表主键）保留最后一次快照；ACP 桥接默认 `dedupe`。
- 成本：`cost_reported` 仅客户端上报（如 OpenCode）；`cost_est` 用 `references/pricing.json` 估算，可在 `~/.techne/token-usage/pricing.json` 覆盖同结构价目。

## 常见问题定位

- 同步结果为空：确认客户端已安装且目录存在，用 `sync --json` 看各客户端的 `files`/`calls` 与 `errors`。
- 数字与其他工具不一致：核对 ACP 策略、时间范围（按调用发生时间归因）、是否包含子代理与自动评审（`agent_role`）。
- 客户端格式漂移：保持旧数据不变，在 `scripts/usage_sources/` 修正适配器并补 `tests/test_token_usage.py` 夹具；不要静默猜测字段。
- 路径、字段与限制见 [references/sources.md](references/sources.md)；公式与验证见 [references/metrics.md](references/metrics.md)。
