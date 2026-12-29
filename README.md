# Techne

Techne（古希腊语 τέχνη，技艺）——个人 Agent 工具仓库，适用于 Claude Code / Codex / Antigravity，用于统一存储、维护和备份自定义技能、规则、脚本与多端插件配置。

## 技能列表

| 技能名称 | 命令 | 说明 |
|----------|------|------|
| <img src="docs/logo/git-commit.png" width="28" height="28" align="center" alt=""> Git Commit 生成器 | `/git-commit` | 汇总差异、冲突与脱敏风险位置，按 Gitmoji、Jira 或仓库规范拟稿，支持单号推断、四选一确认和独立推送 |
| <img src="docs/logo/repo-architecture-flow.png" width="28" height="28" align="center" alt=""> Repo 架构图生成器 | `/repo-architecture-flow` | 单次扫描收集多语言证据，支持 7 类图型和双主题，校验 SVG 与可编辑 Draw.io 的布局、标签和有向边 |
| <img src="docs/logo/tech-graph.png" width="28" height="28" align="center" alt=""> Tech Graph 技术图谱生成器 | `/tech-graph` | 将技术文章、工具清单和选型资料绘制成信息图，支持 7 种布局、3 种主题，输出 SVG 与高清 PNG |
| <img src="docs/logo/shipyard.png" width="28" height="28" align="center" alt=""> Shipyard 技术方案流程 | `/shipyard` | 独立方案按轻量设计或 HLD/LLD 分阶段实施，区分本地与外部验收，支持进度、回链校验及跨会话恢复和归档 |
| <img src="docs/logo/s3-upload.png" width="28" height="28" align="center" alt=""> S3 文件上传 | `/s3-upload` | 预览并核对 COS、OSS、S3 或 R2 上传计划，检查敏感文件和覆盖风险，生成 Markdown 链接并按授权删除单个对象 |
| <img src="docs/logo/article-translate.png" width="28" height="28" align="center" alt=""> 文章精译工作流 | `/article-translate` | 定调初稿、四维审校与精稿校验，支持长文分块续译、术语一致性检查、超长文按文件交付与临时目录清理 |
| <img src="docs/logo/minesweeper.png" width="28" height="28" align="center" alt=""> Minesweeper 项目扫雷器 | `/minesweeper` | 只读评估交付风险，支持快速、全量、差异、专项审查和历史复核，按证据分级并给出整改建议 |
| <img src="docs/logo/janitor.png" width="28" height="28" align="center" alt=""> Janitor 项目清道夫 | `/janitor` | 开发与交接收尾，清理代码残留与局部技术债，同步文档和项目规则，支持跨目录盘点、记忆整理、只读审计与授权清场 |
| <img src="docs/logo/maestro.png" width="28" height="28" align="center" alt=""> Maestro 指挥家 | `/maestro` | 跨平台编排多模型 CLI 协作与编码派活，内置 5 大原生后端与 ACP 协议，支持场景会诊、Lanes 路由与主控验收 |
| <img src="docs/logo/session-ref.png" width="28" height="28" align="center" alt=""> Session Ref 会话引用 | `/session-ref` | 跨客户端按标题搜索并引用本地历史会话，以 `agent:标题`（如 `claude:hello`）展示；支持技能入口与 Claude Code / Codex / Antigravity Hook 自动解析 `@agent:标题`，只读回源，支持歧义提示、历史索引脱敏与空文件保护 |

---

## 安装方式

### 方式一：发给 Agent 自动安装（推荐）

将下面这段提示词直接发给 Claude Code、Codex、Antigravity 或其他可执行本地命令的 Agent（可按需把「全部技能」改为单个技能名，如 `article-translate`）：

> 请帮我安装 `https://github.com/tedburner/techne` 中的全部技能（或仅安装 `skills/<技能名>`）。先克隆或拉取仓库，按当前客户端对应的 skills 目录安装：Claude Code 用 `~/.claude/skills/`，Codex 用 `~/.agents/skills/`，Antigravity 用 `~/.gemini/config/skills/`（优先）或 `~/.agents/skills/`，通过复制或软链放入。保留我已有的其他技能，遇到同名冲突先向我确认再覆盖；若安装 `s3-upload` 请提示我按需安装 `requirements.txt`；若安装 `session-ref`，请先运行 `install-hooks --client all --dry-run` 给我确认后再安装 Hook。安装完成后核对文件并告诉我安装路径与结果。

### 方式二：作为 Plugin 安装（Claude Code / Antigravity / Codex）

本仓库通过 `VERSION` 单一事实源生成多端 Plugin 清单（详见 [跨客户端适配说明](docs/harness/README.md)）：

