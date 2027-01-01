"""OpenAI Codex CLI rollout logs."""
from __future__ import annotations

import json
from pathlib import Path

from usage_common import env_home, user_text, norm_project, parse_ts, redact_text, stat_signature
from usage_skills import SkillTracker
from .base import Parsed, Unit, conversation_row, make_call


class CodexAdapter:
    clients = ("codex",)

    def _root(self) -> Path:
        return env_home("CODEX_HOME", Path.home() / ".codex")

    def available(self, client: str) -> bool:
        return self._root().is_dir()

    def discover(self, client: str):
        root = self._root()
        units = []
        for sub in ("sessions", "archived_sessions"):
            base = root / sub
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.jsonl")):
                units.append(Unit(client, path, stat_signature(path), "jsonl"))
        return units

    def parse(self, client: str, unit: Unit) -> Parsed:
        tracker = SkillTracker()
        records = []
        with unit.path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except (ValueError, TypeError) as exc:
                    raise ValueError("invalid JSONL record") from exc
                if isinstance(obj, dict):
                    records.append(obj)
        if not records:
            return Parsed()

        project = ""
        title = ""
        session_id = unit.path.stem
        for obj in records:
            typ = obj.get("type")
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            if typ == "session_meta":
                project = project or norm_project(str(payload.get("cwd") or ""))
                sid = payload.get("session_id") or payload.get("id")
                if sid:
                    session_id = str(sid)
            elif not title:
                text = ""
                if typ == "event_msg" and payload.get("type") == "user_message":
                    text = user_text(payload.get("message"))
                elif typ == "response_item" and payload.get("role") == "user":
                    text = user_text(payload.get("content"))
                if text.strip() and not self._injected_context(text):
                    title = redact_text(text, 80)

        primary = {}
        fallback = []
        for obj in records:
            typ = obj.get("type")
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            ts = parse_ts(obj.get("timestamp"))
            if typ == "event_msg" and payload.get("type") == "user_message":
                tracker.start(payload.get("message"))
            elif typ == "response_item" and payload.get("role") == "user":
                tracker.start(payload.get("content"))
            elif typ == "response_item" and payload.get("type") in ("function_call", "custom_tool_call"):
                tracker.tool(payload)
            if typ == "token_usage_record":
                rid = payload.get("response_id")
                usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else None
                if not rid or not usage:
                    continue
                model = str(payload.get("model") or "")
                conv = str(payload.get("thread_id") or payload.get("session_id") or session_id)
                role = "auto-review" if model == "codex-auto-review" else "main"
                row = self._row(client, conv, rid, ts, model, "", str(payload.get("session_id") or session_id),
                                project, role, usage, unit.source_file, usage)
                tracker.bind(row)
                if row:
                    primary[rid] = row
            elif typ == "event_msg" and payload.get("type") == "raw_response_completed":
                rid = payload.get("response_id")
                usage = payload.get("token_usage") if isinstance(payload.get("token_usage"), dict) else None
                if not rid or not usage:
                    continue
                guardian = payload.get("guardian") if isinstance(payload.get("guardian"), dict) else {}
                model = str(guardian.get("model") or "codex-auto-review")
                row = self._row(client, session_id, rid, ts, model, "", session_id,
                                project, "auto-review", usage, unit.source_file, usage)
                if row and rid not in primary:
                    primary[rid] = row
            elif typ == "event_msg" and payload.get("type") == "token_count":
                info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                usage = info.get("last_token_usage")
                if isinstance(usage, dict):
                    rid = "token-count-%s" % obj.get("ordinal", len(fallback))
                    fallback.append((rid, ts, usage, tracker.turn))

        calls = list(primary.values())
        if not primary:
            # Older logs only carry cumulative token_count events without a response id.
            for rid, ts, usage, turn in fallback:
                row = self._row(client, session_id, rid, ts, "", "", session_id, project, "main",
                                usage, unit.source_file, usage)
                if row:
                    row["_turn"] = turn
                    calls.append(row)
        if not calls:
            return Parsed()
        conv_ids = {c["conversation_id"] for c in calls}
        convs = []
        for cid in conv_ids:
            conv_calls = [c for c in calls if c["conversation_id"] == cid]
            convs.append(conversation_row(client, cid, title, project, conv_calls))
        return Parsed(calls=calls, conversations=convs)

    @staticmethod
    def _injected_context(text: str) -> bool:
        head = text.lstrip()[:200].lower()
        markers = ("# agents.md", "agents.md instructions", "<environment_context>", "<permissions",
                   "<user_instructions>", "you are codex", "you are an ai", "<system", "system:")
        return head.startswith(markers)

    def _row(self, client, conv, rid, ts, model, provider, _sid, project, role, usage, source_file, raw):
        inp = int(usage.get("input_tokens") or 0)
        details = usage.get("input_tokens_details") or {}
        cached = int(usage.get("cached_input_tokens", details.get("cached_tokens")) or 0)
        ttl = details.get("cache_write_tokens_details") or {}
        writes = {"30m": int(ttl.get("ttl_30m_tokens") or 0), "12h": int(ttl.get("ttl_12h_tokens") or 0)}
        cw = int(usage.get("cache_write_input_tokens", details.get("cache_write_tokens")) or sum(writes.values()))
        out = int(usage.get("output_tokens") or 0)
        reasoning = int(usage.get("reasoning_output_tokens") or
                        (usage.get("output_tokens_details") or {}).get("reasoning_tokens") or 0)
        # Responses counts reads and writes inside input. Some gateways report writes separately.
        separate = cw and int(usage.get("total_tokens") or 0) == inp + cw + out
        uncached = inp - cached - (0 if separate else cw)
        if uncached < 0:
            raise ValueError("inconsistent cache breakdown")
        row = make_call(
            client, conv, rid, ts, model=model, provider=provider, project=project, role=role,
            input_uncached=uncached, cache_read=cached, cache_write=cw, output=out,
            reasoning=reasoning, source_file=source_file, raw=raw,
        )
        if row and ttl:
            row["_write_ttl"] = writes
        return row
