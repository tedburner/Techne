"""OpenCode local database (message and session_message tables)."""
from __future__ import annotations

import json
from pathlib import Path

from usage_common import env_home, norm_project, parse_ts, redact_text, split_model, sqlite_signature
from techne_sources import _SqliteSnapshot
from .base import Parsed, Unit, conversation_row, make_call


class OpenCodeAdapter:
    clients = ("opencode",)

    def _db(self) -> Path:
        return self._root() / "opencode.db"

    def _root(self) -> Path:
        return env_home("OPENCODE_HOME", env_home("XDG_DATA_HOME", Path.home() / ".local" / "share") / "opencode")

    def available(self, client: str) -> bool:
        return self._root().is_dir()

    def discover(self, client: str):
        db = self._db()
        if not db.is_file():
            return []
        sig = sqlite_signature(db)
        return [Unit(client, db, sig, "sqlite")]

    def parse(self, client: str, unit: Unit) -> Parsed:
        with _SqliteSnapshot(unit.path) as con:
            tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
            if not tables.intersection({"session_message", "message"}):
                raise ValueError("missing message tables")
            sessions = {}
            for table in ("session", "session_v2"):
                if table not in tables:
                    continue
                cols = {r[1] for r in con.execute("pragma table_info(%s)" % table)}
                if "id" not in cols:
                    continue
                pick = [c for c in ("id", "title", "directory", "parent_id") if c in cols]
                for row in con.execute("select %s from %s" % (",".join(pick), table)):
                    d = dict(row)
                    sessions[str(d.get("id"))] = d

            calls = {}
            sm_sessions = set()
            if "session_message" in tables:
                sm_cols = {r[1] for r in con.execute("pragma table_info(session_message)")}
                if not {"id", "session_id", "type", "data"} <= sm_cols:
                    raise ValueError("incomplete message schema")
                created = "time_created" if "time_created" in sm_cols else "NULL"
                for row in con.execute(
                        "select id, session_id, %s as time_created, data from session_message where type='assistant'" % created):
                    data = self._loads(row["data"])
                    if self._is_cancelled_without_tokens(data):
                        continue
                    parsed = self._from_assistant(client, row["id"], str(row["session_id"]),
                                                  row["time_created"], data, sessions, "sm", unit.source_file)
                    if parsed:
                        calls[str(row["id"])] = parsed
                        sm_sessions.add(str(row["session_id"]))
            if "message" in tables:
                mcols = {r[1] for r in con.execute("pragma table_info(message)")}
                if not {"id", "session_id", "data"} <= mcols:
                    raise ValueError("incomplete message schema")
                time_col = "time_created" if "time_created" in mcols else "NULL"
                for row in con.execute(
                        "select id, session_id, %s as tc, data from message" % time_col):
                    if str(row["session_id"]) in sm_sessions:
                        continue
                    data = self._loads(row["data"])
                    if not data.get("role"):
                        raise ValueError("missing message role")
                    if data.get("role") != "assistant":
                        continue
                    if self._is_cancelled_without_tokens(data):
                        continue
                    parsed = self._from_assistant(client, row["id"], str(row["session_id"]),
                                                  row["tc"], data, sessions, "old", unit.source_file)
                    if parsed:
                        calls[str(row["id"])] = parsed

        if not calls:
            return Parsed()
        rows = list(calls.values())
        conv_ids = {c["conversation_id"] for c in rows}
        convs = []
        for cid in conv_ids:
            meta = sessions.get(cid) or {}
            project = norm_project(str(meta.get("directory") or ""))
            rows_c = [c for c in rows if c["conversation_id"] == cid]
            for c in rows_c:
                c["project_path"] = project or c["project_path"]
            convs.append(conversation_row(client, cid, redact_text(str(meta.get("title") or ""), 80), project, rows_c))
        return Parsed(calls=rows, conversations=convs)

    @staticmethod
    def _loads(text):
        obj = json.loads(text)
        if not isinstance(obj, dict):
            raise ValueError("invalid message data")
        return obj

    @staticmethod
    def _is_cancelled_without_tokens(data: dict) -> bool:
        if data.get("tokens") is not None:
            return False
        finish = str(data.get("finish") or "").strip().lower()
        return bool(data.get("error") or finish in ("cancelled", "canceled", "aborted", "error"))

    def _from_assistant(self, client, mid, conv, row_time, data, sessions, layout, source_file):
        tokens = data.get("tokens")
        if not isinstance(tokens, dict) or not {"input", "output"} <= tokens.keys():
            raise ValueError("missing assistant counters")
        if not mid or not conv or conv == "None" or not isinstance(tokens.get("cache", {}), dict):
            raise ValueError("invalid assistant record")
        model = data.get("model")
        provider = ""
        model_name = ""
        if isinstance(model, dict):
            provider = str(model.get("providerID") or "")
            model_name = str(model.get("id") or "")
        elif isinstance(model, str):
            provider, model_name = split_model(model)
        if not model_name:
            provider, model_name = split_model(str(data.get("modelID") or ""), str(data.get("providerID") or ""))
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
        inp = int(tokens.get("input") or 0)
        out = int(tokens.get("output") or 0)
        reasoning = int(tokens.get("reasoning") or 0)
        cr = int(cache.get("read") or 0)
        cw = int(cache.get("write") or 0)
        time_obj = data.get("time") if isinstance(data.get("time"), dict) else {}
        ts = parse_ts(time_obj.get("created") or row_time)
        if not ts and any((inp, out, reasoning, cr, cw)):
            raise ValueError("missing timestamp")
        cost = data.get("cost")
        session_meta = sessions.get(conv) or {}
        role = "subagent" if session_meta.get("parent_id") else "main"
        project = norm_project(str((data.get("path") or {}).get("cwd") if isinstance(data.get("path"), dict) else ""))
        return make_call(
            client, conv, str(mid), ts,
            model=model_name, provider=provider, project=project, role=role,
            input_uncached=inp, cache_read=cr, cache_write=cw,
            output=out if tokens.get("total") == inp + cr + cw + out else out + reasoning, reasoning=reasoning,
            cost=cost, currency="USD",
            source_file=source_file, raw=tokens,
        )
