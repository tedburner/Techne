"""Annual (year-in-review) summary and standalone HTML report for token-usage."""
from __future__ import annotations

from datetime import datetime
from html import escape
from string import Template
from typing import List, Optional

from usage_common import now_ms
from usage_report import (
    cell, conversation_title, fmt_cost, human_num, pct, short_path,
)
from usage_skills import analyze as analyze_skills

HOUR_LABELS = ("00–04", "04–08", "08–12", "12–16", "16–20", "20–24")


def default_year(now: Optional[datetime] = None) -> int:
    """Previous complete calendar year, e.g. 2027-01-01 -> 2026."""
    return (now or datetime.now()).year - 1


def year_bounds(year: int):
    return (int(datetime(year, 1, 1).timestamp() * 1000),
            int(datetime(year + 1, 1, 1).timestamp() * 1000))


def _ratio(current, previous):
    if not previous:
        return None
    return (float(current or 0) - float(previous)) / float(previous)


def _daily(heat_rows):
    days = {}
    for r in heat_rows:
        day = r.get("day")
        if not day:
            continue
        acc = days.get(day)
        if acc is None:
            acc = days[day] = {"day": day, "calls": 0, "total": 0, "cost_est": 0.0, "has_cost": False}
        acc["calls"] += int(r.get("calls") or 0)
        acc["total"] += int(r.get("total") or 0)
        if r.get("cost_est") is not None:
            acc["cost_est"] += float(r["cost_est"])
            acc["has_cost"] = True
    return [days[d] for d in sorted(days)]


def _monthly(year: int, heat_rows) -> List[dict]:
    rows = []
    index = {}
    for m in range(1, 13):
        row = {
            "month": m, "key": "%04d-%02d" % (year, m), "label": "%d 月" % m,
            "calls": 0, "total": 0, "input_uncached": 0, "cache_read": 0,
            "cache_write": 0, "output": 0, "cost_est": 0.0, "has_cost": False,
            "cache_hit_rate": 0.0,
        }
        rows.append(row)
        index[row["key"]] = row
    for r in heat_rows:
        row = index.get((r.get("day") or "")[:7])
        if row is None:
            continue
        row["calls"] += int(r.get("calls") or 0)
        row["total"] += int(r.get("total") or 0)
        row["input_uncached"] += int(r.get("input_uncached") or 0)
        row["cache_read"] += int(r.get("cache_read") or 0)
        row["cache_write"] += int(r.get("cache_write") or 0)
        row["output"] += int(r.get("output") or 0)
        if r.get("cost_est") is not None:
            row["cost_est"] += float(r["cost_est"])
            row["has_cost"] = True
    for row in rows:
        inputs = row["input_uncached"] + row["cache_read"] + row["cache_write"]
        row["cache_hit_rate"] = (row["cache_read"] / inputs) if inputs else 0.0
        row["cost_est"] = round(row["cost_est"], 6)
    return rows


def _hourly(heat_rows) -> List[dict]:
    rows = [{"bucket": b, "label": HOUR_LABELS[b], "calls": 0, "total": 0, "share": 0.0}
            for b in range(len(HOUR_LABELS))]
    for r in heat_rows:
        bucket = int(r.get("bucket") or 0) % len(HOUR_LABELS)
        rows[bucket]["calls"] += int(r.get("calls") or 0)
        rows[bucket]["total"] += int(r.get("total") or 0)
    calls = sum(x["calls"] for x in rows)
    for row in rows:
        row["share"] = (row["calls"] / calls) if calls else 0.0
    return rows


def _longest_run(days: List[str]):
    best = None
    prev = None
    start = None
    count = 0
    for day in days:
        cur = datetime.strptime(day, "%Y-%m-%d").date()
        if prev is not None and (cur - prev).days == 1:
            count += 1
        else:
            start, count = cur, 1
        prev = cur
        if best is None or count > best["days"]:
            best = {"days": count, "start": start.isoformat(), "end": cur.isoformat()}
    return best


