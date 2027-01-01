# Techne

Techne（古希腊语 τέχνη，技艺）——个人 Agent 工具仓库，适用于 Claude Code / Codex / Antigravity，用于统一存储、维护和备份自定义技能、规则、脚本与多端插件配置。

## 技能列表

| 技能名称 | 命令 | 说明 |
|----------|------|------|
| <img src="docs/logo/git-commit.png" width="28" height="28" align="center" alt=""> Git Commit 生成器 | `/git-commit` | 一次采集分支、差异、冲突与脱敏风险位置，按 Gitmoji、Jira 或仓库规范拟稿，支持单号推断、四选一确认、预授权提交推送及本地与 PR/MR 合并 |
| <img src="docs/logo/repo-architecture-flow.png" width="28" height="28" align="center" alt=""> Repo 架构图生成器 | `/repo-architecture-flow` | 单次扫描收集多语言证据，支持 7 类图型和双主题，校验 SVG 与可编辑 Draw.io 的布局、标签和有向边 |
| <img src="docs/logo/tech-graph.png" width="28" height="28" align="center" alt=""> Tech Graph 技术图谱生成器 | `/tech-graph` | 将技术文章、工具清单和选型资料绘制成信息图，支持 7 种布局、3 种主题，输出 SVG 与高清 PNG |
| <img src="docs/logo/autopilot.png" width="28" height="28" align="center" alt=""> Autopilot 自主推进 | `/autopilot` | 按验收目标限轮实施、验证与返工，支持检查点恢复，按需复用 Shipyard、Maestro 和 Git Commit |
| <img src="docs/logo/shipyard.png" width="28" height="28" align="center" alt=""> Shipyard 技术方案流程 | `/shipyard` | 独立方案按轻量设计或 HLD/LLD 分阶段实施，区分本地与外部验收，支持就绪任务查询、回链校验、检查点恢复和归档 |
| <img src="docs/logo/s3-upload.png" width="28" height="28" align="center" alt=""> S3 文件上传 | `/s3-upload` | 预览并核对 COS、OSS、S3 或 R2 上传计划，检查敏感文件和覆盖风险，生成 Markdown 链接并按授权删除单个对象 |
| <img src="docs/logo/article-translate.png" width="28" height="28" align="center" alt=""> 文章精译工作流 | `/article-translate` | 定调初稿、四维审校与精稿校验，支持长文分块续译、术语一致性检查、超长文按文件交付与临时目录清理 |
| <img src="docs/logo/minesweeper.png" width="28" height="28" align="center" alt=""> Minesweeper 项目扫雷器 | `/minesweeper` | 只读评估交付风险，支持快速、全量、差异、专项审查和历史复核，按证据分级并给出整改建议 |
| <img src="docs/logo/janitor.png" width="28" height="28" align="center" alt=""> Janitor 项目清道夫 | `/janitor` | 开发与交接收尾，清理代码残留与局部技术债，同步文档和项目规则，支持跨目录盘点、记忆整理、只读审计与授权清场 |
| <img src="docs/logo/maestro.png" width="28" height="28" align="center" alt=""> Maestro 指挥家 | `/maestro` | 跨平台编排多模型 CLI 协作与编码派活，内置 5 大原生后端与 ACP 协议，支持场景会诊、Lanes 路由、多阶段派活、工作区隔离与主控验收 |
| <img src="docs/logo/session-ref.png" width="28" height="28" align="center" alt=""> Session Ref 会话引用 | `/session-ref` | 跨客户端按标题搜索并引用本地历史会话，以 `agent:标题`（如 `claude:hello`）展示；支持技能入口与 Claude Code / Codex / Antigravity Hook 自动解析 `@agent:标题`，只读回源，支持歧义提示、历史索引脱敏、一次性迁移与空文件保护 |
| <img src="docs/logo/token-usage.png" width="28" height="28" align="center" alt=""> Token Usage 用量汇总 | `/token-usage` | 汇总本机各 AI 客户端的 token 用量，按客户端、模型、会话、项目与日期输出报表和本地看板，支持技能调用与读取分析、按轮次刷新、ACP 去重与定价覆盖率，可安装为全局 CLI 命令 |

---

## 安装方式

### 方式一：发给 Agent 自动安装（推荐）

把下面这句话发给能执行本地命令的 Agent。可以一次选择多个客户端，也可以直接在提示词中指定范围。

> 请按 https://github.com/tedburner/techne 的 README「Agent 安装流程」帮我安装 Techne。先让我选择客户端和安装内容，确认计划后再写入。

**指定范围的示例**

> 请按 https://github.com/tedburner/techne 的 README「Agent 安装流程」，只给 Claude Code 和 Codex 安装 `session-ref`，只为 Codex 启用 Hook，不安装 Rules。

#### Agent 安装流程

