#!/usr/bin/env python3
"""Techne token-usage: aggregate local AI client token usage into one ledger."""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from usage_cli import cmd_install_cli, cmd_uninstall_cli  # noqa: E402
from usage_annual import build_annual, render_annual_html, render_annual_markdown  # noqa: E402
from usage_common import now_ms  # noqa: E402
from usage_report import build_payload, render_markdown  # noqa: E402
from usage_store import Store  # noqa: E402
from usage_sync import run_sync  # noqa: E402


def _ensure_utf8():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _local_midnight(day: datetime) -> datetime:
    return day.replace(hour=0, minute=0, second=0, microsecond=0)


def parse_bound(text: str, is_until: bool = False):
    if not text:
        return None
    raw = text.strip().lower()
    now = datetime.now()
    if raw == "now":
        return now_ms()
    if raw in ("today", "yesterday"):
        day = _local_midnight(now) - (timedelta(days=1) if raw == "yesterday" else timedelta(0))
        if is_until:
            day = day + timedelta(days=1)
        return int(day.timestamp() * 1000)
    if raw == "week":
        monday = _local_midnight(now) - timedelta(days=now.weekday())
        return int((monday + (timedelta(days=7) if is_until else timedelta(0))).timestamp() * 1000)
    if raw == "month":
        first = _local_midnight(now).replace(day=1)
        if is_until:
            first = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
        return int(first.timestamp() * 1000)
    if raw in ("year", "last-year"):
        first = _local_midnight(now).replace(month=1, day=1)
        if raw == "last-year":
            first = first.replace(year=first.year - 1)
        if is_until:
            first = first.replace(year=first.year + 1)
        return int(first.timestamp() * 1000)
    m = re.fullmatch(r"(\d+)\s*([dw])", raw)
    if m:
        count = int(m.group(1))
        days = count * (7 if m.group(2) == "w" else 1)
        start = _local_midnight(now) - timedelta(days=days - 1)
        if is_until:
            return now_ms()
        return int(start.timestamp() * 1000)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        day = datetime.strptime(raw, "%Y-%m-%d")
        if is_until:
            day = day + timedelta(days=1)
        return int(day.timestamp() * 1000)
    from usage_common import parse_ts
    ts = parse_ts(text)
    if ts is None:
        raise SystemExit("无法解析时间：%s（支持 today / yesterday / week / month / year / last-year / 7d / 30d / YYYY-MM-DD / ISO8601）" % text)
    return ts


def build_filters(args) -> dict:
    filters = {
        "since": parse_bound(getattr(args, "since", None)),
        "until": parse_bound(getattr(args, "until", None), is_until=True),
        "bridge_policy": getattr(args, "bridge_policy", None) or "dedupe",
    }
    clients = getattr(args, "client", None)
    if clients:
        filters["clients"] = [c.strip() for c in clients.split(",") if c.strip()] if isinstance(clients, str) else list(clients)
    models = getattr(args, "model", None)
    if models:
        filters["models"] = [m.strip() for m in models.split(",") if m.strip()] if isinstance(models, str) else list(models)
    projects = getattr(args, "projects", None)
    if projects:
        filters["projects"] = list(projects) if not isinstance(projects, str) else [projects]
    project = getattr(args, "project", None)
    if project:
        filters["project_like"] = project
    conversation = getattr(args, "conversation", None)
    if conversation:
        filters["conversation_id"] = conversation
    return filters


def period_label(filters: dict, until_text: str = "") -> str:
    def fmt(ms, exact=False):
        dt = datetime.fromtimestamp(ms / 1000)
        if exact or dt.time() != datetime.min.time():
            return dt.isoformat(" ", timespec="milliseconds" if dt.microsecond else "seconds")
        return dt.date().isoformat()

    since, until = filters.get("since"), filters.get("until")
    if until is None:
        return "全部时间" if since is None else "%s 起" % fmt(since)
    raw = (until_text or "").strip().lower()
    calendar_end = raw in ("today", "yesterday", "week", "month", "year", "last-year") or re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw)
    if calendar_end or (not raw and datetime.fromtimestamp(until / 1000).time() == datetime.min.time()):
        end = datetime.fromtimestamp((until - 1) / 1000).date().isoformat()
    else:
        end = fmt(until, True) + "（不含）"
    return "%s ~ %s" % (fmt(since), end) if since is not None else "截至 %s" % end


