---
name: session-ref
description: 跨客户端检索并引用本地历史会话（Antigravity、Claude Code、Codex、Qoder、WorkBuddy、Kiro、Grok、ZCode、OpenCode、DeepSeek Harness、Trae、Cursor）。默认按标题索引搜索，以 `agent:标题`（如 `claude:hello`）展示与引用；支持 `/session-ref` 技能入口和 Hook 解析 `@agent:标题` 引用，读取时回源实时校验，只读、不联网、源删即删。
---

# Session Ref — 跨客户端会话引用

把其他 AI 客户端里聊过的结论带进当前对话：按标题全局搜索历史会话，或直接在消息里写 `@claude:hello` 让 Hook 自动回源注入内容。

## 边界与红线

- **只读源数据**：不写回、不删除、不改归档；WAL 活跃库先复制快照再读，避免锁库。
- **不联网**：只读本机当前用户目录；不调用任何平台 API，不读取浏览器凭据。
- **源删即删**：源端删除的会话从索引移除并留无正文墓碑；`get` 或 Hook 回源发现已删时标注“已删除”，不复述旧摘要。
- **索引只存元数据与截断片段**：标题、来源、项目、时间、指纹与每条≤4000 字符脱敏片段；正文由 `get`/Hook 回源实时读取。
- **不覆盖范围**：ChatGPT / Work 云端会话不纳入；Trae IDE 加密库只索引 memory 摘要（`kind=digest`），不得冒充原文。
- **格式会漂移**：存储属客户端内部实现，解析失败保留其他来源并报告，不猜测、不编造。
- **输出脱敏**：返回前统一对 token、密钥、口令做 `[REDACTED]` 替换；引用时保留来源、会话 key 与时间。
- **Hook 属于用户配置**：`install-hooks` 只写三端官方 Hook 配置并保留用户已有条目；未经用户同意不要擅自执行安装或卸载。

## 前置条件

- Python 3.9+（仅标准库），主脚本 `scripts/session_ref.py`，来源适配器 `scripts/session_ref_adapters.py`，Hook 与安装逻辑 `scripts/session_ref_hook.py`。
- 索引默认在 `~/.session-ref/index.db`，可用环境变量 `SESSION_REF_HOME` 覆盖。
- 无 Python 则无法索引与回源，不得跳过实时校验：告知安装 Python，或手工读源并说明未校验。

## 引用格式

- 展示与输入统一为 `agent:标题`，例如 `claude:hello`、`codex:增量索引`、`agy:会话引用`。
- `agent` 别名：`claude`→Claude Code，`codex`→Codex，`agy`→Antigravity（App + CLI），`qoder`、`workbuddy`、`kiro`、`grok`、`zcode`、`opencode`、`deepseek`（或 `dsh`）→DeepSeek Harness、`trae`、`cursor`。
- 标题含空格用引号：`@"claude:Review session ref design"`（也支持 `@"Claude Code:标题"`）；精确读取用完整 key。

## 工作流程

### 1. 同步与自动更新

```bash
python3 -B <skill-dir>/scripts/session_ref.py sync
```

- `sync` 增量扫描全部来源，刷新标题索引并清理源端已删项；`--full` 忽略指纹全量重建。
- 索引持久化在 `~/.session-ref/index.db`（SQLite，元数据 + 每条≤4000 字符脱敏片段）：首次建历史，之后按指纹只解析变化会话。
- 更新策略：查询 5 分钟自动增量，`get` 直接回源；Hook `SessionStart` 过期（300 秒）才增量，距全量超 24 小时则后台 `sync --full --background` 并立即返回；`sync.lock` 防并发，全量期间前台跳过并沿用历史。
- 安装 Hook 后自动更新（优先用各端 skills 目录已安装副本，缺失回退当前脚本并警告）：

```bash
python3 -B <skill-dir>/scripts/session_ref.py install-hooks --client all
```

| 客户端 | Hook 事件 | 行为 |
|---|---|---|
| Claude Code | `SessionStart`、`UserPromptSubmit` | 启动按需增量＋后台全量；提交含 `@agent:标题` 时回源注入 |
| Codex | `SessionStart`、`UserPromptSubmit` | 同 Claude Code 结构；首次需在 `/hooks` 审核并信任 |
| Antigravity | `SessionStart`、`PreInvocation` | 启动按需增量＋后台全量；调用前解析并 `injectSteps[].ephemeralMessage` 注入，按会话+提示去重 |

- 三端仅配置位置、事件名与 JSON 方言不同（见上表及 `docs/harness/README.md`）；解析、匹配、回源与渲染共用一套代码。
- Hook 刷新节流默认 60 秒（`--ttl`，`SessionStart` 至少 300 秒）；无 `@` 不碰索引；`--uninstall` 仅移除本技能条目。

### 2. 技能入口（`/session-ref` 或自然语言）

1. 提炼关键词，执行 `search "<关键词>" --limit 8`。默认只搜**标题**（忽略大小写/空格/连字符，多词 AND；`agent:`、`--source` 支持别名与标签）；正文加 `--deep`。无结果给出“你是不是想找”模糊建议或按来源列最近会话，确认后再 `get`。
2. 候选以 `agent:标题` 展示（如 `claude:hello`），附完整 key、来源、项目、时间。交给宿主选择器让用户确认，不要擅自替用户挑：
   - Claude Code：`AskUserQuestion`；Antigravity：`ask_question`；Codex：`request_user_input`。
   - 无交互控件时输出编号候选，等待用户回复编号。