- **Antigravity**：`agy plugin install https://github.com/tedburner/techne`
- **Claude Code**：添加本仓库 Marketplace（`.claude-plugin/marketplace.json`），支持整包 `my-skills` 或单技能 `my-skills-<技能名>`（仓库已更名，插件包名沿用旧名以兼容已安装用户）
- **Codex**：通过 `.agents/plugins/marketplace.json` 与 `.codex-plugin/plugin.json` 加载

### 方式三：手动安装技能

克隆仓库后，将 `skills/<技能名>` 复制或软链到对应客户端的 skills 目录即可（路由与消歧见 [skills/RESOLVER.md](skills/RESOLVER.md)）：

```text
git clone https://github.com/tedburner/techne.git
```

| 客户端 | 常见 Skills 目录 |
|--------|-------------------|
| Claude Code | `~/.claude/skills/`（不扫描 `.agents/`） |
| Codex | `~/.agents/skills/`，项目级 `.agents/skills/`（`~/.codex/` 主要用于配置与子智能体） |
| Antigravity | `~/.gemini/config/skills/`（优先）或 `~/.agents/skills/`，项目级 `.agents/skills/` |

Claude Code 必须使用 `.claude/skills/`；Codex 与 Antigravity 共用 `~/.agents/skills/`，同名时 Antigravity 优先 `~/.gemini/config/skills/`。

### 可选：安装 Session Ref Hook（`@agent:标题` 自动引用）

`session-ref` 的 Hook 不会随技能复制自动写入客户端配置，安装好技能后需执行一次安装命令。脚本会按客户端解析各自的已安装副本路径，找不到才回退当前运行脚本并警告：

| 客户端 | 需安装到 | Hook 写入位置 |
|--------|----------|---------------|
| Claude Code | `~/.claude/skills/session-ref/` | `~/.claude/settings.json` |
| Codex | `~/.agents/skills/session-ref/` | `~/.codex/hooks.json` |
| Antigravity | `~/.gemini/config/skills/session-ref/`（优先）或 `~/.agents/skills/session-ref/` | `~/.gemini/config/hooks.json` |

```bash
# 任选一个已安装副本运行；按环境把 python 换成 python3 或 py -3
python -B ~/.claude/skills/session-ref/scripts/session_ref.py install-hooks --client all --dry-run
python -B ~/.claude/skills/session-ref/scripts/session_ref.py install-hooks --client all
# 卸载只移除 session-ref 自己的 Hook 条目
python -B ~/.claude/skills/session-ref/scripts/session_ref.py install-hooks --client all --uninstall
```

- 安装幂等，保留已有 Hook 与其他配置；配置文件不是合法 JSON 时拒绝写入；`--dry-run` 会打码已有配置中的密钥。
- Codex 首次使用需在 `/hooks` 中审核并信任；Antigravity 默认写全局 Hook，如只需单工作区生效，可把同名配置放入 `<workspace>/.agents/hooks.json`。
- 索引保存在 `~/.session-ref/index.db`（SQLite）：首次同步建立历史，之后只做增量；启动时若距上次全量超过 24 小时，会在后台异步重建，不阻塞客户端打开。
- 升级时请复制整个技能目录，保留所有脚本和来源模块。首次打开旧索引会清空派生会话与消息并重新脱敏墓碑，下一次同步从本地来源重建。更新已有 Hook 命令前先预览并确认，Codex 可能需要重新信任。

### 可选：安装跨技能 Rules

`rules/` 目录提供可选的常驻规则（[跨技能通用红线](rules/anti-patterns.md)、[路由提示](rules/my-skills-routing.md)），可通过幂等脚本安装到对应客户端：

```bash
bash scripts/setup-rule.sh anti-patterns claude-code      # 或 antigravity / codex
bash scripts/setup-rule.sh my-skills-routing antigravity  # 非 Claude 宿主推荐
```

---

## 本地检查

在仓库根目录使用 Python 3.9+ 和 Git。按环境将 `python` 换成 `python3` 或 `py -3`。每个技能可单独安装。

```text
make test
# 或分别执行：
python -B scripts/validate_skills.py
python -B scripts/build_metadata.py --check
python -B scripts/package_skills.py --check
python -B -m unittest discover -s tests
```

上述命令依次检查入口字段、客户端元数据、无标签代码块、链接、路由表、`VERSION` 生成漂移、白名单打包覆盖及全部离线回归测试。检查只需标准库，实际云端操作另需安装 [S3 依赖](skills/s3-upload/requirements.txt)。

## 备份说明

本仓库作为个人 Skills 的唯一维护源与备份存储。
