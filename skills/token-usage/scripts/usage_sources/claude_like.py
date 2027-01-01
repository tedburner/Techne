"""Claude Code and Qoder share the same JSONL session layout."""
from __future__ import annotations

import json
from pathlib import Path

from usage_common import env_home, user_text, norm_project, parse_ts, redact_text, split_model, stat_signature
from usage_skills import SkillTracker
from .base import Parsed, Unit, conversation_row, make_call


class ClaudeLikeAdapter:
    clients = ("claude-code", "qoder", "qoder-cn")

    def _root(self, client: str) -> Path:
        if client == "claude-code":
            return env_home("CLAUDE_CONFIG_DIR", Path.home() / ".claude")
        if client == "qoder":
            return env_home("QODER_HOME", Path.home() / ".qoder")
        return env_home("QODER_CN_HOME", Path.home() / ".qoder-cn")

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
        sf = unit.source_file
        with unit.path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except (ValueError, TypeError) as exc:
                    raise ValueError("invalid JSONL record") from exc
                msg = obj.get("message") if isinstance(obj.get("message"), dict) else None
                if not project and obj.get("cwd"):
                    project = norm_project(str(obj["cwd"]))
                typ = obj.get("type")
                if typ == "assistant" and msg and isinstance(msg.get("content"), list):
                    for block in msg["content"]:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            tracker.tool(block)
                if typ == "user" and msg:
                    origin = obj.get("origin")
                    if obj.get("isMeta") or (isinstance(origin, dict) and origin.get("kind") not in (None, "human")):
                        continue
                    tracker.start(msg.get("content"))
                    if not title:
                        title = redact_text(user_text(msg.get("content")), 80)
                if typ != "assistant" or not msg:
                    continue
                usage = msg.get("usage")
                if not isinstance(usage, dict):
                    continue
                call_id = msg.get("id") or obj.get("uuid")
                if not call_id:
                    continue
                inp = int(usage.get("input_tokens") or 0)
                cr = int(usage.get("cache_read_input_tokens") or 0)
                cw = int(usage.get("cache_creation_input_tokens") or 0)
                creation = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
                if not cw and creation:
                    cw = int(creation.get("ephemeral_5m_input_tokens") or 0) + int(creation.get("ephemeral_1h_input_tokens") or 0)
                out = int(usage.get("output_tokens") or 0)
                details = usage.get("output_tokens_details") if isinstance(usage.get("output_tokens_details"), dict) else {}
                think = int(details.get("thinking_tokens") or 0)
                provider, model = split_model(str(msg.get("model") or ""))
                conv = str(obj.get("sessionId") or unit.hint.get("conv") or unit.path.stem)
                row = make_call(
                    client, conv, str(call_id), parse_ts(obj.get("timestamp")),
                    model=model, provider=provider, project=project,
                    role="subagent" if obj.get("isSidechain") else "main",
                    input_uncached=inp, cache_read=cr, cache_write=cw, output=out,
                    reasoning=think, source_file=sf, raw=usage,
                )
                tracker.bind(row)
                if row:
                    if creation and model.lower().startswith("claude-"):
                        row["_write_ttl"] = {"1h": int(creation.get("ephemeral_1h_input_tokens") or 0),
                                             "5m": int(creation.get("ephemeral_5m_input_tokens") or 0)}
                    # Streaming snapshots repeat message.id; the last row is the final usage.
                    calls[str(call_id)] = row
        if not calls:
            return Parsed()
        conv_ids = {c["conversation_id"] for c in calls.values()}
        convs = [conversation_row(client, cid, title if len(conv_ids) == 1 else "", project, list(calls.values()))
                 for cid in conv_ids]
        return Parsed(calls=list(calls.values()), conversations=convs)
