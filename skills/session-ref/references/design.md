# 设计与实现说明

## 架构

```text
输入：技能指令 / @.chatref 镜像
        │
        ▼
session_ref.py（CLI）
  ├─ Store：~/.session-ref/index.db（元数据 + 截断片段 + 墓碑）
  ├─ Mirrors：<workspace>/.chatref/*.md（仅指针与定位摘要）
  └─ session_ref_adapters.py
       ├─ 文件型适配器：Claude Code、Codex、Qoder、WorkBuddy、Kiro、Trae(memory)、Cursor
       └─ SQLite 适配器：Antigravity、Grok、ZCode、Trae CLI（WAL 快照只读）
```

两条入口共享同一索引与取数逻辑：

- **技能模式**：`search` → 宿主选择器 → `get` 回源。
- **`@` 模式**：输入框选中 `.chatref/*.md` → 解析 front matter `key` → `get` 回源。镜像不保存完整正文，因此不存在“镜像过期导致回答过期”的路径。

## 索引数据库

位置：`~/.session-ref/index.db`（`SESSION_REF_HOME` 可覆盖）。默认使用 SQLite 回滚日志模式，不依赖 FTS5——中文按 `LIKE` 子串匹配，多关键词按 AND 组合，避免默认分词器对中文失效。

表结构：

| 表 | 关键列 | 说明 |
|---|---|---|
| `sessions` | `key`（`source:session_id`）、`source`、`session_id`、`title`、`project_key`、`project_path`、`created_at`、`updated_at`、`message_count`、`archived`、`kind`、`fingerprint`、`source_path`、`summary`、`meta_json` | 每会话一行；`kind` 为 `chat` / `subagent` / `digest` |
| `messages` | `session_key`、`idx`、`role`、`text`、`ts` | 用于搜索与摘要片段；`text` 最多 4000 字符并已脱敏 |
| `tombstones` | `key`、`source`、`session_id`、`title`、`deleted_at`、`reason` | 源端删除/回源发现消失后的无正文墓碑 |
| `meta` | `k`、`v` | `schema_version`、`last_sync` 等 |

排序：标题命中权重 6、摘要命中 2、消息命中每条 1（封顶 3）；子代理与归档轻微降权；同分按 `updated_at` 倒序。

## 同步算法（`sync`）

1. 对每个适配器调用 `probe()`；不可用来源跳过，不触发删除。
2. 读取已索引的 `key -> fingerprint`（`--full` 时视为空）。
3. 适配器列出候选：
   - 指纹相同：只 `touch(last_seen, source_path)`，不读正文。
   - 指纹变化或新会话：解析正文并 `upsert`（覆盖该会话的全部消息）。
4. 若该来源扫描成功，则对“本次未见到的既有 key”执行删除：清理 `messages`/`sessions`，写入 `tombstones`。
5. 更新时间戳；默认对当前工作区执行 `mirror`（可用 `--no-mirror` 关闭）。

删除判定只在来源可用且扫描未抛异常时执行，避免磁盘暂时不可用导致索引被清空。

## 实时性语义

- `get` 不依赖索引正文：按 `key`/会话 ID/镜像路径定位，调用适配器 `load()` 直接读源；解析成功即覆盖索引并标记 `index_updated`。
- `get` 发现源端无此会话：判定删除，写入墓碑，删除当前工作区对应镜像文件，返回退出码 2。
- 自动增量同步的节流窗口为 300 秒（`search`/`projects`/`timeline`/`mirror`），可用 `--no-sync` 跳过。
- `sync --full` 忽略指纹缓存重建全部内容，用于升级后或怀疑索引损坏时。

## 镜像格式（`.chatref/*.md`）

- 文件名：`<YYYY-MM-DD>-<source>-<slug>-<sha1(key)前6位>.md`；日期取更新时间，标题变化不重命名。
- 头部 front matter 固定包含：`session_ref: 1`、`key`、`source`、`session_id`、`title`、`project`、`updated_at`、`indexed_at`、`fingerprint`。
- 正文只含标题、回源提示、来源/项目/更新时间与定位摘要，不含完整对话。
- 清理规则：只删除带 `session_ref: 1` 标记且不在期望集合内的 `*.md`；用户自建文件不受影响。
- 范围：默认仅当前工作区 `project_key` 匹配的会话；`--all-projects` 才包含全部项目。归档与子代理默认排除。

## 项目识别

- `project_path` 规范化为正斜杠、盘符大写、去 `file://` URI 并做 URL 解码；`project_key` 为小写化结果，用于跨来源匹配。
- Antigravity 取 `workspace_uris` 首项；Claude Code / Qoder / Codex / WorkBuddy / ZCode / Kiro 取 `cwd` / `directory` / `workspaceDirectory`；Trae memory 与 Cursor 从编码过的目录名回推，无法可靠回推时保留空路径并显示“未标注”。

## 已知限制

- Antigravity 未进入 FTS 的会话只能提取用户输入与预览，助手正文可能缺失；FTS 覆盖的会话可获得 `agent_body`。
- Trae IDE 加密库不解析，memory 摘要是 `kind=digest`，不是原始逐字对话。
- 会话格式属于客户端内部实现，客户端升级可能改变字段；适配器对单行/单表容错，但需以 `status` 的 warning 与 `tests/test_session_ref.py` 回归为准。
- 跨平台复制到其他系统后，旧索引中的绝对路径可能失效；换机建议 `clean --index` 后 `sync --full`。

## 扩展新来源

1. 在 `session_ref_adapters.py` 新增 `Adapter` 子类，实现 `probe()`、`iter_sessions(known)`、`load(session_id, stored)`。
2. 指纹必须仅由廉价元数据计算；未变化时返回 `self._minimal(...)`，变化时返回 `self._result(...)`。
3. 在 `SOURCE_LABELS` 登记标签，并在 `build_adapters` 的类列表中加入。
4. 在 `references/sources.md` 补充路径与限制，在 `tests/test_session_ref.py` 增加 fixture 测试。
5. 读取 SQLite 时统一使用 `_SqliteSnapshot`，不要直接打开源库。

## 验证

在仓库根目录运行：

```bash
python3 -B -m unittest tests.test_session_ref -v
```

覆盖：11 类来源解析、中文搜索与过滤、实时回源刷新、源端删除与墓碑、镜像生成/清理/归档、未变更增量统计、路径与脱敏工具、ZCode 指纹稳定性。