def _conv_brief(row):
    if not row:
        return None
    return {
        "client": row.get("client", ""),
        "conversation_id": row.get("conversation_id", ""),
        "title": conversation_title(row),
        "project_path": row.get("project_path") or row.get("conversation_project") or "",
        "calls": int(row.get("calls") or 0),
        "total": int(row.get("total") or 0),
        "cost_est": row.get("cost_est"),
    }


def _first(rows):
    return rows[0] if rows else None


def build_annual(store, year=None, *, bridge_policy: str = "dedupe", now: Optional[datetime] = None) -> dict:
    today = now or datetime.now()
    year = default_year(today) if year in (None, "") else int(year)
    if not 1970 <= year <= 9999:
        raise ValueError("年份需为 1970–9999 之间的四位年份")
    since, until = year_bounds(year)
    filters = {"since": since, "until": until, "bridge_policy": bridge_policy}
    totals = store.totals(filters)
    heat_rows = store.heat(filters)
    daily = _daily(heat_rows)
    monthly = _monthly(year, heat_rows)
    hourly = _hourly(heat_rows)

    peak_day = max(daily, key=lambda d: (d["total"], d["calls"])) if daily else None
    peak_calls_day = max(daily, key=lambda d: (d["calls"], d["total"])) if daily else None
    used_months = [m for m in monthly if m["calls"]]
    busiest_month = max(used_months, key=lambda m: (m["total"], m["calls"])) if used_months else None
    peak_hour = max(hourly, key=lambda h: (h["calls"], h["total"])) if totals["calls"] else None

    by_client = store.breakdown("client", filters)
    by_model = store.breakdown("model", filters)
    by_project = store.breakdown("project", filters)

    top_conversation = costliest_conversation = None
    skills = []
    if totals["calls"]:
        top_conversation = _conv_brief(_first(store.conversations(filters, limit=1, sort="calls")))
        costliest_conversation = _conv_brief(_first(store.conversations(filters, limit=1, sort="cost")))
        skills = [
            {"skill": r["skill"], "turns": int(r["turns"]), "invocations": int(r["invocations"]),
             "reads": int(r["reads"]), "inferred": int(r["inferred"]), "tokens": int(r["tokens"])}
            for r in analyze_skills(store, filters)[:10]
        ]

    prev_year = year - 1
    prev_since, prev_until = year_bounds(prev_year)
    prev = store.totals({"since": prev_since, "until": prev_until, "bridge_policy": bridge_policy})
    comparison = {
        "year": prev_year,
        "has_data": bool(prev["calls"]),
        "calls": int(prev["calls"]),
        "conversations": int(prev["conversations"]),
        "total": int(prev["total"]),
        "cost_est": float(prev.get("cost_est") or 0.0),
        "delta": {
            "calls": _ratio(totals["calls"], prev["calls"]),
            "conversations": _ratio(totals["conversations"], prev["conversations"]),
            "total": _ratio(totals["total"], prev["total"]),
            "cost_est": _ratio(totals.get("cost_est") or 0.0, prev.get("cost_est") or 0.0),
        },
    }
    return {
        "year": year,
        "period": {
            "since": since, "until": until,
            "label": "%04d-01-01 ~ %04d-12-31" % (year, year),
            "complete": year < today.year,
        },
        "generated_at": now_ms(),
        "bridge_policy": bridge_policy,
        "totals": totals,
        "active_days": len(daily),
        "peak_day": peak_day,
        "peak_calls_day": peak_calls_day,
        "busiest_month": busiest_month,
        "peak_hour": peak_hour,
        "longest_run": _longest_run([d["day"] for d in daily]),
        "monthly": monthly,
        "hourly": hourly,
        "by_client": by_client,
        "by_model": by_model,
        "by_project": by_project,
        "top_conversation": top_conversation,
        "costliest_conversation": costliest_conversation,
        "skills": skills,
        "comparison": comparison,
    }


def _table(headers, rows) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    lines += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)


def _fmt_dt(ms) -> str:
    if not ms:
        return "—"
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


