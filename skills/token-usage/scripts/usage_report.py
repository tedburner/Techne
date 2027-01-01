"""Markdown and JSON report builders for token-usage."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from usage_common import now_ms


def human_num(value) -> str:
    try:
        return "{:,}".format(int(round(float(value or 0))))
    except (TypeError, ValueError):
        return "0"


def fmt_cost(value) -> str:
    if value is None:
        return "—"
    value = float(value or 0)
    if value == 0:
        return "$0"
    if value < 0.01:
        return "$%.4f" % value
    return "$%.2f" % value


def pct(value) -> str:
    try:
        return "%.1f%%" % (float(value or 0) * 100)
    except (TypeError, ValueError):
        return "—"


def fmt_time(ms: Optional[int]) -> str:
    if not ms:
        return "—"
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


def short_path(path: str, limit: int = 44) -> str:
    text = path or ""
    if len(text) <= limit:
        return text or "—"
    keep = max(8, (limit - 3) // 2)
    return text[:keep] + "..." + text[-keep:]


def project_name(path: str) -> str:
    """Display only the final segment of a project path."""
    text = (path or "").strip()
    if not text:
        return "（未标注）"
    name = text.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return name or text


def cell(text, limit: int = 44) -> str:
    value = str(text if text not in (None, "") else "—").replace("|", "\\|").replace("\n", " ")
    return value if len(value) <= limit else value[:limit - 1] + "…"


def conversation_title(row: dict) -> str:
    title = (row.get("title") or "").strip()
    if title:
        return title
    return "（未命名）" + str(row.get("conversation_id") or "")[:8]


HEAT_DAYS = 31       # columns: most recent days
HEAT_BUCKETS = 6     # rows: 4-hour buckets covering 24h
TIMELINE_MODELS = 8


def _last_days(day_set, limit: int = HEAT_DAYS):
    return sorted(d for d in day_set if d)[-limit:]


def shape_heat(rows) -> dict:
    days = _last_days({r["day"] for r in rows})
    index = {d: i for i, d in enumerate(days)}
    cells = [[{"t": 0, "n": 0, "c": 0.0} for _ in range(HEAT_BUCKETS)] for _ in days]
    for r in rows:
        di = index.get(r["day"])
        if di is None:
            continue
        cell = cells[di][int(r["bucket"] or 0) % HEAT_BUCKETS]
        cell["t"] += int(r["total"] or 0)
        cell["n"] += int(r["calls"] or 0)
        cell["c"] += float(r["cost_est"] or 0)
    return {"days": days, "buckets": HEAT_BUCKETS, "cells": cells}


def shape_model_daily(rows, days) -> dict:
    totals = {}
    for r in rows:
        name = r["model"] or "（未知模型）"
        totals[name] = totals.get(name, 0) + int(r["total"] or 0)
    top = sorted(totals, key=totals.get, reverse=True)[:TIMELINE_MODELS]
    index = {m: i for i, m in enumerate(top)}
    day_index = {d: i for i, d in enumerate(days)}
    series = [[0] * len(days) for _ in top]
    for r in rows:
        mi, di = index.get(r["model"] or "（未知模型）"), day_index.get(r["day"])
        if mi is None or di is None:
            continue
        series[mi][di] += int(r["total"] or 0)
    active = [sum(1 for v in s if v > 0) for s in series]
    return {"models": top, "days": days, "series": series, "active_days": active}


def _daily_from_heat(rows) -> list:
    """Derive the daily trend from the per-bucket heat rows without a second table scan."""
    sums = {}
    cols = ("input_uncached", "cache_read", "cache_write", "output", "reasoning", "total", "cost_reported", "cost_est")
    for r in rows:
        day = r["day"]
        if not day:
            continue
        acc = sums.get(day)
        if acc is None:
            acc = {"day": day, "calls": 0}
            for c in cols:
                acc[c] = None if c == "cost_est" else 0
            sums[day] = acc
        acc["calls"] += int(r["calls"] or 0)
        for c in cols:
            if r[c] is not None:
                acc[c] = (acc[c] or 0) + r[c]
    return [sums[d] for d in sorted(sums)]


def build_payload(store, filters: dict, *, conv_limit: int = 20, conv_offset: int = 0,
                  conv_sort: str = "total", conv_query: str = "", include_agent: bool = True) -> dict:
    totals = store.totals(filters)
    heat_rows = store.heat(filters)
    heat = shape_heat(heat_rows)
    model_daily = shape_model_daily(store.model_daily(filters), heat["days"])
    payload = {
        "generated_at": now_ms(),
        "filters": filters,
        "totals": totals,
        "by_client": store.breakdown("client", filters),
        "by_model": store.breakdown("model", filters),
        "by_project": store.breakdown("project", filters),
        "daily": _daily_from_heat(heat_rows),
        "heat": heat,
        "model_daily": model_daily,
        "conversations": store.conversations(filters, limit=conv_limit, offset=conv_offset,
                                            query=conv_query, sort=conv_sort),
        "conversations_total": store.conversations_count(filters, conv_query),
        "conversations_offset": max(0, int(conv_offset)),
        "conversations_limit": max(1, int(conv_limit)),
        "last_sync": int(store.get_meta("last_sync", "0") or 0),
    }
    if include_agent:
        payload["by_agent"] = store.breakdown("agent", filters)
    if filters.get("conversation_id"):
        clients = filters.get("clients") or []
        client = clients[0] if len(clients) == 1 else None
        payload["calls"] = store.conversation_detail(client, filters["conversation_id"], filters)["calls"]
    return payload


def _table(headers, rows) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    lines += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)


def render_markdown(payload: dict, period: str = "") -> str:
    totals = payload["totals"]
    out = []
    out.append("## Token 用量汇总%s" % ("（%s）" % period if period else ""))
    if payload.get("sync_errors"):
        out.append("部分来源未能更新，涉及 %d 项，历史记录可能过期。请查看 sync --json。" % len(payload["sync_errors"]))
    if totals["calls"] == 0:
        out.append("")
        out.append("没有符合条件的调用记录。可先执行 `sync`，或放宽时间 / 客户端筛选。")
        return "\n".join(out)
    out.append("")
    cost_note = ""
    if totals.get("priced_calls"):
        cost_note = " · 估算费用 %s（覆盖 %s/%s 次调用）" % (
            fmt_cost(totals.get("cost_est")), human_num(totals.get("priced_calls")), human_num(totals.get("calls")))
    cost_note += " · 定价覆盖 %s · 未定价 %s token（模型缺失 %s，价目缺失 %s）" % (
        pct(totals["priced_tokens"] / totals["total"] if totals["total"] else 0),
        human_num(totals["unpriced_tokens"]), human_num(totals["unknown_model_tokens"]),
        human_num(totals["unpriced_tokens"] - totals["unknown_model_tokens"]))
    if totals.get("reported_cost_calls"):
        cost_note += " · 客户端上报费用 %s" % fmt_cost(totals.get("cost_reported"))
    out.append("- 调用 **%s** 次 · 会话 **%s** 个 · Token 合计 **%s**（未缓存输入 %s · 缓存读 %s · 缓存写 %s · 输出 %s）" % (
        human_num(totals["calls"]), human_num(totals["conversations"]), human_num(totals["total"]),
        human_num(totals["input_uncached"]), human_num(totals["cache_read"]),
        human_num(totals["cache_write"]), human_num(totals["output"])))
    out.append("- 缓存命中率 **%s**%s" % (pct(totals["cache_hit_rate"]), cost_note))

    out.append("")
    out.append("### 按客户端")
    rows = []
    for r in payload["by_client"]:
        rows.append([
            r["k"], human_num(r["calls"]), human_num(r["conversations"]), human_num(r["input_uncached"]),
            human_num(r["cache_read"]), human_num(r["cache_write"]), human_num(r["output"]),
            human_num(r["total"]), pct(r["cache_hit_rate"]),
        ])
    out.append(_table(["客户端", "调用", "会话", "未缓存输入", "缓存读", "缓存写", "输出", "合计", "缓存命中率"], rows))

    out.append("")
    out.append("### 模型 Top 10")
    rows = []
    for r in payload["by_model"][:10]:
        rows.append([
            cell(r["k"], 40), cell(r.get("providers") or "", 20), human_num(r["calls"]),
            human_num(r["input_uncached"]), human_num(r["cache_read"]), human_num(r["output"]),
            human_num(r["total"]), fmt_cost(r.get("cost_est")),
        ])
    out.append(_table(["模型", "供应商", "调用", "未缓存输入", "缓存读", "输出", "合计", "估算费用"], rows))

    out.append("")
    out.append("### 会话 Top 10")
    rows = []
    for r in payload["conversations"][:10]:
        rows.append([
            fmt_time(r.get("last_ts")), r["client"], cell(conversation_title(r), 32),
            cell(project_name(r.get("project_path") or r.get("conversation_project") or ""), 32),
            cell(", ".join(r.get("models") or [])[:40], 32), human_num(r["calls"]), human_num(r["total"]),
        ])
    out.append(_table(["最近时间", "客户端", "会话", "项目", "模型", "调用", "合计"], rows))

    out.append("")
    out.append("### 每日趋势")
    rows = []
    for r in payload["daily"]:
        rows.append([
            r["day"], human_num(r["calls"]), human_num(r["input_uncached"]), human_num(r["cache_read"]),
            human_num(r["cache_write"]), human_num(r["output"]), human_num(r["total"]),
        ])
    out.append(_table(["日期", "调用", "未缓存输入", "缓存读", "缓存写", "输出", "合计"], rows))

    if payload.get("calls"):
        out.append("")
        out.append("### 会话调用明细（前 %d 条）" % min(50, len(payload["calls"])))
        rows = []
        for c in payload["calls"][:50]:
            rows.append([
                fmt_time(c.get("ts")), cell(c.get("model") or "—", 32), cell(c.get("agent_role") or "main", 14),
                human_num(c.get("input_uncached")), human_num(c.get("cache_read")),
                human_num(c.get("output")), human_num(c.get("total")),
                fmt_cost(c.get("cost_est")),
            ])
        out.append(_table(["时间", "模型", "角色", "未缓存输入", "缓存读", "输出", "合计", "估算费用"], rows))

    if payload.get("by_agent") and len(payload["by_agent"]) > 1:
        out.append("")
        out.append("### 按角色")
        rows = [[r["k"], human_num(r["calls"]), human_num(r["total"])] for r in payload["by_agent"]]
        out.append(_table(["角色", "调用", "合计"], rows))
    return "\n".join(out)
