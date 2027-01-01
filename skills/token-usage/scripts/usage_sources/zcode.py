"""ZCode CLI model_usage ledger."""
from __future__ import annotations

from pathlib import Path

from usage_common import env_home, norm_project, redact_text, parse_ts, sqlite_signature
from techne_sources import _SqliteSnapshot
from .base import Parsed, Unit, conversation_row, make_call


class ZCodeAdapter:
    clients = ("zcode",)

    def _root(self) -> Path:
        return env_home("ZCODE_HOME", Path.home() / ".zcode")

    def _db(self) -> Path:
        return self._root() / "cli" / "db" / "db.sqlite"

    def available(self, client: str) -> bool:
        return self._root().is_dir()

    def discover(self, client: str):
        db = self._db()
        if not db.is_file():
            return []
        sig = sqlite_signature(db)
        return [Unit(client, db, sig, "sqlite")]

    def parse(self, client: str, unit: Unit) -> Parsed:
        calls = []
        with _SqliteSnapshot(unit.path) as con:
            tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
            if "model_usage" not in tables:
                raise ValueError("missing model_usage table")
            titles, projects = {}, {}
            if "session" in tables:
                cols = {r[1] for r in con.execute("pragma table_info(session)")}
                id_col = "id" if "id" in cols else "session_id"
                if "directory" in cols:
                    projects = {str(k): norm_project(v) for k, v in con.execute(
                        "select %s, directory from session" % id_col)}
                for col in ("title", "name"):
                    if col in cols:
                        id_col = "id" if "id" in cols else "session_id"
                        try:
                            for row in con.execute("select %s, %s from session" % (id_col, col)):
                                if row[1]:
                                    titles[str(row[0])] = redact_text(str(row[1]))
                        except Exception:
                            pass
                        break
            for r in con.execute(
                    "select id, session_id, model_id, provider_id, query_source, agent, status, "
                    "started_at, completed_at, input_tokens, output_tokens, reasoning_tokens, "
                    "cache_creation_input_tokens, cache_read_input_tokens, "
                    "provider_total_tokens, computed_total_tokens, raw_usage_json "
                    "from model_usage order by started_at"):
                inp = int(r["input_tokens"] or 0)
                out = int(r["output_tokens"] or 0)
                reasoning = int(r["reasoning_tokens"] or 0)
                cr = int(r["cache_read_input_tokens"] or 0)
                cw = int(r["cache_creation_input_tokens"] or 0)
                if inp + out + cr + cw <= 0 and not reasoning:
                    continue
                uncached = max(0, inp - cr)
                reported_total = r["computed_total_tokens"] or r["provider_total_tokens"]
                if cw and reported_total in (inp + out, inp + out + reasoning) and reported_total != inp + cw + out:
                    uncached = max(0, uncached - cw)
                base = uncached + cr + cw + out
                if reasoning and reported_total:
                    if abs(base - reported_total) < 1:
                        out_final = out  # reasoning is already part of output
                    elif abs(base + reasoning - reported_total) < 1:
                        out_final = out + reasoning  # reasoning reported separately
                    else:
                        out_final = out
                else:
                    out_final = out
                source = str(r["query_source"] or "")
                role = source if source in ("subagent", "session_title", "compact") else "main"
                ts = parse_ts(r["started_at"] or r["completed_at"])
                provider_id = str(r["provider_id"] or "")
                if provider_id.startswith("account:"):
                    provider_id = ""
                row = make_call(
                    client, str(r["session_id"] or "unknown"), str(r["id"]), ts,
                    model=str(r["model_id"] or ""), provider=provider_id,
                    project=projects.get(str(r["session_id"]), ""), role=role, input_uncached=uncached, cache_read=cr, cache_write=cw,
                    output=out_final, reasoning=reasoning,
                    source_file=unit.source_file, raw=r["raw_usage_json"],
                )
                if row:
                    calls.append(row)
        if not calls:
            return Parsed()
        conv_ids = {c["conversation_id"] for c in calls}
        convs = [conversation_row(client, cid, titles.get(cid, ""), projects.get(cid, ""),
                                  [c for c in calls if c["conversation_id"] == cid]) for cid in conv_ids]
        return Parsed(calls=calls, conversations=convs)