def _delta_text(value) -> str:
    if value is None:
        return "—"
    return "%+.1f%%" % (value * 100)


def render_annual_markdown(data: dict) -> str:
    year = data["year"]
    totals = data["totals"]
    period = data["period"]
    lines = ["# %d 年 Token 用量年度报告" % year, ""]
    note = "" if period.get("complete") else "（该年度尚未结束，数据为截至生成时间的累计）"
    lines.append("统计区间 %s%s · 生成时间 %s" % (period["label"], note, _fmt_dt(data["generated_at"])))
    if totals["calls"] == 0:
        lines += ["", "该年度没有调用记录。可先执行 `sync`，或确认账本覆盖了该年份。"]
        return "\n".join(lines)

    lines += ["", "## 年度总览", ""]
    lines.append("- 调用 **%s** 次 · 会话 **%s** 个 · 活跃 **%d** 天 · 涉及 **%s** 个客户端" % (
        human_num(totals["calls"]), human_num(totals["conversations"]), data["active_days"],
        human_num(totals.get("clients"))))
    lines.append("- Token 合计 **%s**（未缓存输入 %s · 缓存读 %s · 缓存写 %s · 输出 %s）" % (
        human_num(totals["total"]), human_num(totals["input_uncached"]), human_num(totals["cache_read"]),
        human_num(totals["cache_write"]), human_num(totals["output"])))
    cost_note = ""
    if totals.get("priced_calls"):
        cost_note = " · 估算费用 %s（覆盖 %s/%s 次调用）" % (
            fmt_cost(totals.get("cost_est")), human_num(totals.get("priced_calls")), human_num(totals["calls"]))
    if totals.get("reported_cost_calls"):
        cost_note += " · 客户端上报费用 %s" % fmt_cost(totals.get("cost_reported"))
    lines.append("- 缓存命中率 **%s**%s" % (pct(totals["cache_hit_rate"]), cost_note))
    lines.append("- 定价覆盖 %s · 未定价 %s token（模型缺失 %s，价目缺失 %s）" % (
        pct(totals["priced_tokens"] / totals["total"] if totals["total"] else 0),
        human_num(totals["unpriced_tokens"]), human_num(totals["unknown_model_tokens"]),
        human_num(totals["unpriced_tokens"] - totals["unknown_model_tokens"])))

    rows = []
    bm = data.get("busiest_month")
    if bm:
        rows.append(["最忙月份", "%s · %s 次调用 · %s Token" % (bm["key"], human_num(bm["calls"]), human_num(bm["total"]))])
    pd = data.get("peak_day")
    if pd:
        rows.append(["单日峰值（Token）", "%s · %s Token · %s 次调用" % (pd["day"], human_num(pd["total"]), human_num(pd["calls"]))])
    pc = data.get("peak_calls_day")
    if pc and (not pd or pc["day"] != pd["day"]):
        rows.append(["单日峰值（调用）", "%s · %s 次调用 · %s Token" % (pc["day"], human_num(pc["calls"]), human_num(pc["total"]))])
    ph = data.get("peak_hour")
    if ph:
        rows.append(["最活跃时段", "%s 时 · %s 次调用（%s）" % (ph["label"], human_num(ph["calls"]), pct(ph["share"]))])
    lr = data.get("longest_run")
    if lr and lr["days"] > 1:
        rows.append(["最长连续使用", "%d 天（%s ~ %s）" % (lr["days"], lr["start"], lr["end"])])
    if data["by_client"]:
        c = data["by_client"][0]
        rows.append(["最常用客户端", "%s · %s 次调用 · %s Token" % (c["k"], human_num(c["calls"]), human_num(c["total"]))])
    if data["by_model"]:
        m = data["by_model"][0]
        rows.append(["最常用模型", "%s · %s 次调用 · %s Token" % (m["k"] or "（未知模型）", human_num(m["calls"]), human_num(m["total"]))])
    if data["by_project"]:
        p = data["by_project"][0]
        rows.append(["使用最多项目", "%s · %s 次调用 · %s Token" % (cell(short_path(p["k"] or "（未标注）", 44), 44), human_num(p["calls"]), human_num(p["total"]))])
    tc = data.get("top_conversation")
    if tc:
        rows.append(["最长会话", "%s · %s · %s 次调用" % (tc["client"], cell(tc["title"], 28), human_num(tc["calls"]))])
    cc = data.get("costliest_conversation")
    if cc:
        rows.append(["最贵会话", "%s · %s · %s" % (cc["client"], cell(cc["title"], 28), fmt_cost(cc.get("cost_est")))])
    lines += ["", "## 年度之最", "", _table(["维度", "结果"], rows)]

    lines += ["", "## 月度趋势", ""]
    mrows = []
    for m in data["monthly"]:
        mrows.append([m["key"], human_num(m["calls"]), human_num(m["total"]), pct(m["cache_hit_rate"]),
                      fmt_cost(m["cost_est"]) if m["has_cost"] else "—"])
    lines.append(_table(["月份", "调用", "Token 合计", "缓存命中率", "估算费用"], mrows))

    lines += ["", "## 按时段分布", ""]
    hrows = [[h["label"], human_num(h["calls"]), human_num(h["total"]), pct(h["share"])] for h in data["hourly"]]
    lines.append(_table(["时段", "调用", "Token 合计", "占比"], hrows))

    lines += ["", "## 客户端", ""]
    crows = []
    for r in data["by_client"]:
        crows.append([r["k"], human_num(r["calls"]), human_num(r["conversations"]), human_num(r["total"]),
                      pct(r["cache_hit_rate"]), fmt_cost(r.get("cost_est"))])
    lines.append(_table(["客户端", "调用", "会话", "Token 合计", "缓存命中率", "估算费用"], crows))

    lines += ["", "## 模型 Top 10", ""]
    prows = []
    for r in data["by_model"][:10]:
        prows.append([cell(r["k"] or "（未知模型）", 40), cell(r.get("providers") or "—", 20), human_num(r["calls"]),
                      human_num(r["total"]), fmt_cost(r.get("cost_est"))])
    lines.append(_table(["模型", "供应商", "调用", "Token 合计", "估算费用"], prows))

    lines += ["", "## 项目 Top 10", ""]
    jrows = []
    for r in data["by_project"][:10]:
        jrows.append([cell(short_path(r["k"] or "（未标注）", 44), 44), human_num(r["calls"]),
                      human_num(r["conversations"]), human_num(r["total"]), fmt_cost(r.get("cost_est"))])
    lines.append(_table(["项目", "调用", "会话", "Token 合计", "估算费用"], jrows))

    if data["skills"]:
        lines += ["", "## 技能 Top 10", ""]
        srows = []
        for r in data["skills"]:
            srows.append([r["skill"], human_num(r["turns"]), human_num(r["invocations"]),
                          human_num(r["reads"]), human_num(r["tokens"])])
        lines.append(_table(["技能", "证据轮次", "调用", "读取", "关联 Token"], srows))

    comp = data["comparison"]
    lines += ["", "## 与上年对比", ""]
    if not comp.get("has_data"):
        lines.append("%d 年没有账本记录，暂无可比数据。" % comp["year"])
    else:
        d = comp.get("delta") or {}
        rows = [
            ["调用", human_num(comp["calls"]), human_num(totals["calls"]), _delta_text(d.get("calls"))],
            ["会话", human_num(comp["conversations"]), human_num(totals["conversations"]), _delta_text(d.get("conversations"))],
            ["Token", human_num(comp["total"]), human_num(totals["total"]), _delta_text(d.get("total"))],
            ["估算费用", fmt_cost(comp["cost_est"]), fmt_cost(totals.get("cost_est")), _delta_text(d.get("cost_est"))],
        ]
        lines.append(_table(["指标", str(comp["year"]), str(year), "变化"], rows))

    lines += ["", "> 口径：按账本内每次调用的 usage 汇总；「活跃」为有调用记录的天数；费用为本地价目估算（cost_est），不代表账单。"]
    return "\n".join(lines)


