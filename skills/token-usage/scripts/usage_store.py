"""SQLite ledger and query layer for token-usage."""
from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager, nullcontext
from copy import copy
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from usage_common import readonly_uri, usage_home

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_calls (
    client TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    ts_end INTEGER,
    model TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    project_path TEXT NOT NULL DEFAULT '',
    agent_role TEXT NOT NULL DEFAULT 'main',
    input_uncached INTEGER NOT NULL DEFAULT 0,
    cache_read INTEGER NOT NULL DEFAULT 0,
    cache_write INTEGER NOT NULL DEFAULT 0,
    output INTEGER NOT NULL DEFAULT 0,
    reasoning INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    cost_reported REAL,
    cost_currency TEXT NOT NULL DEFAULT '',
    cost_est REAL,
    bridge TEXT NOT NULL DEFAULT '',
    suppressed INTEGER NOT NULL DEFAULT 0,
    source_file TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL DEFAULT '',
    synced_at INTEGER NOT NULL,
    skill_data TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (client, conversation_id, call_id, source_file)
);
CREATE INDEX IF NOT EXISTS idx_source_calls_ts ON source_calls(ts);
CREATE INDEX IF NOT EXISTS idx_source_calls_client ON source_calls(client);
CREATE INDEX IF NOT EXISTS idx_source_calls_model ON source_calls(model);
CREATE INDEX IF NOT EXISTS idx_source_calls_winner ON source_calls(client, conversation_id, call_id, ts, source_file);
CREATE INDEX IF NOT EXISTS idx_source_calls_source ON source_calls(client, source_file);
CREATE TABLE IF NOT EXISTS conversations (
    client TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    project_path TEXT NOT NULL DEFAULT '',
    created_at INTEGER,
    updated_at INTEGER,
    PRIMARY KEY (client, conversation_id)
);
CREATE TABLE IF NOT EXISTS files (
    client TEXT NOT NULL,
    path TEXT NOT NULL,
    signature TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (client, path)
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""

CALL_COLUMNS = (
    "client", "conversation_id", "call_id", "ts", "ts_end", "model", "provider",
    "project_path", "agent_role", "input_uncached", "cache_read", "cache_write",
    "output", "reasoning", "total", "cost_reported", "cost_currency", "cost_est",
    "bridge", "suppressed", "source_file", "raw_json", "synced_at", "skill_data",
)

SUM_COLUMNS = (
    "coalesce(sum(input_uncached),0) input_uncached, "
    "coalesce(sum(cache_read),0) cache_read, "
    "coalesce(sum(cache_write),0) cache_write, "
    "coalesce(sum(output),0) output, "
    "coalesce(sum(reasoning),0) reasoning, "
    "coalesce(sum(total),0) total, "
    "coalesce(sum(case when cost_currency in ('', 'USD') then cost_reported end),0) cost_reported, "
    "coalesce(sum(case when cost_est is not null then total end),0) priced_tokens, "
    "coalesce(sum(case when cost_est is null then total end),0) unpriced_tokens, "
    "coalesce(sum(case when cost_est is null and model='' then total end),0) unknown_model_tokens, "
    "sum(cost_est) cost_est"
)

CONV_SORTS = {
    "total": "total desc, last_ts desc",
    "recent": "last_ts desc, total desc",
    "calls": "calls desc, last_ts desc",
    "cost": "cost_est desc, total desc",
}

DIMS = {
    "client": "client",
    "model": "model",
    "project": "project_path",
    "agent": "agent_role",
    "day": "date(ts/1000,'unixepoch','localtime')",
}


class Store:
    def __init__(self, home: Optional[Path] = None, create: bool = True):
        self.home = Path(home) if home else usage_home()
        self.db_path = self.home / "usage.db"
        if create:
            self.home.mkdir(parents=True, exist_ok=True)
            self.con = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
            self.con.row_factory = sqlite3.Row
            self.con.execute("pragma journal_mode=WAL")
            self.con.execute("pragma synchronous=NORMAL")
            self.con.executescript(SCHEMA)
            self._ensure_meta()
        else:
            if not self.db_path.exists():
                raise FileNotFoundError("usage ledger not found: %s" % self.db_path)
            self.con = sqlite3.connect(readonly_uri(self.db_path), uri=True, timeout=15.0, check_same_thread=False)
            self.con.row_factory = sqlite3.Row

    def _ensure_meta(self):
        with self.con:
            self.con.execute("begin immediate")
            version = self.get_meta("schema_version")
            if version == str(SCHEMA_VERSION):
                return
            if version not in ("", "1"):
                raise RuntimeError("账本版本不兼容，请升级技能")
            if self.con.execute("select 1 from sqlite_master where type='table' and name='calls'").fetchone():
                # Keep old snapshots even for clients which are no longer installed.
                cols = {r[1] for r in self.con.execute("pragma table_info(calls)")}
                names = ",".join(c for c in CALL_COLUMNS if c in cols)
                self.con.execute(f"insert into source_calls({names}) select {names} from calls")
                self.con.execute("drop table calls")
                self.con.execute("delete from meta where k='last_sync_json'")
            # Latest timestamp wins, with a stable tie break independent of scan order.
            self.con.execute("""
                create view calls as select c.* from source_calls c
                where not exists (
                    select 1 from source_calls newer
                    where newer.client=c.client and newer.conversation_id=c.conversation_id
                      and newer.call_id=c.call_id and (newer.ts,newer.source_file) > (c.ts,c.source_file)
                )
            """)
            self.con.execute("insert or replace into meta values ('schema_version',?)", (str(SCHEMA_VERSION),))

    @contextmanager
    def sync_transaction(self):
        """Serialize writers before discovery. WAL readers see the previous complete generation."""
        with closing(sqlite3.connect(self.db_path, timeout=30)) as con, con:
            con.row_factory = sqlite3.Row
            con.execute("begin immediate")
            writer = copy(self)
            writer.con = con
            yield writer

    def _write(self):
        return nullcontext() if self.con.in_transaction else self.con

    def close(self):
        try:
            self.con.close()
        except Exception:
            pass

    def get_meta(self, key: str, default: str = "") -> str:
        row = self.con.execute("select v from meta where k=?", (key,)).fetchone()
        return row["v"] if row else default

    def set_meta(self, key: str, value: str):
        with self._write():
            self.con.execute("insert or replace into meta(k,v) values(?,?)", (key, str(value)))

    # ---- sync primitives -------------------------------------------------

    def file_state(self, client: str, path: str) -> Optional[dict]:
        row = self.con.execute("select * from files where client=? and path=?", (client, path)).fetchone()
        return dict(row) if row else None

    def file_signatures(self, client: str) -> Dict[str, str]:
        rows = self.con.execute("select path, signature from files where client=?", (client,)).fetchall()
        return {r["path"]: r["signature"] for r in rows}

    def update_signature(self, client, path, signature):
        with self._write():
            self.con.execute("update files set signature=? where client=? and path=?", (signature, client, path))

    def replace_source(self, client: str, source_file: str, signature: str,
                       calls: List[dict], conversations: List[dict]) -> int:
        from usage_common import now_ms
        now = now_ms()
        with self._write():
            self.con.execute("delete from source_calls where client=? and source_file=?", (client, source_file))
            rows = [tuple(source_file if col == "source_file" else c.get(col, "" if col == "skill_data" else None)
                          for col in CALL_COLUMNS) for c in calls]
            if rows:
                self.con.executemany(
                    "insert or replace into source_calls(%s) values(%s)" % (
                        ",".join(CALL_COLUMNS), ",".join("?" * len(CALL_COLUMNS))),
                    rows,
                )
            conv_rows = []
            for conv in conversations:
                conv_rows.append((
                    client, conv["conversation_id"], conv.get("title") or "",
                    conv.get("project_path") or "", conv.get("created_at"), conv.get("updated_at"),
                ))
            if conv_rows:
                self.con.executemany(
                    """
                    insert into conversations(client, conversation_id, title, project_path, created_at, updated_at)
                    values(?,?,?,?,?,?)
                    on conflict(client, conversation_id) do update set
                        title = case when excluded.title != '' then excluded.title else conversations.title end,
                        project_path = case when excluded.project_path != '' then excluded.project_path else conversations.project_path end,
                        created_at = case
                            when conversations.created_at is null then excluded.created_at
                            when excluded.created_at is null then conversations.created_at
                            else min(conversations.created_at, excluded.created_at) end,
                        updated_at = case
                            when conversations.updated_at is null then excluded.updated_at
                            when excluded.updated_at is null then conversations.updated_at
                            else max(conversations.updated_at, excluded.updated_at) end
                    """,
                    conv_rows,
                )
            self.con.execute(
                "insert into files(client, path, signature, updated_at) values(?,?,?,?) "
                "on conflict(client, path) do update set signature=excluded.signature, updated_at=excluded.updated_at",
                (client, source_file, signature, now),
            )
        return len(rows)

    def prune_missing(self, client: str, seen: Iterable[str], force: bool = False) -> int:
        seen_set = set(seen)
        rows = self.con.execute("select path from files where client=?", (client,)).fetchall()
        stale = [r["path"] for r in rows if r["path"] not in seen_set]
        if stale or force:
            with self._write():
                for path in stale:
                    self.con.execute("delete from source_calls where client=? and source_file=?", (client, path))
                    self.con.execute("delete from files where client=? and path=?", (client, path))
                self.con.execute(
                    "delete from conversations where client=? and not exists ("
                    "select 1 from calls c where c.client=conversations.client "
                    "and c.conversation_id=conversations.conversation_id)", (client,),
                )
        return len(stale)

    def apply_bridge_suppression(self, mapping: Dict[str, Iterable[str]]) -> int:
        """Match a native conversation sum or a single call within the bridge window."""
        rows = self.con.execute(
            "select client, conversation_id, call_id, bridge, ts, ts_end, output from calls where bridge != ''"
        ).fetchall()
        suppressed = 0
        with self._write():
            self.con.execute("update source_calls set suppressed=0 where suppressed != 0")
            for r in rows:
                upstream = list(mapping.get(r["bridge"], []))
                if not upstream:
                    continue
                start = r["ts"] - 5000
                end = (r["ts_end"] or r["ts"]) + 5000
                marks = ",".join("?" * len(upstream))
                matched = self.con.execute(
                    "select 1 from calls where bridge='' and client in (%s) and ts between ? and ? "
                    "group by client, conversation_id "
                    "having abs(sum(output)-?) <= 1 or min(abs(output-?)) <= 1 limit 1" % marks,
                    (*upstream, start, end, r["output"], r["output"]),
                ).fetchone()
                if matched:
                    self.con.execute(
                        "update source_calls set suppressed=1 where client=? and conversation_id=? and call_id=?",
                        (r["client"], r["conversation_id"], r["call_id"]),
                    )
                    suppressed += 1
        return suppressed

    # ---- query layer -----------------------------------------------------

    def _where(self, filters: Optional[dict]) -> tuple:
        filters = filters or {}
        clauses: List[str] = []
        params: List = []
        policy = filters.get("bridge_policy") or "dedupe"
        if policy == "dedupe":
            clauses.append("suppressed = 0")
        elif policy == "exclude":
            clauses.append("bridge = ''")
        if filters.get("since") is not None:
            clauses.append("ts >= ?")
            params.append(int(filters["since"]))
        if filters.get("until") is not None:
            clauses.append("ts < ?")
            params.append(int(filters["until"]))
        for col, key in (("client", "clients"), ("model", "models"), ("project_path", "projects")):
            values = filters.get(key)
            if values:
                clauses.append("%s in (%s)" % (col, ",".join("?" * len(values))))
                params.extend(values)
        if filters.get("project_like"):
            clauses.append("project_path like ?")
            params.append("%" + filters["project_like"] + "%")
        if filters.get("q"):
            clauses.append("(model like ? or project_path like ? or conversation_id like ?)")
            term = "%" + filters["q"] + "%"
            params.extend([term, term, term])
        if filters.get("conversation_id"):
            clauses.append("conversation_id = ?")
            params.append(filters["conversation_id"])
        return (" where " + " and ".join(clauses)) if clauses else "", params

    def _filters(self, filters: Optional[dict]):
        filters = dict(filters or {})
        if "clients" in filters and isinstance(filters["clients"], str):
            filters["clients"] = [x for x in filters["clients"].split(",") if x]
        if "models" in filters and isinstance(filters["models"], str):
            filters["models"] = [x for x in filters["models"].split(",") if x]
        if "projects" in filters and isinstance(filters["projects"], str):
            filters["projects"] = [x for x in filters["projects"].split(",") if x]
        return filters

    def totals(self, filters: Optional[dict] = None) -> dict:
        where, params = self._where(self._filters(filters))
        sql = (
            "select count(*) calls, count(distinct client || ':' || conversation_id) conversations, "
            "count(distinct client) clients, " + SUM_COLUMNS + ", "
            "count(cost_est) priced_calls, count(cost_reported) reported_cost_calls "
            "from calls" + where
        )
        row = self.con.execute(sql, params).fetchone()
        out = dict(row)
        inputs = out["input_uncached"] + out["cache_read"] + out["cache_write"]
        out["input_total"] = inputs
        out["cache_hit_rate"] = (out["cache_read"] / inputs) if inputs else 0.0
        return out

    def breakdown(self, dim: str, filters: Optional[dict] = None, limit: Optional[int] = None) -> List[dict]:
        if dim not in DIMS:
            raise ValueError("unsupported dimension: %s" % dim)
        expr = DIMS[dim]
        where, params = self._where(self._filters(filters))
        extra = ", group_concat(distinct case when provider != '' then provider end) providers" if dim == "model" else ""
        sql = (
            "select %s as k, count(*) calls, count(distinct client || ':' || conversation_id) conversations, %s%s "
            "from calls%s group by %s order by total desc" % (expr, SUM_COLUMNS, extra, where, expr)
        )
        if limit:
            sql += " limit ?"
            params = [*params, int(limit)]
        rows = [dict(r) for r in self.con.execute(sql, params)]
        for row in rows:
            inputs = row["input_uncached"] + row["cache_read"] + row["cache_write"]
            row["input_total"] = inputs
            row["cache_hit_rate"] = (row["cache_read"] / inputs) if inputs else 0.0
        return rows

    def daily(self, filters: Optional[dict] = None) -> List[dict]:
        where, params = self._where(self._filters(filters))
        sql = (
            "select date(ts/1000,'unixepoch','localtime') day, count(*) calls, " + SUM_COLUMNS +
            " from calls" + where + " group by day order by day"
        )
        return [dict(r) for r in self.con.execute(sql, params)]

    def heat(self, filters: Optional[dict] = None) -> List[dict]:
        """Per-day x 4-hour-bucket aggregates for the dashboard heatmap."""
        where, params = self._where(self._filters(filters))
        sql = (
            "select date(ts/1000,'unixepoch','localtime') day, "
            "cast(strftime('%H', ts/1000,'unixepoch','localtime') as int)/4 bucket, "
            "count(*) calls, " + SUM_COLUMNS +
            " from calls" + where + " group by day, bucket order by day, bucket"
        )
        return [dict(r) for r in self.con.execute(sql, params)]

    def model_daily(self, filters: Optional[dict] = None) -> List[dict]:
        """Per-model per-day totals for the dashboard activity timeline."""
        where, params = self._where(self._filters(filters))
        sql = (
            "select model, date(ts/1000,'unixepoch','localtime') day, count(*) calls, "
            "coalesce(sum(total),0) total from calls" + where + " group by model, day"
        )
        return [dict(r) for r in self.con.execute(sql, params)]

    def _conversations_where(self, filters: Optional[dict], query: str):
        where, params = self._where(self._filters(filters))
        if query:
            where += (" and " if where else " where ") + (
                "(conversation_id like ? or project_path like ? or "
                "coalesce((select title from conversations v where v.client=calls.client "
                "and v.conversation_id=calls.conversation_id),'') like ?)")
            term = "%" + query + "%"
            params = [*params, term, term, term]
        return where, params

    def conversations(self, filters: Optional[dict] = None, limit: int = 100, offset: int = 0,
                      query: str = "", sort: str = "total") -> List[dict]:
        where, params = self._conversations_where(filters, query)
        order = CONV_SORTS.get(sort) or CONV_SORTS["total"]
        limit = max(1, min(int(limit), 100000))
        offset = max(0, int(offset))
        sql = (
            "select client, conversation_id, "
            "coalesce((select title from conversations v where v.client=calls.client "
            "and v.conversation_id=calls.conversation_id),'') title, "
            "coalesce((select project_path from conversations v where v.client=calls.client "
            "and v.conversation_id=calls.conversation_id),'') conversation_project, "
            "coalesce(nullif(max(project_path),''), '') project_path, "
            "count(*) calls, " + ", ".join("coalesce(sum(%s),0) %s" % (c, c) for c in (
                "input_uncached", "cache_read", "cache_write", "output", "reasoning", "total",
                "cost_reported")) + ", sum(cost_est) cost_est, "
            "min(ts) first_ts, max(ts) last_ts, group_concat(distinct model) models "
            "from calls" + where + " group by client, conversation_id "
            "order by %s limit ? offset ?" % order
        )
        rows = [dict(r) for r in self.con.execute(sql, [*params, limit, offset])]
        for row in rows:
            models = [m for m in (row.get("models") or "").split(",") if m]
            row["models"] = models
        return rows

    def conversations_count(self, filters: Optional[dict] = None, query: str = "") -> int:
        where, params = self._conversations_where(filters, query)
        sql = "select count(*) from (select 1 from calls" + where + " group by client, conversation_id)"
        return int(self.con.execute(sql, params).fetchone()[0])

    def conversation_detail(self, client: Optional[str], conversation_id: str, filters: Optional[dict] = None) -> dict:
        filters = dict(filters or {})
        where, params = self._where(filters)
        if client:
            clauses = where + (" and " if where else " where ") + "client=? and conversation_id=?"
            params = [*params, client, conversation_id]
        else:
            clauses = where + (" and " if where else " where ") + "conversation_id=?"
            params = [*params, conversation_id]
        calls = [dict(r) for r in self.con.execute(
            "select " + ", ".join(c for c in CALL_COLUMNS if c not in ("source_file", "raw_json", "synced_at", "skill_data"))
            + " from calls" + clauses + " order by ts, call_id", params)]
        conv = None
        if client:
            conv = self.con.execute(
                "select * from conversations where client=? and conversation_id=?", (client, conversation_id)
            ).fetchone()
        return {"conversation": dict(conv) if conv else None, "calls": calls}

    def facets(self) -> dict:
        clients = [dict(r) for r in self.con.execute(
            "select client, count(*) calls, coalesce(sum(total),0) total from calls where suppressed=0 group by client order by total desc")]
        models = [dict(r) for r in self.con.execute(
            "select model, count(*) calls, coalesce(sum(total),0) total from calls where suppressed=0 "
            "group by model order by total desc limit 200")]
        projects = [dict(r) for r in self.con.execute(
            "select project_path, count(*) calls, coalesce(sum(total),0) total from calls "
            "where suppressed=0 group by project_path order by total desc limit 200")]
        span = self.con.execute("select min(ts) min_ts, max(ts) max_ts from calls").fetchone()
        return {
            "clients": clients,
            "models": models,
            "projects": projects,
            "min_ts": span["min_ts"] if span else None,
            "max_ts": span["max_ts"] if span else None,
            "last_sync": int(self.get_meta("last_sync", "0") or 0),
            "bridge_suppressed": self.con.execute("select count(*) from calls where suppressed=1").fetchone()[0],
        }
