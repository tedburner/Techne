# 记录与恢复

在同一目标工作区运行。用实际脚本路径替换占位符，Python 3.9+ 可用 `python3` 或 Windows 的 `py -3`。每个目标使用唯一小写运行编号。脚本只记录轮次与证据，不调用模型、不执行任务、不写 Git 引用。

```sh
python "<skill-dir>/scripts/snapshot.py" --root .
python "<skill-dir>/scripts/checkpoint.py" order-42 init --goal "本地订单回归全部通过" --limit 9 --task-limit 3
python "<skill-dir>/scripts/checkpoint.py" order-42 begin --revision 1 --task-id T-3 --task "T-3 复现并修复重复扣款"
python "<skill-dir>/scripts/checkpoint.py" order-42 finish --revision 2 --outcome progress --evidence "订单单测 12 项通过，详见 T-3" --next "集成回归"
python "<skill-dir>/scripts/checkpoint.py" order-42 status
```

- 跨会话接手或启动前先运行 `snapshot.py`（只读派生视图，不修改任何文件），一次汇总 Git 状态、已有 Autopilot 运行、Shipyard 就绪/阻塞清单与 Maestro 活跃工作区。可传 `--shipyard <目录>` 指定方案目录，`--run <编号>` 过滤单次运行。
- 每次写入用上一条结果的 `revision`，冲突时重读，禁止并发接管。开始即占一轮，子任务返工同样计入预算。多任务清单模式传 `--task-id`（配合 `init --task-limit`）隔离单任务轮次与停滞计数，单项连续两轮 `stalled` 只阻塞该项，不锁死其他独立任务。另行记录时间、成本等限制，在每轮开始前核对。只存脱敏摘要与证据索引，不保存凭据、原始日志或授权令牌。
- 记录位于 `~/.techne/autopilot/<工作树标识>/<运行编号>/`（`TECHNE_HOME` / `AUTOPILOT_HOME` 可覆盖，按 `git rev-parse --absolute-git-dir` 哈希隔离不同工作树，同时兼容读取旧版 `.git/techne-autopilot/` 遗留记录）。不会随克隆迁移。Shipyard 管项目进度，Maestro 管实际派活结果。记录不可替代二者，也不能证明工作树内容未变（`status` 会附带 `dirty` 供核对）。
- `progress` 表示验收有可见改善，`stalled` 表示无进展。返回 `ready` 才能开新轮。`done` 表示目标已核验，`limit` 必须停止，不另建编号规避预算。用户暂停用 `paused`，无可推进项用 `blocked`。
- 恢复先读 `snapshot.py` 或 `status`，核对用户当前请求、实际分支、HEAD、未提交改动、工单、在途进程和已发生的外部操作。发现变化先重验。`active` 说明已有轮次未结算，确认原执行者已停止后在原轮收尾，不能再次 begin。对状态不明的推送或合并先查平台。
- 暂停解除、阻塞消除、用户介入给出新方向解除 `stuck` 或基线已复核时，在总预算内使用下例（解除单任务停滞加 `--task-id <编号>`），替换版本号和证据。恢复本身不增加预算。无记录时依据原工件重建已用轮次，无法确认的外部操作不得重放。

```sh
python "<skill-dir>/scripts/checkpoint.py" order-42 resume --revision 3 --review "已核对 T-3 结果和工作区，无在途任务"
```