# ---------------------------------------------------------------- HTML report

def _trim(value: float, digits: int) -> str:
    text = ("%." + str(digits) + "f") % value
    text = text.rstrip("0").rstrip(".")
    return text or "0"


def _compact(value) -> str:
    n = float(value or 0)
    a = abs(n)
    if a >= 1e8:
        return _trim(n / 1e8, 2) + "亿"
    if a >= 1e4:
        return _trim(n / 1e4, 2) + "万"
    return human_num(n)


def _esc(value) -> str:
    return escape(str("" if value is None else value))


def _month_svg(monthly) -> str:
    width, height = 760, 232
    left, right, top, bottom = 10, 10, 26, 40
    plot_h = height - top - bottom
    slot = (width - left - right) / 12.0
    bar_w = min(34.0, slot * 0.56)
    max_total = max((m["total"] for m in monthly), default=0) or 1
    parts = ['<svg class="chart" viewBox="0 0 %d %d" role="img" aria-label="月度 Token 用量">' % (width, height)]
    for ratio in (0.0, 0.5, 1.0):
        y = top + plot_h * (1 - ratio)
        parts.append('<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" class="grid"/>' % (left, y, width - right, y))
    for i, m in enumerate(monthly):
        x = left + slot * i + (slot - bar_w) / 2
        if m["total"] > 0:
            h = max(2.0, plot_h * m["total"] / max_total)
            y = top + plot_h - h
            tip = "%s：%s Token · %s 次调用 · %s" % (
                m["key"], human_num(m["total"]), human_num(m["calls"]),
                fmt_cost(m["cost_est"]) if m["has_cost"] else "—")
            parts.append('<g><title>%s</title><rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" rx="6" class="bar"/></g>'
                         % (_esc(tip), x, y, bar_w, h))
            parts.append('<text x="%.1f" y="%.1f" text-anchor="middle" class="val">%s</text>'
                         % (x + bar_w / 2, y - 7, _esc(_compact(m["total"]))))
        parts.append('<text x="%.1f" y="%d" text-anchor="middle" class="lab">%d月</text>'
                     % (x + bar_w / 2, height - 14, m["month"]))
    parts.append("</svg>")
    return "".join(parts)