1. **检测并选择客户端**。复用本地仓库或克隆到新目录，在根目录运行 `python -B scripts/installer.py --detect --json`。列出可选目标和检测结果，允许多选或手动指定。沿用用户已指定的范围。
2. **选择安装内容**。可选全部或指定技能、常驻 Rules 和 Session Ref Hook。单独确认哪些客户端需要 Hook，默认跳过 Rules 和 Hook。
3. **预览并确认**。将选择转换为下方参数，先执行 `--dry-run --json`，展示目标目录、更新范围、共享目录影响和冲突。遇到同名未托管目录或本地修改时，保留原文件并报告。
4. **执行并核验**。用户确认后保持相同范围，将 `--dry-run` 换为 `--yes`。再用 `--status --json` 核对，报告结果和仍需用户操作的事项。Codex 首次使用 Hook 需在 `/hooks` 中审核并信任。

上例的预览命令如下。终端和 Agent 使用同一套安装参数。

```bash
python -B scripts/installer.py --harness claude codex --skills session-ref --hooks codex --dry-run --json
```

### 方式二：终端安装

需要 Python 3.9+，安装器只使用标准库。克隆仓库或解压发布 ZIP 后，从根目录运行对应入口。没有 Python 时，可按下方手动复制技能，依赖 Python 的脚本和 Hook 仍需安装解释器。

**Windows PowerShell**（无需 Git Bash）

```powershell
.\install.ps1
```

**macOS / Linux**

```sh
sh install.sh
```

无参数运行可按编号或名称多选，最后确认写入。也可直接指定范围。下列示例在 PowerShell 中把 `sh install.sh` 换成 `.\install.ps1` 即可。

```sh
# 检测客户端及可用技能、规则
sh install.sh --detect

# 预览向所有已检测到的客户端安装全部技能
sh install.sh --harness all --dry-run

# 只给 Codex 安装 session-ref 和对应 Hook，执行前仍会确认
sh install.sh --harness codex --skills session-ref --hooks

# 只安装指定规则
sh install.sh --harness claude antigravity --rules anti-patterns
```

| 安装目标 | `--harness` | 默认技能目录 |
|---|---|---|
| Antigravity | `antigravity` | `~/.gemini/config/skills/` |
| Claude Code | `claude`（兼容 `claude-code`） | `~/.claude/skills/` |
| Codex（CLI、ChatGPT 桌面端的 Codex 模式、IDE） | `codex` | `~/.agents/skills/` |

- `--harness all` 安装时只选检测到的客户端。仅指定客户端时安装全部技能。指定了任意组件开关时，仅处理选中的组件。
- `--skills` 后跟一个或多个技能名，或 `all`。`--rules` 单独使用表示全部规则，也可以列出规则名。
- `--hooks` 默认面向本次选择的所有客户端，也可指定其子集。每个目标都需已安装 `session-ref` 或在本次同时安装。安装目标不会限制可检索的会话来源。
- Antigravity 也能发现 Codex 的 `~/.agents/skills/`，不会因此自动启用 Hook。路径覆盖、配置差异见 [客户端适配说明](docs/harness/README.md)。
- `--dry-run` 只预览。非交互运行或使用 `--json` 时写入必须加 `--yes`。即使指定 `--yes`，存在冲突也会停止。

#### 查询、更新与卸载

```sh
# 核对托管项目的版本、路径和本地改动
sh install.sh --status

# 使用当前仓库或解压包的内容更新，先预览
sh install.sh --update --dry-run

# 仅迁移或更新已托管的技能路由规则，预览无冲突后将 --dry-run 换成 --yes
python -B scripts/installer.py --update --rules skill-routing --dry-run

# 仅卸载 Codex 下的 session-ref 和对应的托管 Hook
sh uninstall.sh --harness codex --skills session-ref
```

Windows 卸载用 `.\uninstall.ps1`。更新或卸载不指定范围时处理所有托管项目。安装记录保存在 `~/.techne/manifest.json`，包含版本、路径和文件校验值。手动安装的旧副本不会自动接管。卸载保留用户新增的文件、无关配置和会话索引。

`my-skills-routing` 已更名为 `skill-routing`。旧参数仍可用。安装或更新这条规则时，安装器会自动迁移已托管的旧文件或 Codex 规则块。旧内容被修改或新旧名称冲突时，安装器会保留原状并提示冲突。

如果 Antigravity 的 Hook 使用 Codex 的共享副本，卸载该副本前需要先处理依赖它的 Hook。可用 `sh uninstall.sh --harness antigravity --hooks --dry-run` 单独预览。仅卸载 Antigravity 的技能不会移除独立安装的共享 Hook。