def cmd_sync(args) -> int:
    store = Store()
    try:
        stats = run_sync(store, full=args.full, clients=args.client)
    finally:
        store.close()
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0
    print("同步完成：扫描 %d 个文件，更新 %d 个，写入 %d 条调用，清理 %d 个失效文件。" % (
        stats["files_scanned"], stats["files_updated"], stats["calls_written"], stats["files_removed"]))
    for client, info in stats["clients"].items():
        if info["files"]:
            print("  %-20s 文件 %d（更新 %d）· 调用 %d" % (client, info["files"], info["updated"], info["calls"]))
    if stats["bridge_suppressed"]:
        print("  ACP 转接去重：%d 笔桥接记录已由上游原生记录覆盖" % stats["bridge_suppressed"])
    for err in stats["errors"][:10]:
        print("  [WARN] %s" % err)
    if len(stats["errors"]) > 10:
        print("  [WARN] 另有 %d 条错误未显示" % (len(stats["errors"]) - 10))
    return 0


def cmd_report(args) -> int:
    store = Store()
    try:
        stats = run_sync(store) if not args.no_sync else {}
        filters = build_filters(args)
        if args.by or args.skill:
            from usage_skills import analyze, markdown
            payload = {"skills": analyze(store, filters, args.skill), "filters": filters}
        else:
            payload = build_payload(store, filters, conv_limit=10 if not args.conversation else 1,
                                    conv_sort=args.sort, conv_query=args.q or "")
        payload["sync_errors"] = stats.get("errors", [])
        payload["period"] = period_label(filters, args.until)
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        elif "skills" in payload:
            if payload["sync_errors"]:
                print("部分来源未能更新，请查看 sync --json。")
            print(markdown(payload["skills"]))
        else:
            print(render_markdown(payload, payload["period"]))
    finally:
        store.close()
    return 0


def cmd_annual(args) -> int:
    store = Store()
    try:
        warnings = []
        if not args.no_sync:
            stats = run_sync(store)
            warnings = stats.get("errors") or []
        try:
            payload = build_annual(store, args.year, bridge_policy=args.bridge_policy)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    finally:
        store.close()
    out_path = None
    if args.out:
        out_path = Path(args.out).expanduser()
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(render_annual_html(payload), encoding="utf-8")
        except OSError as exc:
            print("无法写入 HTML 报告：%s" % exc, file=sys.stderr)
            return 1
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    for err in warnings[:5]:
        print("  [WARN] %s" % err, file=sys.stderr)
    if out_path is not None:
        totals = payload["totals"]
        print("年度报告已写入：%s" % out_path)
        print("%d 年：调用 %s 次 · 会话 %s 个 · Token %s · 估算费用 %s" % (
            payload["year"], "{:,}".format(int(totals["calls"])), "{:,}".format(int(totals["conversations"])),
            "{:,}".format(int(totals["total"])),
            ("$%.2f" % totals["cost_est"]) if totals.get("priced_calls") else "—"))
    else:
        print(render_annual_markdown(payload))
    return 0


