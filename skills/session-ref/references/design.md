# 设计与实现说明

## 架构

```text
输入：/session-ref 技能入口       消息内 @agent:标题（Hook 入口）
        │                                  │
        ▼                                  ▼
session_ref.py（CLI）  ◄──── session_ref_hook.py（三端 Hook 方言适配）
  ├─ 标题索引：~/.session-ref/index.db（元数据 + 截断片段 + 墓碑）
  ├─ 引用解析：agent:标题 → key（exact → 子串 → 候选建议）
  ├─ 回源实时读取：适配器 load()
  └─ session_ref_adapters.py（13 类本地来源，只读）
```

两条入口共享同一索引与回源逻辑，输出格式统一为 `agent:标题`（如 `claude:hello`）。

- **技能入口**：`search`（默认标题）→ 宿主选择器 → `get <agent:标题>` 回源。
- **Hook 入口**：客户端在 SessionStart / 用户提交 / 模型调用前调用 `session_ref.py hook`，脚本解析 `@agent:标题`，回源读取后以客户端原生方式注入上下文。

不再生成 `.chatref` 镜像文件：镜像需要额外同步、会污染工作区、隐藏目录未必进入原生 `@` 补全；Hook 解析 `@claude:hello` 没有这些负担。

## 索引数据库

位置：`~/.session-ref/index.db`（`SESSION_REF_HOME` 可覆盖）。默认使用 SQLite 回滚日志模式，不依赖 FTS5——中文按 `LIKE` 子串匹配，多关键词按 AND 组合，避免默认分词器对中文失效。

表结构：

| 表 | 关键列 | 说明 |
|---|---|---|
| `sessions` | `key`（`source:session_id`）、`source`、`session_id`、`title`、`project_key`、`project_path`、`created_at`、`updated_at`、`message_count`、`archived`、`kind`、`fingerprint`、`source_path`、`summary`、`meta_json` | 每会话一行；`kind` 为 `chat` / `subagent` / `digest`；无显式标题的会话用首条用户消息生成标题 |
| `messages` | `session_key`、`idx`、`role`、`text`、`ts` | `--deep` 搜索与实时回退用；`text` 最多 4000 字符并已脱敏 |
| `tombstones` | `key`、`source`、`session_id`、`title`、`deleted_at`、`reason` | 源端删除/回源发现消失后的无正文墓碑 |
| `meta` | `k`、`v` | `schema_version`、`last_sync`、`last_full_sync`；`schema_version` 升级时自动清空派生索引并在下次同步重建 |

默认搜索只匹配标题：大小写不敏感，忽略空格/连字符（`_fold`，如 `claudecode` 命中 `Claude Code`），空白分词后各词 AND；字面命中 6（前缀 +1，仅折叠命中 4），整句相等 +12、子串 +5、折叠 +3。`--deep` 追加摘要（2）与消息（每条 1，封顶 3）。查询可用 `agent:` / `@agent:title` 前缀收窄来源，`--source` 接受别名或标签（`claude`、`Claude Code`、`agy`、`wb`）。子代理与归档轻微降权；同分按 `updated_at` 倒序。

每条命中带 `match`：`exact` / `title` / `folded` / `deep` / `recent`。严格匹配为空时：查询本身是来源名或标签（如 `codex`、`claude code`）先按来源列出最近会话（`source`）；否则用 `fuzzy_score`（折叠子串 + 词级编辑距离/序列相似度，阈值 0.62，偏短标题）给出“你是不是想找”建议（`fuzzy`），只作提示、不自动解析为引用。

## 引用解析

`agent:标题` 的 `agent` 映射：

| 别名 | 来源 |
|---|---|
| `claude` | `claude-code` |
| `codex` | `codex` |
| `agy` / `antigravity` | `antigravity-app` + `antigravity-cli` |
| `qoder` / `workbuddy` / `kiro` / `grok` / `zcode` / `opencode` / `trae` / `cursor` | 同名来源 |
| `deepseek` / `dsh` | `deepseek-harness` |

- 来源名、别名与展示标签均可作前缀（大小写、空格/连字符不敏感，如 `Claude Code:标题`=`claude-code:标题`）：规范化来源名先按精确 key 查，未命中再按标题查。
- 标题匹配顺序：忽略大小写与空格的完全相等 → 字面子串（含 `session_id` 前缀）→ 折叠子串（忽略空格/连字符）→ 取最近更新；同名多条时在结果中标注数量与所用 key。
- 未命中时检查墓碑（返回“已删除”），否则按 `fuzzy_score` 返回相近候选（无相近项时回退同来源最近会话，供 `get`/Hook 提示）。
- 完整 key（`claude-code:<session_id>`）永远按精确 key 解析，用于同名场景。
- `@` 文本抽取正则支持 `@alias:title`、`@"alias:title with spaces"` 与带空格的来源标签 `@"Claude Code:title"`；只接受已知别名/来源名，最多 3 个引用/条消息。

