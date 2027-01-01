"""Alma desktop agent usage ledger (chat_threads.db)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from usage_common import env_home, norm_project, parse_ts, redact_text, split_model, sqlite_signature
from techne_sources import _SqliteSnapshot
from .base import Parsed, Unit, conversation_row, make_call


class AlmaAdapter:
    clients = ("alma",)

    def _db(self) -> Path:
        override = os.environ.get("ALMA_HOME")
        if override:
            return Path(override).expanduser() / "chat_threads.db"
        if os.name == "nt":
            appdata = os.environ.get("APPDATA")
            base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
            return base / "alma" / "chat_threads.db"
        if sys.platform == "darwin":
            return Path.home() / "Library" / "Application Support" / "alma" / "chat_threads.db"
        return env_home("XDG_CONFIG_HOME", Path.home() / ".config") / "alma" / "chat_threads.db"

    def available(self, client: str) -> bool:
        return self._db().parent.is_dir()

    def discover(self, client: str):
        db = self._db()
        if not db.is_file():
            return []
        sig = sqlite_signature(db)
        return [Unit(client, db, sig, "sqlite")]

    def parse(self, client: str, unit: Unit) -> Parsed:
        calls = []
        threads = {}
        with _SqliteSnapshot(unit.path) as con:
            tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
            if "usage_records" not in tables:
                raise ValueError("missing usage_records table")
            if "chat_threads" in tables:
                cols = {r[1] for r in con.execute("pragma table_info(chat_threads)")}
                pick = [c for c in ("id", "title", "workspace_id") if c in cols]
                for r in con.execute("select %s from chat_threads" % ",".join(pick)):
                    d = dict(r)
                    threads[str(d.get("id"))] = d
            trace_join = ""
            trace_cols = []
            if "agent_op_traces" in tables:
                trace_cols = {r[1] for r in con.execute("pragma table_info(agent_op_traces)")}
                if "message_id" in trace_cols:
                    trace_join = " left join agent_op_traces t on t.message_id = u.message_id"
            cols = {r[1] for r in con.execute("pragma table_info(usage_records)")}
            select_cols = [c for c in (
                "u.id", "u.thread_id", "u.model", "u.provider_id", "u.input_tokens", "u.output_tokens",
                "u.cached_input_tokens", "u.cache_write_input_tokens", "u.reasoning_tokens", "u.total_tokens",
                "u.timestamp", "u.created_at") if c.split(".")[1] in cols]
            if "started_at" in trace_cols:
                select_cols.append("t.started_at")
            if "ended_at" in trace_cols:
                select_cols.append("t.ended_at")
            query = "select %s from usage_records u%s order by u.timestamp" % (",".join(select_cols), trace_join)
            for r in con.execute(query):
                d = dict(r)
                total = int(d.get("total_tokens") or 0)
                inp = int(d.get("input_tokens") or 0)
                out = int(d.get("output_tokens") or 0)
                if total <= 0 or inp + out <= 0:
                    continue
                cached = int(d.get("cached_input_tokens") or 0)
                cw = int(d.get("cache_write_input_tokens") or 0)
                reasoning = int(d.get("reasoning_tokens") or 0)
                raw_provider = str(d.get("provider_id") or "")
                provider, model = split_model(str(d.get("model") or ""), raw_provider)
                bridge = raw_provider if raw_provider.endswith("-acp") else ""
                conv = str(d.get("thread_id") or "unknown")
                ts = parse_ts(d.get("started_at") or d.get("timestamp") or d.get("created_at"))
                ts_end = parse_ts(d.get("ended_at") or d.get("created_at") or d.get("timestamp"))
                thread = threads.get(conv) or {}
                project = norm_project(str(thread.get("workspace_id") or ""))
                row = make_call(
                    client, conv, str(d.get("id")), ts, ts_end=ts_end,
                    model=model, provider=provider, project=project,
                    role="bridge" if bridge else "main",
                    input_uncached=max(0, inp - cached - (cw if total == inp + out else 0)),
                    cache_read=cached, cache_write=cw,
                    output=out, reasoning=reasoning, bridge=bridge,
                    source_file=unit.source_file,
                    raw={k: d.get(k) for k in ("input_tokens", "output_tokens", "cached_input_tokens",
                                               "cache_write_input_tokens", "reasoning_tokens", "total_tokens")},
                )
                if row:
                    calls.append(row)
        if not calls:
            return Parsed()
        conv_ids = {c["conversation_id"] for c in calls}
        convs = []
        for cid in conv_ids:
            thread = threads.get(cid) or {}
            rows_c = [c for c in calls if c["conversation_id"] == cid]
            body = str(thread.get("title") or "")
            convs.append(conversation_row(
                client, cid, redact_text(body, 80), norm_project(str(thread.get("workspace_id") or "")), rows_c))
        return Parsed(calls=calls, conversations=convs)