def _rank_list(items) -> str:
    top = max((it["share"] for it in items), default=0) or 1
    rows = []
    for it in items:
        width = max(0.0, min(100.0, it["share"] / top * 100))
        hint = it.get("hint") or ""
        rows.append(
            '<li title="%s"><span class="name">%s</span>'
            '<span class="track"><i style="width:%.1f%%"></i></span>'
            '<span class="num">%s</span></li>' % (_esc(hint or it["label"]), _esc(it["label"]), width, _esc(it["value"]))
        )
    return '<ul class="rank">%s</ul>' % "".join(rows)


def _panel(title: str, body: str) -> str:
    return '<section class="panel"><h2>%s</h2>%s</section>' % (_esc(title), body)


def render_annual_html(data: dict) -> str:
    year = data["year"]
    totals = data["totals"]
    period = data["period"]
    subtitle = "统计区间 %s · 生成于 %s" % (period["label"], _fmt_dt(data["generated_at"]))
    if not period.get("complete"):
        subtitle += " · 年度尚未结束（截至当前的累计）"

    if totals["calls"] == 0:
        body = _panel("暂无记录", '<p class="muted">%d 年没有调用记录。可先执行 <code>token-usage sync</code>，或确认账本覆盖了该年份。</p>' % year)
    else:
        cost_value = fmt_cost(totals.get("cost_est")) if totals.get("priced_calls") else "—"
        cards = [
            ("调用次数", human_num(totals["calls"]), "次模型请求"),
            ("会话数", human_num(totals["conversations"]), "个会话"),
            ("Token 合计", _compact(totals["total"]), "%s 精确值" % human_num(totals["total"])),
            ("估算费用", cost_value, "定价覆盖 %s" % pct(totals["priced_tokens"] / totals["total"] if totals["total"] else 0)),
            ("缓存命中率", pct(totals["cache_hit_rate"]), "缓存读 %s" % _compact(totals["cache_read"])),
            ("活跃天数", "%d" % data["active_days"], "涉及 %s 个客户端" % human_num(totals.get("clients"))),
        ]
        cards_html = "".join(
            '<div class="card"><p class="k">%s</p><p class="v">%s</p><p class="s">%s</p></div>'
            % (_esc(k), _esc(v), _esc(s)) for k, v, s in cards)

        highlights = []

        def add(label, value):
            highlights.append('<div class="hl"><p class="k">%s</p><p class="v">%s</p></div>' % (_esc(label), _esc(value)))

        bm = data.get("busiest_month")
        if bm:
            add("最忙月份", "%s · %s Token" % (bm["key"], _compact(bm["total"])))
        pd = data.get("peak_day")
        if pd:
            add("单日峰值", "%s · %s Token" % (pd["day"], _compact(pd["total"])))
        ph = data.get("peak_hour")
        if ph:
            add("最活跃时段", "%s 时 · %s" % (ph["label"], pct(ph["share"])))
        lr = data.get("longest_run")
        if lr:
            add("最长连续使用", "%d 天" % lr["days"])
        if data["by_client"]:
            add("最常用客户端", "%s · %s 调用" % (data["by_client"][0]["k"], human_num(data["by_client"][0]["calls"])))
        if data["by_model"]:
            add("最常用模型", "%s · %s" % (data["by_model"][0]["k"] or "（未知模型）", _compact(data["by_model"][0]["total"])))
        if data["by_project"]:
            p = data["by_project"][0]
            add("使用最多项目", "%s · %s" % (short_path(p["k"] or "（未标注）", 26), _compact(p["total"])))
        tc = data.get("top_conversation")
        if tc:
            add("最长会话", "%s · %s 次调用" % (tc["title"], human_num(tc["calls"])))
        cc = data.get("costliest_conversation")
        if cc:
            add("最贵会话", "%s · %s" % (cc["title"], fmt_cost(cc.get("cost_est"))))

        sections = []
        sections.append(_panel("月度趋势", _month_svg(data["monthly"])))
        sections.append(_panel("年度之最", '<div class="hls">%s</div>' % "".join(highlights)))
        hours = [{"label": h["label"], "share": h["share"], "value": "%s · %s" % (human_num(h["calls"]), pct(h["share"])),
                  "hint": "%s 时 %s 次调用 · %s Token" % (h["label"], human_num(h["calls"]), human_num(h["total"]))}
                 for h in data["hourly"]]
        sections.append(_panel("时段分布", _rank_list(hours)))

        client_items = [{"label": r["k"], "share": r["total"], "value": _compact(r["total"]),
                         "hint": "%s：%s 次调用 · %s 会话 · %s Token · %s" % (
                             r["k"], human_num(r["calls"]), human_num(r["conversations"]), human_num(r["total"]),
                             fmt_cost(r.get("cost_est")))} for r in data["by_client"]]
        model_rows = []
        for r in data["by_model"][:10]:
            provider = (r.get("providers") or "—")[:28]
            model_rows.append(
                "<tr><td>%s</td><td>%s</td><td class=\"num\">%s</td><td class=\"num\">%s</td><td class=\"num\">%s</td></tr>" % (
                    _esc(r["k"] or "（未知模型）"), _esc(provider), human_num(r["calls"]),
                    human_num(r["total"]), fmt_cost(r.get("cost_est"))))
        model_table = ('<table><thead><tr><th>模型</th><th>供应商</th><th class="num">调用</th>'
                       '<th class="num">Token</th><th class="num">估算费用</th></tr></thead><tbody>%s</tbody></table>'
                       % "".join(model_rows))
        project_items = [{"label": short_path(r["k"] or "（未标注）", 38), "share": r["total"], "value": _compact(r["total"]),
                          "hint": "%s：%s 次调用 · %s Token" % (r["k"] or "（未标注）", human_num(r["calls"]), human_num(r["total"]))}
                         for r in data["by_project"][:10]]

        comp = data["comparison"]
        if not comp.get("has_data"):
            comp_html = '<p class="muted">%d 年没有账本记录，暂无可比数据。</p>' % comp["year"]
        else:
            d = comp.get("delta") or {}

            def row(label, before, after, delta):
                change = _delta_text(delta)
                cls = "up" if (delta or 0) > 0 else ("down" if (delta or 0) < 0 else "")
                return ('<tr><td>%s</td><td class="num">%s</td><td class="num">%s</td>'
                        '<td class="num %s">%s</td></tr>' % (_esc(label), before, after, cls, _esc(change)))

            comp_html = ('<table><thead><tr><th>指标</th><th class="num">%d</th><th class="num">%d</th>'
                         '<th class="num">变化</th></tr></thead><tbody>%s</tbody></table>' % (
                             comp["year"], year,
                             row("调用", human_num(comp["calls"]), human_num(totals["calls"]), d.get("calls")) +
                             row("会话", human_num(comp["conversations"]), human_num(totals["conversations"]), d.get("conversations")) +
                             row("Token", human_num(comp["total"]), human_num(totals["total"]), d.get("total")) +
                             row("估算费用", fmt_cost(comp["cost_est"]), fmt_cost(totals.get("cost_est")), d.get("cost_est"))))
        sections.append('<div class="grid2">%s%s</div>' % (_panel("客户端", _rank_list(client_items)), _panel("项目 Top 10", _rank_list(project_items))))
        sections.append(_panel("模型 Top 10", model_table))
        sections.append('<div class="grid2">%s%s</div>' % (_panel("技能 Top 10", _skills_html(data["skills"])), _panel("与上年对比", comp_html)))
        body = '<section class="cards">%s</section>%s' % (cards_html, "".join(sections))

    return Template(_HTML_TEMPLATE).substitute(
        title=_esc("%d 年 Token 用量年度报告" % year),
        heading=_esc("%d 年 Token 年度报告" % year),
        subtitle=_esc(subtitle),
        body=body,
        foot=_esc("口径：按账本内每次调用的 usage 汇总；「活跃天数」为有调用记录的日期数；费用为本地价目估算（cost_est），不代表账单。"
                  "数据来自本机 ~/.techne/token-usage/usage.db 或 TOKEN_USAGE_HOME 指定账本。"),
    )