## 同步算法（`sync`）

1. 对每个适配器调用 `probe()`；不可用来源跳过，不触发删除。
2. 读取已索引的 `key -> fingerprint`（`--full` 时视为空）。
3. 适配器列出候选：
   - 指纹相同：只 `touch(last_seen, source_path)`，不读正文；同一来源的 `touch` 合并为一次 `executemany`。
   - 指纹变化或新会话：解析正文并 `upsert`（覆盖该会话的全部消息）。
4. 每个来源的 upsert/touch 在单个事务内提交（失败回滚该来源），避免逐会话 commit；若该来源扫描成功，则对“本次未见到的既有 key”执行删除：清理 `messages`/`sessions`，写入 `tombstones`。
5. 更新时间戳 `last_sync`；`--full` 或空索引首次同步成功后同时更新 `last_full_sync`。

删除判定只在来源可用且扫描未抛异常时执行，避免磁盘暂时不可用导致索引被清空。

## 历史持久化与更新策略

- 索引是持久的本地 SQLite 数据库 `~/.session-ref/index.db`（`SESSION_REF_HOME` 可覆盖）：保存历史会话元数据、摘要与每条最多 4000 字符的脱敏片段；重启或后续运行直接复用，不重复全量解析。
- **首次（空索引）**：同步完成建库（本机 847 条会话约 11–13s，取决于会话量与来源）；这是唯一一次前台全量等待。
- **之后增量**：按指纹只解析新增/变化的会话，未变会话只批量更新 `last_seen`（本机热增量约 1s）。
- **全量异步**：`SessionStart`（或带 `@` 的消息）发现距 `last_full_sync` 超过 24 小时（`FULL_SYNC_TTL`）时，派生 detached 进程执行 `sync --full --background` 并立即返回；子进程取得锁后再次确认到期才重建。`SESSION_REF_BACKGROUND=0` 可关闭派生（测试用）。
- **并发保护**：`~/.session-ref/sync.lock` 跨进程文件锁（Windows `msvcrt` / POSIX `flock`）。后台全量持锁时，前台 `maybe_sync` 与 Hook 增量直接跳过，继续使用已有历史索引；手动 `sync` 最多等待 30 秒，后台模式等待 5 秒。
- `SessionStart` 只做陈旧增量（`max(--ttl, 300)` 秒）并调度后台全量；`UserPromptSubmit`/`PreInvocation` 默认 60 秒增量（`--ttl`），消息无 `@` 时完全不接触索引。

## 实时性语义

- `get` 与 Hook 都调用 `load_live_session()`：按 key 找到来源适配器 `load()` 直接读源；解析成功即覆盖索引并标记 `index_updated`。
- 源端已无此会话：判定删除，写入墓碑，返回退出码 2（Hook 注入“已删除，不可用”）。
- 自动增量同步节流：CLI 查询类命令 300 秒；Hook 的 `SessionStart` 300 秒、`UserPromptSubmit`/`PreInvocation` 默认 60 秒（`--ttl`）。
- Hook 仅在消息中出现 `@agent:标题` 时才触发刷新与注入；解析未命中时会额外同步一次再重试（覆盖刚新建的会话，拿不到锁则跳过）。
- `sync --full` 忽略指纹缓存重建全部内容，用于升级后或怀疑索引损坏时；日常全量重建由 Hook 在后台异步调度，不阻塞客户端启动。

## Hook 三端差异

解析、标题匹配、回源读取、脱敏与上下文渲染共用 `session_ref_hook.py`；各端只差配置位置、事件名与输出 JSON：

| 项目 | Claude Code | Codex | Antigravity |
|---|---|---|---|
| 配置位置 | `~/.claude/settings.json` 的 `hooks` | `~/.codex/hooks.json`（或 `config.toml` 的 `[hooks]`） | `~/.gemini/config/hooks.json`（或工作区 `.agents/hooks.json`） |
| 结构 | 事件 → matcher 组 → `hooks[]` | 同 Claude Code | 命名钩子组 → 事件 → 扁平 handler 数组（工具事件才分组） |
| 注册事件 | `SessionStart`、`UserPromptSubmit` | `SessionStart`、`UserPromptSubmit` | `SessionStart`、`PreInvocation` |
| 输入提示词字段 | `prompt` | `prompt` | `lastUserInput` |
| 注入输出 | `hookSpecificOutput.additionalContext` | 同 Claude Code | `injectSteps[].ephemeralMessage` |
| 生效前提 | 配置自动生效 | 需 `/hooks` 审核并信任（按命令哈希记录） | 插件/全局配置加载即可用 |
| 去重 | 每次提交只触发一次 | 每次提交只触发一次 | `PreInvocation` 每次模型调用都触发，用 `hook_state.json` 按 `conversationId + 提示哈希` 去重 |