如需从指定版本的 ZIP 安装，见 [发布包校验](docs/harness/README.md#发布包校验)。

### 方式三：作为 Plugin 安装（Claude Code / Antigravity / Codex）

本仓库通过 `VERSION` 单一事实源生成多端 Plugin 清单（详见 [跨客户端适配说明](docs/harness/README.md)）：

- **Antigravity**：`agy plugin install https://github.com/tedburner/techne`
- **Claude Code**：添加本仓库 Marketplace（`.claude-plugin/marketplace.json`），支持整包 `my-skills` 或单技能 `my-skills-<技能名>`（仓库已更名，插件包名沿用旧名以兼容已安装用户）
- **Codex**：通过 `.agents/plugins/marketplace.json` 与 `.codex-plugin/plugin.json` 加载

### 方式四：手动安装技能

克隆仓库后，将整个 `skills/<技能名>` 复制或软链到 [终端安装](#方式二终端安装) 表格中的默认技能目录。技能路由与消歧见 [skills/RESOLVER.md](skills/RESOLVER.md)。

```text
git clone https://github.com/tedburner/techne.git
```

Codex 和 Antigravity 也支持项目级 `.agents/skills/`。Claude Code 不扫描 `.agents/`，请使用 `.claude/skills/`。Antigravity 遇到同名技能时优先使用 `~/.gemini/config/skills/`。

### 手动安装时可选的 Session Ref Hook（`@agent:标题` 自动引用）

下方命令适用于手动安装的副本。通过统一安装器托管的 Hook 和 Rules 请继续使用统一入口管理。手动复制技能不会写入 Hook。请先装好技能，再选择需要自动引用的客户端。脚本会按客户端解析各自的已安装副本路径，找不到时回退到当前脚本并警告。

| 客户端 | 需安装到 | Hook 写入位置 |
|--------|----------|---------------|
| Claude Code | `~/.claude/skills/session-ref/` | `~/.claude/settings.json` |
| Codex | `~/.agents/skills/session-ref/` | `~/.codex/hooks.json` |
| Antigravity | `~/.gemini/config/skills/session-ref/`（优先）或 `~/.agents/skills/session-ref/` | `~/.gemini/config/hooks.json` |

以下命令在仓库根目录运行，以 Codex 为例。多选时分别使用 `claude`、`codex` 或 `antigravity`，只有明确选择全部三端时才使用 `--client all`。省略 `--client` 也会选中全部三端。

```bash
python -B skills/session-ref/scripts/session_ref.py install-hooks --client codex --dry-run
```

确认脚本路径和预览内容后，执行安装。

```bash
python -B skills/session-ref/scripts/session_ref.py install-hooks --client codex
```

如需卸载，只移除该客户端的 Session Ref Hook。

```bash
python -B skills/session-ref/scripts/session_ref.py install-hooks --client codex --uninstall
```

- 安装幂等，保留已有 Hook 与其他配置；配置文件不是合法 JSON 时拒绝写入；`--dry-run` 会打码已有配置中的密钥。
- Codex 首次使用需在 `/hooks` 中审核并信任；Antigravity 默认写全局 Hook，如只需单工作区生效，可把同名配置放入 `<workspace>/.agents/hooks.json`。
- 索引保存在 `~/.techne/session-ref/index.db`（SQLite，`TECHNE_HOME` 可改根目录；首次运行一次性备份迁移旧 `~/.session-ref/index.db`，保留旧文件。清理新索引后不会再次导入）：首次同步建立历史，之后只做增量；启动时若距上次全量超过 24 小时，会在后台异步重建，不阻塞客户端打开。
- 升级时请复制整个技能目录，保留所有脚本和来源模块。首次打开旧索引会清空派生会话与消息并重新脱敏墓碑，下一次同步从本地来源重建。更新已有 Hook 命令前先预览并确认，Codex 可能需要重新信任。

### 查看用量与技能分析

仓库内运行以下命令。安装后将路径换成对应技能的脚本位置。

```sh
python -B skills/token-usage/scripts/token_usage.py report --since 30d
python -B skills/token-usage/scripts/token_usage.py report --by skill
python -B skills/token-usage/scripts/token_usage.py report --skill git-commit --json
python -B skills/token-usage/scripts/token_usage.py annual 2026 --out ~/token-2026.html  # 年度报告（自包含 HTML）
python -B skills/token-usage/scripts/token_usage.py serve
python -B skills/token-usage/scripts/token_usage.py install-cli  # 安装全局 token-usage 命令（写入 ~/.local/bin）
```

看板可切换「用量总览」和「技能分析」。技能页分别统计明确调用与技能文件读取，按客户端和活跃日查看使用情况。同轮多技能和仅语义推断的轮次不分配 token。详见[统计口径](skills/token-usage/references/metrics.md)。首次升级会重新分析本地日志，源文件不可用时保留历史数据。

### 手动安装时可选的跨技能 Rules

`rules/` 目录提供可选的常驻规则（[跨技能通用红线](rules/anti-patterns.md)、[技能路由](rules/skill-routing.md)）。通过旧版手动脚本安装的路由规则，重新运行下方脚本即可迁移。脚本使用 `sha256sum` 或 `shasum` 核对旧版原文，无法核对时保留旧规则。

```bash
bash scripts/setup-rule.sh anti-patterns claude-code      # 或 antigravity / codex
bash scripts/setup-rule.sh skill-routing antigravity     # 或 claude-code / codex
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
