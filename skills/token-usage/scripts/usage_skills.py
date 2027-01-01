"""Derive bounded, content-free skill evidence from turns containing usage."""
from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime

from usage_common import user_text

# Intent is only a hint. It never counts as an invocation or earns tokens.
INTENTS = {
    "git-commit": r"提交代码|帮我提交|请提交|提交并推送",
    "minesweeper": r"排雷|审查(?:代码|仓库|改动)|代码审查",
    "janitor": r"清理残留|项目扫尾", "shipyard": r"拆解工单|技术方案设计",
    "session-ref": r"历史会话|引用对话|@(?:codex|claude|agy):",
    "token-usage": r"token\s*用量|用量统计", "autopilot": r"自主推进|迭代到验收",
    "maestro": r"多模型(?:会诊|协作)", "s3-upload": r"上传到\s*(?:S3|COS|OSS|R2)",
    "repo-architecture-flow": r"仓库架构图", "tech-graph": r"技术图谱",
    "article-translate": r"翻译(?:文章|论文)|文章精译",
}
READ = re.compile(r"(?:^|/)skills/+([\w-]+)/+skill\.md\b", re.I)


def _object(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


class SkillTracker:
    """One instance per transcript. Bind calls by event order, never by session total."""

    def __init__(self):
        self.turn = None
        self.number = 0

    def start(self, content):
        text = user_text(content)
        if not text:
            return
        self.number += 1
        self.turn = {
            "number": self.number, "uses": Counter(), "reads": Counter(),
            "named": [s for s in INTENTS if s in text.lower()],
            "intent": [s for s, pattern in INTENTS.items() if re.search(pattern, text, re.I)],
            "tools": Counter(), "followup": False, "prefetch": False,
        }
        self.seen = set()

    def tool(self, tool):
        t = self.turn
        if not t or not isinstance(tool, dict):
            return
        key = tool.get("call_id") or tool.get("callId") or tool.get("id")
        if key:
            if key in self.seen:
                return
            self.seen.add(key)
        name = str(tool.get("name") or "").lower()
        args = _object(tool.get("args", tool.get("arguments", tool.get("input", {}))))
        if name == "skill" and isinstance(args, dict):
            skill = str(args.get("skill") or args.get("name") or "").split(":")[-1].lower()
            if skill in INTENTS:
                t["uses"][skill] += 1
            return
        arg = str(args).replace("\\", "/")
        if name in ("read_file", "view_file", "read") or (
                name in ("bash", "exec", "shell", "shell_command", "exec_command", "run_command")
                and re.search(r"\b(?:get-content|cat|readalltext)\b", arg, re.I)):
            matches = set(READ.findall(arg.lower()))
            if matches:
                t["reads"].update(matches.intersection(INTENTS))
                return
        if not (t["uses"] or t["reads"]):
            return
        if name in ("ask_question", "request_user_input", "askuserquestion"):
            return
        t["followup"] = True
        check = re.search(r"\bgit\s+(status|branch|diff|log)\b", arg)
        if "inspect_git.py" in arg:
            t["tools"]["inspect_git"] += 1
        elif check:
            if not t["tools"]["inspect_git"]:
                t["prefetch"] = True
            t["tools"][check[1]] += 1

    def bind(self, row):
        if row and self.turn:
            row["_turn"] = self.turn


def finish_call(row):
    turn = row.pop("_turn", None)
    if not turn:
        return
    evidence = set(turn["uses"]) | set(turn["reads"])
    skills = evidence or set(turn["intent"]) | set(turn["named"])
    if skills:
        # Only allowlisted skill names, counts and flags survive parsing.
        turn["skills"] = sorted(skills)
        row["skill_data"] = json.dumps(turn, sort_keys=True, separators=(",", ":"))


def analyze(store, filters, skill=""):
    where, params = store._where(store._filters(filters))
    clause = (" and " if where else " where ") + "skill_data != ''"
    rows = store.con.execute(
        "select client,conversation_id,source_file,ts,total,skill_data from calls" + where + clause +
        " order by ts", params)
    result, seen = {}, set()
    for client, cid, source, ts, total, data in rows:
        t = json.loads(data)
        for name in t["skills"]:
            if skill and name != skill:
                continue
            r = result.setdefault(name, dict(skill=name, invocations=0, reads=0, inferred=0, turns=0,
                                             ambiguous_turns=0, tokens=0, natural_turns=0, followup_turns=0,
                                             repeated_tools=0, prefetch_turns=0, clients=Counter(), daily=Counter()))
            measured = bool(t["uses"] or t["reads"])
            ambiguous = len(t["skills"]) > 1
            if measured and not ambiguous:
                r["tokens"] += total
            key = (client, cid, source, t["number"], name)
            if key in seen:
                continue
            seen.add(key)
            if not measured:
                r["inferred"] += 1
                continue
            r["turns"] += 1
            r["invocations"] += t["uses"].get(name, 0)
            r["reads"] += t["reads"].get(name, 0)
            r["natural_turns"] += name not in t["named"]
            r["ambiguous_turns"] += ambiguous
            r["clients"][client] += 1
            r["daily"][datetime.fromtimestamp(ts / 1000).date().isoformat()] += 1
            r["followup_turns"] += t["followup"]
            if name == "git-commit":
                r["prefetch_turns"] += t["prefetch"] and "inspect_git" in t["tools"]
                r["repeated_tools"] += sum(n - 1 for n in t["tools"].values())
    return sorted(result.values(), key=lambda r: (-r["turns"], -r["inferred"], r["skill"]))


def markdown(rows):
    lines = ["## 技能分析", "", "按命中调用的轮次统计。仅推断及多技能轮次不分配 Token。后续工具不代表执行成功。", "",
             "| 技能 | 调用 | 读取 | 证据轮次 | 未点名 | 仅推断 | 多技能 | 后续工具 | 关联 Token |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for r in rows:
        lines.append("| {skill} | {invocations} | {reads} | {turns} | {natural_turns} | {inferred} | "
                     "{ambiguous_turns} | {followup_turns} | {tokens:,} |".format(**r))
    if not rows:
        lines.append("\n当前筛选下没有技能证据。")
    return "\n".join(lines)