Command 由 `install-hooks` 按客户端解析脚本路径后写成绝对路径：优先使用该客户端 skills 目录中的已安装副本（Claude 仅 `~/.claude/skills/session-ref`，不扫描 `.agents`；Codex `~/.agents/skills/session-ref`；Antigravity 优先 `~/.gemini/config/skills/session-ref`，其次 `~/.agents/skills/session-ref`），未找到已安装副本时回退到当前运行的脚本并打印警告。通过软链安装时保留软链入口路径，不解析为仓库真实路径；移动仓库或更换 Python 后才需重跑安装。`--dry-run` 仅打印预览，已有配置中的 token/key/secret 字段会打码。安装只合并/移除本技能的 handler，保留用户已有 Hook；配置文件不是合法 JSON 时拒绝写入并报错。

## 旧版 `.chatref` 镜像清理

- 旧版通过 `mirror` 生成 `.chatref/*.md`（带 `session_ref: 1` front matter）。该模式已停止，`clean --mirror` 只删除带标记的文件，用户自建文件保留。
- `get` 仍兼容传入旧镜像路径（读取 front matter 的 `key`）。

## 项目识别

- `project_path` 规范化为正斜杠、盘符大写、去 `file://` URI 并做 URL 解码；`project_key` 为小写化结果，用于跨来源匹配。
- Antigravity 取 `workspace_uris` 首项；Claude Code / Qoder / Codex / WorkBuddy / ZCode / OpenCode / Kiro 取 `cwd` / `directory` / `workspaceDirectory`，DeepSeek Harness 取会话头 `cwd`；Trae memory 与 Cursor 从编码过的目录名回推，无法可靠回推时保留空路径并显示“未标注”。

## 已知限制

- Antigravity 未进入 FTS 的会话只能提取用户输入与预览，助手正文可能缺失；FTS 覆盖的会话可获得 `agent_body`。
- Trae IDE 加密库不解析，memory 摘要是 `kind=digest`，不是原始逐字对话。
- 会话格式属于客户端内部实现，客户端升级可能改变字段；适配器对单行/单表容错，但需以 `status` 的 warning 与 `tests/test_session_ref.py` 回归为准。
- DeepSeek Harness 默认 zstd 压缩会话：解码依赖 Python 3.14+、`zstandard` 或系统 `zstd` 命令；缺失时该来源报 warning 并保留旧索引，其余来源不受影响。OpenCode 同时存在 v2 与旧表时按会话 id 取新版，旧表仅补充 v2 未覆盖的会话。
- 跨平台复制到其他系统后，旧索引中的绝对路径可能失效；换机建议 `clean --index` 后 `sync --full`。
- 标题包含空格时需用引号形式 `@"agent:title"`；未加引号时只取第一个词，可能命中多条或最近一条。

## 扩展新来源

1. 在 `session_ref_adapters.py` 新增 `Adapter` 子类，实现 `probe()`、`iter_sessions(known)`、`load(session_id, stored)`。
2. 指纹必须仅由廉价元数据计算；未变化时返回 `self._minimal(...)`，变化时返回 `self._result(...)`。
3. 在 `SOURCE_LABELS` 与 `AGENT_ALIASES`/`SOURCE_ALIASES` 登记别名，并在 `build_adapters` 的类列表中加入。
4. 在 `references/sources.md` 补充路径与限制，在 `tests/test_session_ref.py` 增加 fixture 测试。
5. 读取 SQLite 时统一使用 `_SqliteSnapshot`，不要直接打开源库。

## 验证

在仓库根目录运行：

```bash
python3 -B -m unittest tests.test_session_ref -v
```

覆盖：13 类来源解析（含 OpenCode v1/v2 合并与 DeepSeek Harness 明文/zstd）、标题搜索（大小写/折叠/多词/前缀/别名/模糊建议）与 `--deep` 过滤、`agent:标题` 解析、实时回源刷新、源端删除与墓碑、旧版 `.chatref` 清理与归档、未变更增量统计、Claude/Codex/Antigravity Hook 注入与去重、三端 Hook 安装幂等与卸载、路径与脱敏工具、ZCode/OpenCode 指纹稳定性与增量更新。
