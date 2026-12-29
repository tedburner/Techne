---
name: session-ref
description: 跨客户端检索并引用本地历史会话（Antigravity、Claude Code、Codex、Qoder、WorkBuddy、Kiro、Grok、ZCode、Trae、Cursor），支持技能模式与 .chatref 镜像的 @ 引用；读取时回源实时校验，只读、不联网、源删即删。
---

# Session Ref — 跨客户端会话引用

把其他 AI 客户端里聊过的结论带进当前对话：按关键词全局搜索，或通过 `.chatref/` 镜像在输入框用 `@` 选中会话，再回源读取实时正文。

## 边界与红线

- **只读源数据**：对宿主会话库只读，不写回、不删除、不改归档状态；WAL 活跃库先复制快照再读，避免锁库。
- **不联网**：只读本机当前用户目录；不调用任何平台 API，不读取浏览器凭据。
- **源删即删**：源端删除的会话从索引与镜像中移除并留无正文墓碑；回源发现已删时直接回复“已删除”，不复述旧镜像。
- **索引不存完整正文**：索引仅保留元数据、定位摘要与截断片段（每条最多 4000 字符），完整内容每次 `get` 回源读取。
- **不覆盖范围**：ChatGPT / Work 云端会话不纳入；Trae IDE 的加密会话库不解析，只索引其 memory 摘要（`kind=digest`），不得把摘要冒充逐字原文。
- **格式会漂移**：会话存储属于各客户端内部实现，解析失败时保留其他来源并显式报告，不猜测、不编造。
- **输出脱敏**：返回前统一对 token、密钥、口令做 `[REDACTED]` 替换；引用时保留来源、会话 key 与时间。

## 前置条件

- Python 3.9+（仅标准库），主脚本：`scripts/session_ref.py`，来源适配器：`scripts/session_ref_adapters.py`。
- 索引默认在 `~/.session-ref/index.db`，可用环境变量 `SESSION_REF_HOME` 覆盖（测试或迁移时用）。
- 若本机没有 Python：无法运行索引与回源，不得跳过实时校验；只能告知用户需安装 Python，或手工读取对应源文件并在回复中说明未运行脚本校验。

## 工作流程

### 1. 先同步（调用开始时执行一次）

运行：

```bash
python3 -B <skill-dir>/scripts/session_ref.py sync
```

- 默认增量同步全部来源，并为**当前工作区**生成 `.chatref/` 镜像；跨项目引用才加 `--all-projects`。
- 首次或索引损坏用 `sync --full`；只想更新索引加 `--no-mirror`。
- 后续 `search` / `projects` / `timeline` / `mirror` 默认在距上次同步超过 5 分钟时自动增量同步；`get` 不回源全量，直接实时读单条会话。

### 2. 技能模式（`/session-ref` 或自然语言）

1. 提炼关键词（支持中文子串与多词 AND），执行 `search "<关键词>" --limit 8`。搜索默认全局、跨项目；可用 `--source`、`--project`、`--since`、`--until`、`--include-archived`、`--include-subagents` 收窄。
2. 将候选交给宿主选择器让用户确认，不要擅自挑一条就当作用户指的会话：
   - Claude Code：`AskUserQuestion`；Antigravity：`ask_question`；Codex：`request_user_input`。
   - 无交互控件时，输出编号候选列表（标题、来源、项目、更新时间、key），等待用户回复编号。
3. 对选中的 key 执行 `get <key>`（可加 `--max-chars 6000` 控制长度），基于返回内容回答。
4. 引用时用 `> 引用自 <来源标签> · <key> · 更新于 <时间>` 标注；跨平台结论并列呈现，不要合并成单一来源。

### 3. `@` 镜像模式（`.chatref/*.md`）

1. 用户 `@` 了 `.chatref/` 下的文件（或提到镜像标题）时，先读取该文件头部的 `key:` 字段。
2. **必须**执行 `get "<key>"`（也可直接 `get <镜像路径>`），以源端当前内容为准；镜像文件只提供定位摘要，不是正文。
3. 若 `get` 以退出码 2 结束并提示“已删除”，直接告知该会话已从源端删除，不引用文件中的旧摘要。
4. 若镜像列表没有目标会话：重新跑 `sync`（或 `mirror`），再让用户重新输入 `@` 选择；不要伪造 chip。
5. 镜像文件名保持稳定（日期-来源-标题-短哈希），标题变化不重命名；删源后镜像由同步自动清理。`.chatref/` 建议加入项目 `.gitignore`。

