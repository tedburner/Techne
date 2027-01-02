# 长文分块工作流（长文强制执行）

使用 `~/.techne/article-translate/` 下的独立工作目录保存中间产物（`TECHNE_HOME` / `ARTICLE_TRANSLATE_HOME` 可覆盖；省略 `<work_dir>` 运行 `init` 或 `split` 时自动创建，也可显式传入路径）：

- **A1 术语表与难点分析** `glossary.md`：记录 `style`、`audience`、`country`、反复出现的术语映射（每行 `原文 → 译名`，可附 `| 别名: 简称, 变体` 与 `| 禁用: 误译1, 误译2`），以及全篇需统一的**隐喻/习语译法**与**背景理解难点**。
- **A2 确定性切块**：用脚本在标题、段落、表格与代码块边界切分（自动分离可选的 YAML Frontmatter 到 `frontmatter.md`，永不拆断代码块或孤立标题，并自动初始化安全清理标记与 `chunks.md`）：
  ```text
  python "<skill-dir>/scripts/translate_helper.py" split "<source_file>" "<work_dir>"
  ```
- **A3 逐块精译（含双向跨块语境与术语回流）**：
  - 若存在 `frontmatter.md`，按[主流程](../SKILL.md)第 4 节规则译出 `frontmatter.t2.md`。
  - 每块优先运行 `next` 子命令获取当前待译块、上一块末尾 2–3 句只读语境（`prev_context`）、下一块开头 2–3 句只读语境（`next_context`）及仅在本块命中的术语子集（`matched_glossary`），避免整块重读相邻全文或全量术语表：
    ```text
    python "<skill-dir>/scripts/translate_helper.py" next "<work_dir>"
    ```
  - 结合 `prev_context` 与 `next_context` 确保代词指代（如 `this approach`、`it`）与段间承上启下自然衔接，不重复输出上文，也不提前翻译下文。
  - 翻译过程中若新发现反复出现的专有名词或核心概念，顺手追加到 `glossary.md`，后续调用 `next` 时会自动命中注入，避免后文译法漂移。
  - 每块在思考内出初稿，写出 `chunk-NN.reflection.md`（四维反思要点，不复制整段初稿）与 `chunk-NN.t2.md`（精稿），逐块推进直至 `completed = true`。
- **A4 确定性拼接**（自动按数字序拼接并在开头合入 `frontmatter.t2.md`；用户要求双语对照时追加 `--bilingual`）：
  ```text
  python "<skill-dir>/scripts/translate_helper.py" merge "<work_dir>" "<output_file>"
  ```
- **A5 确定性校验与按块定位**：
  ```text
  python "<skill-dir>/scripts/translate_helper.py" verify "<source_file>" "<output_file>" --glossary "<work_dir>/glossary.md"
  ```
  `technical` / `academic` 文体可追加 `--strict-paragraphs`；若用 `merge --bilingual` 生成双语对照稿，校验时追加 `--bilingual`（或先用 `impact` 校验纯译文块）。若报错（标题数、代码块数、公式/脚注、配图数、Frontmatter、占位符、URL 次数或术语不一致），或中途修改了 `glossary.md` 需定位受影响块，运行 `impact` 子命令精准找出待修的 `chunk-NN.t2.md`：
  ```text
  python "<skill-dir>/scripts/translate_helper.py" impact "<work_dir>" --glossary "<work_dir>/glossary.md"
  ```
  仅修正对应块的 `chunk-NN.t2.md`，重新执行 `merge` 与 `verify` 直到通过。
- **A6 清理与交付**：
  - 交付前清理临时草稿目录（用户明确要求保留草稿时跳过）：
    ```text
    python "<skill-dir>/scripts/translate_helper.py" cleanup "<work_dir>"
    ```
  - 按步骤 1 判定的 `delivery` 模式交付（`inline` 输出全文，`file` 输出文件链接、校验摘要与可选配图本地化提示）。
- **断点续做**：若中途中断，直接运行 `next` 子命令从第一个缺失的 `chunk-NN.t2.md` 继续，不重复翻译已完成块。
- **无 Python / 脚本不可用兜底**：若当前环境无法运行脚本，按标题/段落边界手工分块并自行维护 `glossary.md`，交付前对照[主流程](../SKILL.md)第 4 节「翻译红线」逐项人工核对标题、代码块、占位符、URL、配图与术语一致性，并在文件交付摘要中注明「未运行脚本校验」。