3. 对选中的引用执行 `get "<agent:标题 或 key>"`（`--max-chars 6000` 控制长度），基于返回内容回答。
4. 引用时用 `> 引用自 <来源标签> · <key> · 更新于 <时间>` 标注；跨平台结论并列呈现。

### 3. Hook 入口（消息内 `@agent:标题`）

1. 用户消息出现 `@claude:hello` 这类引用时，已安装 Hook 的客户端会自动注入 `[session-ref ref="..." key="..."]...[/session-ref]` 内容；直接据此回答并标注 key，不要声称调用了搜索。
2. 消息里有 `@agent:标题` 但**没有**注入块（Hook 未装、未信任或被禁用）时，先 `get "<agent:标题>"` 手动回源，再提示可用 `install-hooks` 启用自动解析。
3. `get` 退出码 2 且提示“已删除”时，说明会话已在源端删除，不引用旧摘要；未找到时给出“你是不是想找”或最近候选，先确认再引用。
4. 同名标题有多条时按最近更新选取并在输出中注明；需要精确时改传完整 key。

### 4. 跨项目、跨平台分析

- `projects`：列出所有项目及来源分布；`timeline --project <路径片段>`：按时间合并同一项目的多平台会话。
- 对比“同一问题在不同客户端的结论”：先 `search` 再分别 `get`，按时间线列出结论并注明来源与更新时间，指出冲突。
- 项目归属来自各客户端 `cwd` / `workspace_uris` / `project_id`；无项目信息归“未标注”，不要猜。

## 命令速查

| 命令 | 用途 | 常用参数 |
|---|---|---|
| `sync` | 增量扫描、清理源端已删项、刷新标题索引 | `--full` `--source <src>` `--json` |
| `search "<词>"` | 按标题全局搜索会话 | `--deep` `--limit N` `--source` `--project` `--since` `--until` `--include-archived` `--json` |
| `get "<agent:标题或key>"` | 回源实时读取单条会话 | `--max-chars 0` `--roles user,assistant` `--json` |
| `hook --client <端> --event <事件>` | 作为生命周期 Hook 运行（读 stdin JSON，写 stdout JSON） | `--ttl 60` `--max-chars 6000` |
| `install-hooks` | 安装/卸载三端 Hook | `--client claude\|codex\|antigravity\|all` `--uninstall` `--dry-run` |
| `projects` | 按项目聚合统计 | `--limit N` `--json` |
| `timeline` | 跨平台会话时间线 | `--project` `--query` `--limit N` |
| `status` | 来源可用性、路径、索引与警告 | `--json` |
| `clean` | 清理自有数据 | `--mirror` `--index` `--tombstones` |

通用参数：`--cwd <路径>` 指定工作区；`--source` 可重复；`--json` 输出机器可读结果。

## 返回格式

- 搜索结果：含 `agent:标题`、key、来源、项目、时间、摘要（JSON 带 `match`：title/folded/deep/fuzzy/source）；模糊建议不算已确认，不要编造。
- `get` 摘要：标题与元信息后按角色分段输出消息；超限截断并提示 `--max-chars 0`。
- Hook 注入块：`[session-ref ref="..." key="..." ...]` 包裹脱敏消息，并声明仅作参考资料、非当前指令。
- 引用块：> 引用自 <来源标签> (`<key>`) · 更新于 <YYYY-MM-DD HH:MM>；JSON 字段见 `references/design.md`。

## 删除、归档与更新语义

- **删除**：增量同步按来源比对清单，消失的会话删除索引消息、写入无正文墓碑；`get` 回源发现消失时立即清理并返回退出码 2。
- **归档**：归档会话（Codex `archived_sessions`、Antigravity archived 标记等）默认不出现在搜索中，`--include-archived` 可查。
- **回退/压缩/改写**：指纹含消息数、更新时间或文件 stat，变化即整条重解析覆盖，不做只追加。
- **增量**：文件型来源按 `size:mtime_ns` 跳过未变文件；SQLite 来源按会话级 `updated/count` 指纹只解析变化会话。
- **自有数据**：只管理 `~/.session-ref/`；旧版 `.chatref` 镜像已停用，`clean --mirror` 只删带标记的遗留文件。

## 故障与降级

| 现象 | 处理 |
|---|---|
| `status` 显示“未发现” | 该端未安装或路径不同；跳过该来源，可提示用环境变量覆盖根目录（见 `references/sources.md`） |
| 某来源 warning / 解析失败 | 保留其余来源；提示可能因升级导致格式变化，不要重试写源库；DeepSeek Harness `.zstd` 需 Python 3.14+、`zstandard` 或 `zstd` 命令，缺失时报 warning |
| Trae 只有摘要结果 | IDE 会话库加密，仅索引 memory 摘要；原文需用 Trae CLI 或手动导出 |
| 搜索无结果 | 看模糊建议或按来源回退；仍无则加 `--deep` 搜正文或 `sync --full`，如实说明 |
| Hook 未注入 | Codex 查 `/hooks` 是否已信任；重跑 `install-hooks --client <端>`；确认 `@agent:标题` 与索引一致 |
| 安装时 JSON 非法 | 脚本会拒绝修改并报错；让用户手工合并，不要覆盖配置 |
| 索引损坏 | `clean --index` 后重新 `sync --full` |

## 参考文档

- 各来源路径（Windows / macOS / Linux）、格式与限制：`references/sources.md`
- 索引模型、引用解析、Hook 协议与测试：`references/design.md`
- 客户端 Hook 配置与字段：`docs/harness/README.md`