### 4. 跨项目、跨平台分析

- `projects`：列出所有项目及来源分布；`timeline --project <路径片段>`：按时间合并同一项目的多平台会话。
- 需要对比“同一问题在不同客户端的结论”时，先 `search` 再分别 `get`，按时间线列出各自来源与结论，指出冲突与最后更新时间。
- 项目归属来自各客户端记录的 `cwd` / `workspace_uris` / `project_id`；无项目信息的会话（如 Kiro 未绑定工作区）归为“未标注”，不要猜归属。

## 命令速查

| 命令 | 用途 | 常用参数 |
|---|---|---|
| `sync` | 增量扫描、清理源端已删项、刷新 `.chatref` | `--full` `--all-projects` `--no-mirror` `--source <src>` `--json` |
| `search "<词>"` | 全局搜索会话 | `--limit N` `--source` `--project` `--since` `--until` `--include-archived` `--include-subagents` `--json` |
| `get <key/ID/镜像路径>` | 回源实时读取单条会话 | `--max-chars 0` `--roles user,assistant` `--json` |
| `mirror` | 重新生成当前工作区 `.chatref` | `--all-projects` |
| `projects` | 按项目聚合统计 | `--limit N` `--json` |
| `timeline` | 跨平台会话时间线 | `--project` `--query` `--limit N` |
| `status` | 来源可用性、路径、索引与警告 | `--json` |
| `clean` | 清理插件自有数据 | `--mirror`（默认） `--index` `--tombstones` |

通用参数：`--cwd <路径>` 指定工作区；`--source` 可重复；`--json` 输出机器可读结果。

## 返回格式

- 搜索结果（文本）：编号列表，每项含标题、`key`、来源、项目、更新时间、摘要片段；无结果时提示可 `sync --full` 或放宽条件，不要编造。
- `get` 摘要（文本）：标题与元信息（来源、key、项目、时间、消息数、回源状态）后按角色分段输出消息；超限时截断并提示 `--max-chars 0`。
- 机器可读结果统一用 `--json`，字段与索引结构见 `references/design.md`。
- 引用块固定格式：> 来源：<source_label> (`<key>`) · 更新于 <YYYY-MM-DD HH:MM>

## 删除、归档与更新语义

- **删除**：增量同步按来源比对清单，消失的会话删除索引消息、写入无正文墓碑；`get` 回源发现消失时立即清理对应镜像并返回退出码 2。
- **归档**：归档会话（Codex `archived_sessions`、Antigravity archived 标记等）默认不出现在搜索与镜像中，`--include-archived` 可查。
- **回退/压缩/改写**：指纹包含消息数、更新时间或文件 stat，条数变少或指纹变化即整条重解析并覆盖，不做只追加。
- **增量**：文件型来源按 `size:mtime_ns` 跳过未变文件；SQLite 来源按会话级 `updated/count` 指纹只解析变化会话。
- **自有数据**：只管理 `~/.session-ref/` 与带 `session_ref: 1` 标记的 `.chatref/*.md`；`clean --mirror` 不碰用户自己放进 `.chatref` 的文件。

## 故障与降级

| 现象 | 处理 |
|---|---|
| `status` 显示某来源“未发现” | 该客户端未安装或路径不同；跳过该来源继续其他来源，可提示用环境变量覆盖根目录（见 `references/sources.md`） |
| 某来源扫描 warning / 解析失败 | 保留其余来源结果；告知用户该来源可能升级导致格式变化；不要重试写源库 |
| Trae 只有摘要型结果 | 说明 IDE 会话库加密，当前仅索引 memory 摘要；原文需用 Trae CLI 或手动导出 |
| 搜索无结果 | 先 `sync --full`；仍无结果则如实说明未找到，可 `projects` / `timeline` 辅助排查 |
| 索引损坏 | `clean --index` 后重新 `sync --full` |

## 参考文档

- 各来源路径（Windows / macOS / Linux）、格式与限制：`references/sources.md`
- 索引模型、同步算法、镜像格式与测试：`references/design.md`
