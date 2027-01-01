"""Derived index schema, migration and persistence."""
from __future__ import annotations

import json
import os
import tempfile
import warnings
from contextlib import closing, contextmanager
import sqlite3
from pathlib import Path
from typing import Dict, Iterable, List, Optional
import session_ref_adapters as ad
from session_ref_search import clean_title, _fold


SCHEMA_VERSION = 3
REDACTION_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    session_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    title_folded TEXT NOT NULL DEFAULT '',
    project_key TEXT NOT NULL DEFAULT '',
    project_path TEXT NOT NULL DEFAULT '',
    created_at INTEGER,
    updated_at INTEGER,
    message_count INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'chat',
    fingerprint TEXT NOT NULL DEFAULT '',
    source_path TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    indexed_at INTEGER NOT NULL,
    last_seen INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    session_key TEXT NOT NULL,
    idx INTEGER NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    ts INTEGER,
    PRIMARY KEY (session_key, idx)
);
CREATE TABLE IF NOT EXISTS tombstones (
    key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    session_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    deleted_at INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_sessions_source ON sessions(source);
CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project_key);
CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_key);
"""


def techne_home() -> Path:
    v = os.environ.get("TECHNE_HOME")
    return Path(v).expanduser() if v else Path.home() / ".techne"


def ref_home() -> Path:
    v = os.environ.get("SESSION_REF_HOME")
    if v:
        return Path(v).expanduser()
    return techne_home() / "session-ref"


def legacy_index_path() -> Path:
    return Path.home() / ".session-ref" / "index.db"


@contextmanager
def migration_guard(home: Path):
    """A separate SQLite transaction serializes import and explicit clean across clients."""
    home.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(home / "migration.db", timeout=15)) as guard, guard:
        guard.execute("begin immediate")
        guard.execute("create table if not exists completed (source text primary key)")
        yield guard
        guard.execute("insert or ignore into completed values ('legacy')")


def migrate_legacy_index(home: Path, db_path: Path) -> bool:
    with migration_guard(home) as guard:
        if db_path.exists() or guard.execute("select 1 from completed where source='legacy'").fetchone():
            return False
        legacy = legacy_index_path()
        if not legacy.is_file() or legacy.resolve() == db_path.resolve():
            return False
        with tempfile.TemporaryDirectory(dir=home, prefix="import-") as folder:
            tmp = Path(folder) / "index.db"
            try:
                with closing(sqlite3.connect(legacy.resolve().as_uri() + "?mode=ro", uri=True)) as src:
                    if src.execute("pragma quick_check").fetchone()[0] != "ok":
                        raise sqlite3.DatabaseError("legacy index failed integrity check")
                    with closing(sqlite3.connect(tmp)) as dest:
                        src.backup(dest)
                        dest.execute("pragma journal_mode=delete")
            except sqlite3.OperationalError:
                # A busy or temporarily inaccessible source must remain retryable.
                raise
            except sqlite3.DatabaseError:
                warnings.warn("旧索引损坏，已保留原文件，将从本机来源重建索引。")
                return False
            os.replace(tmp, db_path)
        return True


class Store:
    def __init__(self, home: Optional[Path] = None, create: bool = True):
        self.home = Path(home) if home else ref_home()
        self.db_path = self.home / "index.db"
        if create:
            self.home.mkdir(parents=True, exist_ok=True)
            if home is None and not os.environ.get("SESSION_REF_HOME") and not self.db_path.exists():
                migrate_legacy_index(self.home, self.db_path)
            self.con = sqlite3.connect(str(self.db_path), timeout=10.0)
            self.con.row_factory = sqlite3.Row
            self.con.execute("pragma secure_delete=ON")
            self.con.executescript(SCHEMA)
            self._ensure_meta()
            self._migrate_redaction()
        else:
            if not self.db_path.exists():
                raise FileNotFoundError("index not found: %s" % self.db_path)
            self.con = sqlite3.connect("file:%s?mode=ro" % self.db_path.as_posix(), uri=True, timeout=10.0)
            self.con.row_factory = sqlite3.Row
            if self._redaction_due():
                self.close()
                raise ValueError("请先以可写方式打开索引以升级脱敏规则")

    def _redaction_due(self):
        try:
            return int(self.get_meta("redaction_version", "0")) < REDACTION_VERSION
        except ValueError:
            return True

    def _migrate_redaction(self):
        """Refresh derived fields even when the source fingerprints did not change."""
        if not self._redaction_due():
            return
        with self.con:
            self.con.execute("begin immediate")
            if not self._redaction_due():
                return
            self.con.create_function("mask_text", 1, ad.redact)
            self.con.create_function("fold_title", 1, _fold)
            self.con.create_function("index_text", 1, ad.cap_text)
            self.con.execute("update sessions set title=mask_text(title), "
                             "title_folded=fold_title(mask_text(title)), summary=mask_text(summary)")
            self.con.execute("update messages set text=index_text(mask_text(text))")
            self.con.execute("update tombstones set title=mask_text(title)")
            self.con.execute("delete from meta where k like 'warning:%'")
            self.con.execute("insert or replace into meta values ('redaction_version', ?)",
                             (str(REDACTION_VERSION),))

    def _ensure_meta(self):
        cur = self.con.execute("select v from meta where k='schema_version'").fetchone()
        if cur:
            try:
                old = int(cur["v"])
            except ValueError:
                old = 0
            if old < SCHEMA_VERSION:
                # Index is derived data: rebuild lazily on next sync.
                with self.con:
                    self.con.execute("delete from messages")
                    self.con.execute("delete from sessions")
                    if "title_folded" not in {row[1] for row in self.con.execute("pragma table_info(sessions)")}:
                        self.con.execute("alter table sessions add column title_folded text not null default ''")
                    self.con.execute("delete from meta where k != 'schema_version'")
                    self.con.execute("update meta set v=? where k='schema_version'", (str(SCHEMA_VERSION),))
        else:
            self.con.execute("insert or ignore into meta(k,v) values('schema_version',?)", (str(SCHEMA_VERSION),))
        self.con.commit()

    def close(self):
        try:
            self.con.close()
        except Exception:
            pass

    def get_meta(self, k: str, default: str = "") -> str:
        r = self.con.execute("select v from meta where k=?", (k,)).fetchone()
        return r["v"] if r else default

    def set_meta(self, k: str, v: str):
        self.con.execute("insert into meta(k,v) values(?,?) on conflict(k) do update set v=excluded.v", (k, str(v)))
        self.con.commit()

    def rows_by_key(self) -> Dict[str, dict]:
        return {r["key"]: dict(r) for r in self.con.execute("select * from sessions")}

    def get_session(self, key: str) -> Optional[dict]:
        r = self.con.execute("select * from sessions where key=?", (key,)).fetchone()
        return dict(r) if r else None

    def upsert(self, rec: dict, commit: bool = True):
        key = "%s:%s" % (rec["source"], rec["session_id"])
        now = ad.now_ms()
        msgs = rec.get("messages") or []
        title = clean_title(rec.get("title") or "")
        if not title:
            # Untitled sessions use the first user message as their display/search title.
            seed = ""
            for m in msgs:
                if m.get("role") == "user" and (m.get("text") or "").strip():
                    seed = m["text"]
                    break
            title = ad.derive_title(seed or rec.get("summary") or rec["session_id"], 60)
        title = ad.redact(title)[:160]
        summary = rec.get("summary") or ad.derive_title(msgs[0]["text"] if msgs else title, 200)
        summary = ad.redact(summary)
        pkey = ad.project_key(rec.get("project_path", ""))
        self.con.execute(
            """
            insert into sessions(key, source, session_id, title, title_folded, project_key, project_path,
                created_at, updated_at, message_count, archived, kind, fingerprint,
                source_path, summary, meta_json, indexed_at, last_seen)
            values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            on conflict(key) do update set
                title=excluded.title, title_folded=excluded.title_folded, project_key=excluded.project_key, project_path=excluded.project_path,
                created_at=excluded.created_at, updated_at=excluded.updated_at,
                message_count=excluded.message_count, archived=excluded.archived, kind=excluded.kind,
                fingerprint=excluded.fingerprint, source_path=excluded.source_path,
                summary=excluded.summary, meta_json=excluded.meta_json, indexed_at=excluded.indexed_at,
                last_seen=excluded.last_seen
            """,
            (
                key, rec["source"], rec["session_id"], title, _fold(title), pkey, rec.get("project_path", ""),
                rec.get("created_at"), rec.get("updated_at"), len(msgs), int(bool(rec.get("archived"))),
                rec.get("kind", "chat"), rec.get("fingerprint", ""), rec.get("source_path", ""),
                summary, json.dumps(rec.get("meta") or {}, ensure_ascii=False), now, now,
            ),
        )
        self.con.execute("delete from messages where session_key=?", (key,))
        self.con.executemany(
            "insert into messages(session_key, idx, role, text, ts) values(?,?,?,?,?)",
            [(key, i, m["role"], ad.cap_text(ad.redact(m["text"])), m.get("ts")) for i, m in enumerate(msgs)],
        )
        self.con.execute("delete from tombstones where key=?", (key,))
        if commit:
            self.con.commit()

    def touch(self, rec: dict, commit: bool = True):
        self.touch_many([rec], commit=commit)

    def touch_many(self, recs: Iterable[dict], commit: bool = True):
        """Batch `last_seen` updates into one statement/transaction."""
        now = ad.now_ms()
        rows = [
            (now, rec.get("source_path", ""), "%s:%s" % (rec["source"], rec["session_id"]))
            for rec in recs
        ]
        if not rows:
            return
        self.con.executemany(
            "update sessions set last_seen=?, source_path=coalesce(nullif(?,''), source_path) where key=?",
            rows,
        )
        if commit:
            self.con.commit()

    def mark_missing(self, source: str, seen_keys: Iterable[str], reason: str = "source_deleted") -> int:
        seen = set(seen_keys)
        rows = self.con.execute("select key, session_id, title from sessions where source=?", (source,)).fetchall()
        gone = [r for r in rows if r["key"] not in seen]
        if not gone:
            return 0
        now = ad.now_ms()
        with self.con:
            for r in gone:
                self.con.execute("delete from messages where session_key=?", (r["key"],))
                self.con.execute("delete from sessions where key=?", (r["key"],))
                self.con.execute(
                    "insert into tombstones(key, source, session_id, title, deleted_at, reason) values(?,?,?,?,?,?) "
                    "on conflict(key) do update set deleted_at=excluded.deleted_at, reason=excluded.reason",
                    (r["key"], source, r["session_id"], r["title"], now, reason),
                )
        return len(gone)

    def remove_key(self, key: str, reason: str) -> Optional[dict]:
        row = self.get_session(key)
        if not row:
            return None
        now = ad.now_ms()
        with self.con:
            self.con.execute("delete from messages where session_key=?", (key,))
            self.con.execute("delete from sessions where key=?", (key,))
            self.con.execute(
                "insert into tombstones(key, source, session_id, title, deleted_at, reason) values(?,?,?,?,?,?) "
                "on conflict(key) do update set deleted_at=excluded.deleted_at, reason=excluded.reason",
                (key, row["source"], row["session_id"], row["title"], now, reason),
            )
        return row

    def messages(self, key: str) -> List[dict]:
        return [dict(r) for r in self.con.execute("select * from messages where session_key=? order by idx", (key,))]