def cmd_serve(args) -> int:
    from usage_web import serve
    store = Store()
    try:
        serve(store, host=args.host, port=args.port, open_browser=not args.no_open,
              sync_on_start=not args.no_sync, watch=not args.no_watch, interval=args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        store.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="token-usage",
        description="汇总本机各 AI 客户端的 token 用量（Claude Code、Codex、Antigravity、WorkBuddy、Qoder、OpenCode、ZCode、DeepSeek Harness、Alma）。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync", help="增量同步各客户端日志到本地账本")
    p_sync.add_argument("--full", action="store_true", help="忽略文件签名全量重扫")
    p_sync.add_argument("--client", help="仅同步指定客户端（逗号分隔）")
    p_sync.add_argument("--json", action="store_true")
    p_sync.set_defaults(func=cmd_sync)

    def add_filters(p):
        p.add_argument("--since", help="起始时间：today / yesterday / week / month / year / last-year / 7d / 30d / YYYY-MM-DD / ISO8601")
        p.add_argument("--until", help="截止时间（含当天）：同 --since 格式")
        p.add_argument("--client", help="客户端过滤，逗号分隔")
        p.add_argument("--model", help="模型过滤，逗号分隔")
        p.add_argument("--project", help="项目路径包含该子串")
        p.add_argument("--conversation", help="会话 id（附带该会话的逐次调用明细 calls）")
        p.add_argument("--q", help="会话搜索词（匹配会话 ID、标题、项目路径）")
        p.add_argument("--sort", choices=("total", "recent", "calls"), default="total",
                       help="会话排序方式：total=按 Token（默认），recent=按最近时间，calls=按调用数")
        p.add_argument("--bridge-policy", choices=("dedupe", "count", "exclude"), default="dedupe",
                       help="ACP 桥接记录策略：dedupe=上游有原生记录则跳过（默认），count=全部计入，exclude=全部排除")

    p_report = sub.add_parser("report", help="输出汇总报表（默认先增量同步）")
    add_filters(p_report)
    p_report.add_argument("--by", choices=["skill"], help="按技能分析调用、读取和关联用量")
    p_report.add_argument("--skill", help="仅展示指定技能的统计")
    p_report.add_argument("--json", action="store_true", help="输出 JSON")
    p_report.add_argument("--no-sync", action="store_true", help="不先同步，直接查询账本")
    p_report.set_defaults(func=cmd_report)

    p_serve = sub.add_parser("serve", help="启动本地看板（仅绑定 127.0.0.1，按轮次自动汇总）")
    p_serve.add_argument("--port", type=int, default=8787)
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    p_serve.add_argument("--no-sync", action="store_true", help="启动时不自动同步")
    p_serve.add_argument("--no-watch", action="store_true", help="关闭看板运行期间的自动汇总（只能手动同步）")
    p_serve.add_argument("--interval", type=float, default=3.0,
                         help="检查客户端新落盘记录的间隔秒数（默认 3，最小 0.5）")
    p_serve.set_defaults(func=cmd_serve)

    p_annual = sub.add_parser("annual", help="生成年度报告（默认上一个完整自然年，可输出 HTML）")
    p_annual.add_argument("year", nargs="?", type=int, help="年份，如 2026（默认上一个完整自然年）")
    p_annual.add_argument("--out", help="写入自包含 HTML 报告的路径")
    p_annual.add_argument("--json", action="store_true", help="输出 JSON")
    p_annual.add_argument("--no-sync", action="store_true", help="不先同步，直接查询账本")
    p_annual.add_argument("--bridge-policy", choices=("dedupe", "count", "exclude"), default="dedupe",
                          help="ACP 桥接记录策略：dedupe=上游有原生记录则跳过（默认），count=全部计入，exclude=全部排除")
    p_annual.set_defaults(func=cmd_annual)

    p_install = sub.add_parser("install-cli", help="安装全局 token-usage 命令（默认写入 ~/.local/bin）")
    p_install.add_argument("--dir", help="命令安装目录（默认 ~/.local/bin 或 TOKEN_USAGE_BIN_DIR）")
    p_install.add_argument("--json", action="store_true")
    p_install.set_defaults(func=cmd_install_cli)

    p_uninstall = sub.add_parser("uninstall-cli", help="卸载全局 token-usage 命令")
    p_uninstall.add_argument("--dir", help="命令所在目录（默认 ~/.local/bin 或 TOKEN_USAGE_BIN_DIR）")
    p_uninstall.add_argument("--json", action="store_true")
    p_uninstall.set_defaults(func=cmd_uninstall_cli)
    return parser


def main(argv=None) -> int:
    _ensure_utf8()
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
