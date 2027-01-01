"""WorkBuddy (CN and international) project session logs."""
from __future__ import annotations

import json
from pathlib import Path

from usage_common import env_home, user_text, norm_project, parse_ts, redact_text, split_model, stat_signature
from usage_skills import SkillTracker
from .base import Parsed, Unit, conversation_row, make_call

_MAIN_AGENTS = {"", "cli", "main", "workbuddy"}


class WorkBuddyAdapter:
    clients = ("workbuddy", "workbuddy-ai")

    def _root(self, client: str) -> Path:
        if client == "workbuddy":
            return env_home("WORKBUDDY_HOME", Path.home() / ".workbuddy")
        return env_home("WORKBUDDY_AI_HOME", Path.home() / ".workbuddy-ai")

    def available(self, client: str) -> bool:
        return self._root(client).is_dir()

    def discover(self, client: str):
        base = self._root(client) / "projects"
        if not base.is_dir():
            return []
        units = []
        for path in sorted(base.rglob("*.jsonl")):
            units.append(Unit(client, path, stat_signature(path), "jsonl"))
        return units

    def parse(self, client: str, unit: Unit) -> Parsed:
        tracker = SkillTracker()
        calls = {}
        title = ""
        project = ""
        conv_fallback = unit.path.stem
        with unit.path.open("r", encoding="utf-8", errors="replace") as fh:
            for lineno, line in enumerate(fh):
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except (ValueError, TypeError) as exc:
                    raise ValueError("invalid JSONL record") from exc
                if not isinstance(obj, dict):
                    continue
                if obj.get("type") == "context-usage":
                    continue
                if obj.get("type") == "function_call":
                    tracker.tool(obj)
                if obj.get("cwd"):
                    project = project or norm_project(str(obj["cwd"]))
                if obj.get("type") == "ai-title" and obj.get("aiTitle"):
                    title = redact_text(str(obj["aiTitle"]))
                if (obj.get("type") == "user" or
                        (obj.get("type") == "message" and obj.get("role") == "user")):
                    msg = obj.get("message")
                    content = msg.get("content") if isinstance(msg, dict) else obj.get("content")
                    tracker.start(content)
                    text = user_text(content)
                    if not title and text.strip():
                        title = redact_text(text, 80)
                conv = str(obj.get("sessionId") or obj.get("conversationId") or conv_fallback)
                pd = obj.get("providerData") if isinstance(obj.get("providerData"), dict) else None
                usage = pd.get("usage") if pd and isinstance(pd.get("usage"), dict) else None
                if not usage and isinstance(obj.get("usage"), dict):
                    usage = obj["usage"]
                if not isinstance(usage, dict):
                    continue
                inp = int(usage.get("inputTokens") or 0)
                details = usage.get("inputTokensDetails")
                parts = details if isinstance(details, list) else [details]
                cached = sum(int(d.get("cached_tokens") or 0) for d in parts if isinstance(d, dict))
                cw = sum(int(d.get("cache_write_tokens") or 0) for d in parts if isinstance(d, dict))
                out = int(usage.get("outputTokens") or 0)
                reasoning = 0
                odetails = usage.get("outputTokensDetails")
                if isinstance(odetails, list):
                    reasoning = sum(int(d.get("reasoning_tokens") or 0) for d in odetails if isinstance(d, dict))
                elif isinstance(odetails, dict):
                    reasoning = int(odetails.get("reasoning_tokens") or 0)
                if inp + out + cached + cw <= 0:
                    continue
                separate_cw = cw and int(usage.get("totalTokens") or 0) == inp + cw + out
                uncached = max(0, inp - cached - (0 if separate_cw else cw))
                model_raw = str((pd or {}).get("model") or (pd or {}).get("requestModelName")
                                or obj.get("model") or "")
                provider, model = split_model(model_raw)
                agent = str((pd or {}).get("agent") or "main")
                role = "main" if agent.strip().lower() in _MAIN_AGENTS else "subagent"
                call_id = ((pd or {}).get("messageId") or obj.get("id") or obj.get("uuid")
                           or "%s-%s" % (conv_fallback, lineno))
                row = make_call(
                    client, conv, str(call_id), parse_ts(obj.get("timestamp")),
                    model=model, provider=provider, project=project, role=role,
                    input_uncached=uncached, cache_read=cached, cache_write=cw,
                    output=out, reasoning=reasoning,
                    source_file=unit.source_file, raw=usage,
                )
                tracker.bind(row)
                if row:
                    calls[str(call_id)] = row
        if not calls:
            return Parsed()
        rows = list(calls.values())
        conv_ids = {c["conversation_id"] for c in rows}
        convs = [conversation_row(client, cid, title if len(conv_ids) == 1 else "", project,
                                  [c for c in rows if c["conversation_id"] == cid]) for cid in conv_ids]
        return Parsed(calls=rows, conversations=convs)