def _skills_html(skills) -> str:
    if not skills:
        return '<p class="muted">该年度没有技能调用或读取证据。</p>'
    rows = []
    for r in skills:
        rows.append("<tr><td>%s</td><td class=\"num\">%s</td><td class=\"num\">%s</td><td class=\"num\">%s</td></tr>" % (
            _esc(r["skill"]), human_num(r["turns"]), human_num(r["invocations"]), _compact(r["tokens"])))
    return ('<table><thead><tr><th>技能</th><th class="num">证据轮次</th><th class="num">调用</th>'
            '<th class="num">关联 Token</th></tr></thead><tbody>%s</tbody></table>' % "".join(rows))


_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="generator" content="Techne token-usage annual">
<title>$title</title>
<style>
:root {
  --bg: #eef2f7; --panel: #ffffff; --panel-2: #f8fafc; --border: #dfe6ef;
  --text: #101a2c; --muted: #64748b; --accent: #1d5fd6; --accent-soft: #e8f0ff;
  --good: #15803d; --bad: #b91c1c; --shadow: 0 1px 2px rgba(16,26,44,.05), 0 8px 24px rgba(16,26,44,.06);
  --sans: system-ui, -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
  --mono: ui-monospace, "SFMono-Regular", "Cascadia Mono", Consolas, monospace;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0a1120; --panel: #111a2c; --panel-2: #15213a; --border: #23324c;
    --text: #e7eefb; --muted: #8ea3c2; --accent: #5aa2ff; --accent-soft: rgba(90,162,255,.14);
    --good: #4ade80; --bad: #f87171; --shadow: 0 1px 2px rgba(0,0,0,.35), 0 10px 28px rgba(0,0,0,.28);
  }
}
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; background: var(--bg); color: var(--text); font-family: var(--sans); line-height: 1.5; -webkit-font-smoothing: antialiased; }
.wrap { max-width: 1080px; margin: 0 auto; padding: 32px 20px 48px; }
.hero { margin-bottom: 20px; }
.eyebrow { margin: 0 0 6px; font-size: 12px; letter-spacing: .14em; color: var(--muted); text-transform: uppercase; }
h1 { margin: 0; font-size: 30px; letter-spacing: -.01em; }
.sub { margin: 8px 0 0; color: var(--muted); font-size: 13px; }
h2 { margin: 0 0 14px; font-size: 15px; font-weight: 600; }
.cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 16px; }
.card { background: var(--panel); border: 1px solid var(--border); border-radius: 14px; padding: 14px 16px; box-shadow: var(--shadow); }
.card .k, .hl .k { margin: 0; font-size: 12px; color: var(--muted); }
.card .v { margin: 6px 0 2px; font-size: 24px; font-weight: 650; font-variant-numeric: tabular-nums; letter-spacing: -.01em; }
.card .s { margin: 0; font-size: 11px; color: var(--muted); }
.panel { background: var(--panel); border: 1px solid var(--border); border-radius: 14px; padding: 18px 20px; box-shadow: var(--shadow); margin-bottom: 16px; min-width: 0; }
.grid2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 16px; align-items: start; }
.grid2 .panel { margin-bottom: 0; }
.chart { width: 100%; height: auto; display: block; }
.chart .grid { stroke: var(--border); stroke-width: 1; }
.chart .bar { fill: var(--accent); }
.chart .val { fill: var(--muted); font-size: 10px; font-family: var(--mono); }
.chart .lab { fill: var(--muted); font-size: 11px; }
.hls { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; }
.hl { background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; min-width: 0; }
.hl .v { margin: 4px 0 0; font-size: 14px; font-weight: 600; overflow-wrap: anywhere; }
ul.rank { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
ul.rank li { display: grid; grid-template-columns: minmax(0, 1.1fr) minmax(60px, 1.6fr) auto; align-items: center; gap: 10px; font-size: 12px; }
ul.rank .name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
ul.rank .track { height: 8px; background: var(--panel-2); border: 1px solid var(--border); border-radius: 99px; overflow: hidden; }
ul.rank .track i { display: block; height: 100%; background: var(--accent); border-radius: 99px; }
ul.rank .num { color: var(--muted); font-variant-numeric: tabular-nums; font-family: var(--mono); font-size: 11px; white-space: nowrap; }
table { width: 100%; border-collapse: collapse; font-size: 12px; }
th, td { padding: 6px 8px; border-bottom: 1px solid var(--border); text-align: left; }
th { color: var(--muted); font-weight: 600; font-size: 11px; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; font-family: var(--mono); white-space: nowrap; }
tbody tr:last-child td { border-bottom: 0; }
td.up { color: var(--bad); }
td.down { color: var(--good); }
.muted { color: var(--muted); font-size: 13px; margin: 0; }
code { font-family: var(--mono); background: var(--panel-2); padding: 1px 5px; border-radius: 5px; }
.foot { margin-top: 12px; color: var(--muted); font-size: 11px; line-height: 1.7; }
@media print {
  html, body { background: #fff; color: #111; }
  .panel, .card { box-shadow: none; }
  .panel { break-inside: avoid; }
}
</style>
</head>
<body>
<main class="wrap">
<header class="hero">
  <p class="eyebrow">Techne · Token Usage</p>
  <h1>$heading</h1>
  <p class="sub">$subtitle</p>
</header>
$body
<p class="foot">$foot</p>
</main>
</body>
</html>
"""
