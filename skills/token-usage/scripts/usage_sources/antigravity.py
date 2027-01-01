"""Antigravity desktop app and CLI transcripts."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from techne_sources import _SqliteSnapshot
from usage_common import env_home, norm_project, sqlite_signature, parse_ts, redact_text, split_model, stat_signature
from usage_skills import SkillTracker
from .base import Parsed, Unit, conversation_row, make_call


class AntigravityAdapter:
    clients = ("antigravity-cli", "antigravity-app")

    def _root(self, client: str) -> Path:
        gemini = env_home("GEMINI_HOME", Path.home() / ".gemini")
        if client == "antigravity-cli":
            return env_home("ANTIGRAVITY_CLI_HOME", gemini / "antigravity-cli")
        return env_home("ANTIGRAVITY_APP_HOME", gemini / "antigravity")

    def available(self, client: str) -> bool:
        return self._root(client).is_dir()

    def _summaries(self, client):
        db = self._root(client) / "conversation_summaries.db"
        if not db.is_file():
            return {}
        signature = sqlite_signature(db)
        cache = getattr(self, "_cache", {})
        if db in cache and cache[db][0] == signature:
            return cache[db][1]
        summaries, parents = {}, {}
        with _SqliteSnapshot(db) as con:
            cols = {r[1] for r in con.execute("pragma table_info(conversation_summaries)")}
            pick = [c for c in ("conversation_id", "title", "workspace_uris",
                                "parent_conversation_id", "nesting_depth") if c in cols]
            if "conversation_id" not in cols:
                raise ValueError("missing conversation_summaries.conversation_id")
            for row in con.execute("select %s from conversation_summaries" % ",".join(pick)):
                data = dict(row)
                try:
                    workspaces = json.loads(data.get("workspace_uris") or "[]")
                except (TypeError, ValueError):
                    workspaces = []
                project = norm_project(workspaces[0]) if isinstance(workspaces, list) and len(workspaces) == 1 else ""
                child = data.get("parent_conversation_id") or (data.get("nesting_depth") or 0) > 0
                sid = str(row["conversation_id"])
                parents[sid] = data.get("parent_conversation_id")
                summaries[sid] = {
                    "title": redact_text(data.get("title")), "project": project,
                    "role": "subagent" if child else "main",
                }
        for sid, meta in summaries.items():
            parent, visited = parents[sid], {sid}
            while not meta["title"] and parent in summaries and parent not in visited:
                visited.add(parent)
                if summaries[parent]["title"]:
                    meta["parent_title"] = summaries[parent]["title"]
                    break
                parent = parents[parent]
        self._cache = {**cache, db: (signature, summaries)}
        return summaries

    def discover(self, client: str):
        brain = self._root(client) / "brain"
        if not brain.is_dir():
            return []
        units = []
        summaries = self._summaries(client)
        for conv_dir in sorted(p for p in brain.iterdir() if p.is_dir()):
            logs = conv_dir / ".system_generated" / "logs"
            if not logs.is_dir():
                continue
            chosen = logs / "transcript_full.jsonl"
            if not chosen.is_file():
                chosen = logs / "transcript.jsonl"
            if not chosen.is_file():
                continue

            meta = summaries.get(conv_dir.name, {})
            annotation = self._root(client) / "annotations" / (conv_dir.name + ".pbtxt")
            digest = hashlib.sha256(json.dumps(meta, sort_keys=True).encode()).hexdigest()
            units.append(Unit(client, chosen, stat_signature(chosen, annotation) + digest,
                              "jsonl", {"conv": conv_dir.name, **meta}))
        return units

    def _title(self, client: str, conv: str) -> str:
        path = self._root(client) / "annotations" / (conv + ".pbtxt")
        try:
            head = path.read_text(encoding="utf-8", errors="replace")[:2000]
        except OSError:
            return ""
        m = re.search(r'title\s*:\s*"((?:[^"\\]|\\.)*)"', head)
        if not m:
            return ""
        title = m.group(1).replace('\\"', '"').replace("\\n", " ").replace("\\\\", "\\")
        return redact_text(title, 80)

    def parse(self, client: str, unit: Unit) -> Parsed:
        tracker = SkillTracker()
        conv = unit.hint.get("conv") or unit.path.parents[2].name
        calls = {}
        with unit.path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except (ValueError, TypeError) as exc:
                    raise ValueError("invalid JSONL record") from exc
                if obj.get("type") == "USER_INPUT":
                    tracker.start(obj.get("content"))
                if obj.get("type") != "PLANNER_RESPONSE":
                    continue
                for tool in obj.get("tool_calls") or []:
                    tracker.tool(tool)
                if obj.get("input_tokens") is None and obj.get("output_tokens") is None:
                    continue
                call_id = obj.get("response_id") or "step-%s-%s" % (
                    obj.get("step_index", ""), obj.get("created_at", ""))
                provider, model = split_model(str(obj.get("model") or ""))
                row = make_call(
                    client, conv, str(call_id), parse_ts(obj.get("created_at")),
                    model=model, provider=provider, project=unit.hint.get("project", ""),
                    role=unit.hint.get("role", "main"),
                    input_uncached=int(obj.get("input_tokens") or 0),
                    cache_read=int(obj.get("cache_read_tokens") or 0),
                    cache_write=int(obj.get("cache_write_tokens") or 0),
                    output=int(obj.get("output_tokens") or 0),
                    reasoning=int(obj.get("thinking_tokens") or 0),
                    source_file=unit.source_file, raw={k: obj.get(k) for k in (
                        "step_index", "model", "input_tokens", "cache_read_tokens", "output_tokens", "response_id")},
                )
                tracker.bind(row)
                if row:
                    calls[str(call_id)] = row
        if not calls:
            return Parsed()
        rows = list(calls.values())
        title = unit.hint.get("title") or self._title(client, conv)
        if not title and unit.hint.get("parent_title"):
            title = redact_text("子代理 · %s · %s" % (conv[:8], unit.hint["parent_title"]))
        return Parsed(calls=rows, conversations=[
            conversation_row(client, conv, title, unit.hint.get("project", ""), rows)])
