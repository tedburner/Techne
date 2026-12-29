#!/usr/bin/env python3
"""session-ref: search and reference local conversations across AI clients.

Commands: sync, search, get, hook, install-hooks, projects, timeline, status, clean.
Read-only towards every client data store; owns only ~/.session-ref.
"""
from __future__ import annotations

import argparse
import difflib
import functools
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import session_ref_adapters as ad  # noqa: E402

SCHEMA_VERSION = 2
LEGACY_MIRROR_DIR_NAME = ".chatref"
DEFAULT_SYNC_TTL = 300
DEFAULT_HOOK_SYNC_TTL = 60
# Background full rebuild cadence; never blocks client startup or prompts.
FULL_SYNC_TTL = 86400
BACKGROUND_ENV = "SESSION_REF_BACKGROUND"

# Agent aliases used in `agent:title` references (e.g. claude:hello).
AGENT_ALIASES: Dict[str, Tuple[str, ...]] = {
    "claude": ("claude-code",),
    "codex": ("codex",),
    "agy": ("antigravity-app", "antigravity-cli"),
    "antigravity": ("antigravity-app", "antigravity-cli"),
    "qoder": ("qoder",),
    "workbuddy": ("workbuddy",),
    "wb": ("workbuddy",),
    "kiro": ("kiro",),
    "grok": ("grok",),
    "zcode": ("zcode",),
    "opencode": ("opencode",),
    "deepseek": ("deepseek-harness",),
    "dsh": ("deepseek-harness",),
    "trae": ("trae",),
    "cursor": ("cursor",),
}
SOURCE_ALIASES: Dict[str, str] = {
    "claude-code": "claude",
    "antigravity-app": "agy",
    "antigravity-cli": "agy",
    "codex": "codex",
    "qoder": "qoder",
    "workbuddy": "workbuddy",
    "kiro": "kiro",
    "grok": "grok",
    "zcode": "zcode",
    "opencode": "opencode",
    "deepseek-harness": "deepseek",
    "trae": "trae",
    "cursor": "cursor",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    session_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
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


def ref_home() -> Path:
    v = os.environ.get("SESSION_REF_HOME")
    return Path(v).expanduser() if v else Path.home() / ".session-ref"


def local_date(ms: Optional[int]) -> str:
    if not ms:
        return "0000-00-00"
    try:
        return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d")
    except Exception:
        return "0000-00-00"


def local_dt(ms: Optional[int]) -> str:
    if not ms:
        return "-"
    try:
        return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "-"


def _like_escape(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", text or "").strip("-").lower()
    return s[:24] or "session"


def agent_alias(source: str) -> str:
    return SOURCE_ALIASES.get(source, source)


def clean_title(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def format_ref(row: dict) -> str:
    """Render the user-facing `agent:title` reference for a session row."""
    title = clean_title(row.get("title") or "") or row.get("session_id", "")
    return "%s:%s" % (agent_alias(row.get("source", "")), title)


def parse_ref(ref: str) -> Tuple[str, Optional[List[str]], str]:
    """Classify a reference.

    Returns (kind, sources, query) where kind is:
      - "source": `source:<sid_or_title>` — exact key first, then title
      - "alias": `alias:title` reference (sources matched by alias, query=title)
      - "bare": bare session id or title

    Agent names, aliases and display labels are matched case-insensitively and
    ignore spaces/hyphens (so `Claude Code:...` and `claude-code:...` both work).
    """
    s = clean_title(ref)
    if s.startswith("@"):
        s = s[1:].strip()
    if ":" in s:
        head, rest = s.split(":", 1)
        keys = source_keys_for(head)
        if keys:
            hf = _fold(head)
            if len(keys) == 1 and hf == _fold(keys[0]):
                return "source", [keys[0]], rest.strip()
            return "alias", keys, rest.strip()
    return "bare", None, s


_FOLD_RE = re.compile(r"[\s\-_/\\.,，。:：·|]+")


def _fold(text: str) -> str:
    """Case- and separator-insensitive form used for fuzzy title matching."""
    return _FOLD_RE.sub("", str(text or "").casefold())


def source_keys_for(token: str) -> List[str]:
    """Resolve an agent alias, source key or display label to canonical sources."""
    key = _fold(token)
    if not key:
        return []
    out: List[str] = []
    for alias, srcs in AGENT_ALIASES.items():
        if _fold(alias) == key:
            for s in srcs:
                if s not in out:
                    out.append(s)
    for src, label in ad.SOURCE_LABELS.items():
        if _fold(src) == key or _fold(label) == key:
            if src not in out:
                out.append(src)
    return out


def expand_source_filters(values: Optional[Sequence[str]]) -> Optional[List[str]]:
    """Normalize `--source` values (aliases/labels allowed) to canonical source keys."""
    if not values:
        return None
    out: List[str] = []
    for raw in values:
        keys = source_keys_for(raw)
        if not keys:
            allowed = "、".join(list(AGENT_ALIASES.keys()) + ["claude-code", "antigravity-app", "antigravity-cli"])
            raise ValueError("未知来源或别名：%s（可用：%s）" % (raw, allowed))
        for k in keys:
            if k not in out:
                out.append(k)
    return out


def split_agent_query(query: str) -> Tuple[Optional[List[str]], str]:
    """Split an `agent:标题` or `@agent:标题` search query into (sources, text)."""
    text = clean_title(query)
    if text.startswith("@"):
        text = text[1:].strip()
    if ":" in text:
        head, rest = text.split(":", 1)
        keys = source_keys_for(head)
        if keys:
            return keys, rest.strip()
    return None, text


def _partial_ratio(needle: str, hay: str) -> float:
    """Best SequenceMatcher ratio of `needle` against windows of `hay` (0..1)."""
    if not needle or not hay:
        return 0.0
    if needle in hay:
        return 1.0
    if len(needle) >= len(hay):
        return difflib.SequenceMatcher(None, needle, hay).ratio()
    n = len(needle)
    best = 0.0
    for i in range(0, len(hay) - n + 1):
        r = difflib.SequenceMatcher(None, needle, hay[i:i + n]).ratio()
        if r > best:
            best = r
            if best >= 0.999:
                break
    return best


@functools.lru_cache(maxsize=65536)
def _edit_ratio(a: str, b: str) -> float:
    """Normalized Levenshtein similarity (1 - distance / max length)."""
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return 1.0 - prev[-1] / max(len(a), len(b))


def _title_parts(title: str) -> List[str]:
    parts = [_fold(p) for p in re.split(r"[\s/\\|,，。;；:：()（）\[\]【】_-]+", title or "") if p]
    return [p for p in parts if p]


def fuzzy_score(query: str, title: str) -> float:
    """Typo-tolerant similarity between a query and a session title (0..1)."""
    q = clean_title(query)
    t = clean_title(title)
    qf, tf = _fold(q), _fold(t)
    if not qf or not tf:
        return 0.0
    if qf == tf:
        return 1.0
    if qf in tf:
        return 0.95
    terms = [x for x in (_fold(p) for p in q.split()) if x]
    if not terms:
        return 0.0
    parts = _title_parts(t)
    coverage = 0.0
    for term in terms:
        if term in tf:
            best = 1.0
        elif len(term) <= 1:
            best = 0.0
        else:
            best = _partial_ratio(term, tf)
            if best < 0.999:
                for part in parts:
                    if len(part) >= 2:
                        sm = difflib.SequenceMatcher(None, term, part).ratio()
                        best = max(best, _edit_ratio(term, part), sm)
                        if best >= 0.999:
                            break
        coverage += best
    coverage /= len(terms)
    phrase = _partial_ratio(qf, tf)
    raw = max(phrase * 0.9, coverage)
    # Prefer concise titles when two candidates share the same similarity.
    penalty = min(0.06, max(0, len(tf) - len(qf)) * 0.002)
    return round(max(0.0, raw - penalty), 3)


def _title_matches(store: "Store", sources: Sequence[str], query: str) -> List[dict]:
    q = query.strip()
    if not q:
        return []
    ph = ",".join("?" for _ in sources)
    base = (
        "select * from sessions where source in (%s) and archived=0 and kind != 'subagent' " % ph
    )
    rows = [dict(r) for r in store.con.execute(
        base + "order by coalesce(updated_at, 0) desc", list(sources)).fetchall()]
    qcf = q.casefold()
    qfold = _fold(q)
    if not qcf:
        return []
    exact: List[dict] = []
    partial: List[dict] = []
    for r in rows:
        title = clean_title(r.get("title") or "")
        tcf = title.casefold()
        if tcf == qcf:
            exact.append(r)
            continue
        # case-insensitive substring, folded (ignore spaces/hyphens) and session_id prefix
        if (qcf in tcf) or (qfold and qfold in _fold(title)):
            partial.append(r)
            continue
        sid = str(r.get("session_id") or "")
        if sid.casefold().startswith(qcf) or (qfold and _fold(sid).startswith(qfold)):
            partial.append(r)
    return exact if exact else partial


def suggest_sessions(store: "Store", sources: Optional[Sequence[str]], query: str,
                     limit: int = 5, fallback_recent: bool = True,
                     min_score: float = 0.62) -> List[dict]:
    """Best-effort suggestions for a query that did not match exactly.

    Ranks by typo-tolerant title similarity (``fuzzy_score``). When nothing is
    similar enough, falls back to the most recent sessions only if
    ``fallback_recent`` is true (used by `get`/Hook missing-reference hints).
    """
    sql = "select * from sessions where archived=0 and kind != 'subagent'"
    params: List = []
    if sources:
        sql += " and source in (%s)" % ",".join("?" for _ in sources)
        params.extend(sources)
    sql += " order by coalesce(updated_at, 0) desc"
    try:
        rows = [dict(r) for r in store.con.execute(sql, params).fetchall()]
    except Exception:
        return []
    q = clean_title(query)
    scored: List[dict] = []
    if q:
        tokens = [t for t in re.split(r"[\s,，。:：/\\|_-]+", q) if t]
        qcf = q.casefold()
        for r in rows:
            title = r.get("title") or ""
            ratio = fuzzy_score(q, title)
            coverage = 0.0
            if tokens:
                coverage = sum(1 for t in tokens if t.casefold() in title.casefold()) / len(tokens)
            if ratio >= min_score or (coverage and coverage >= 1.0):
                r["_fuzzy_score"] = round(min(1.0, max(ratio, 0.9 * coverage + 0.1)), 3)
                scored.append(r)
    if scored:
        scored.sort(key=lambda r: (-r["_fuzzy_score"], -(r.get("updated_at") or 0)))
        return scored[:limit]
    if not fallback_recent:
        return []
    return rows[:limit]


def resolve_ref(store: "Store", ref: str) -> dict:
    """Resolve a `key`, `agent:title` or bare reference against the index.

    Returns dict: {"status": "ok"|"missing"|"deleted", "row", "candidates",
                   "multiple", "tombstone", "ref", "kind", "query"}.
    """
    kind, sources, query = parse_ref(ref)
    out = {"status": "missing", "row": None, "candidates": [], "multiple": False,
           "tombstone": None, "ref": ref.strip(), "kind": kind, "query": query}
    if kind == "source":
        key = "%s:%s" % (sources[0], query)
        row = store.get_session(key)
        if row:
            out.update(status="ok", row=row)
            return out
        t = store.con.execute("select * from tombstones where key=?", (key,)).fetchone()
        if t:
            out.update(status="deleted", tombstone=dict(t))
            return out
        kind = "alias"
    if kind == "alias":
        cands = _title_matches(store, sources, query)
        if cands:
            out.update(status="ok", row=cands[0], candidates=cands, multiple=len(cands) > 1)
            return out
        # deleted hint: tombstone with the same title from these sources
        t = store.con.execute(
            "select * from tombstones where source in (%s) and lower(title) = ? order by deleted_at desc limit 1"
            % ",".join("?" for _ in sources),
            list(sources) + [query.lower()],
        ).fetchone()
        if t:
            out.update(status="deleted", tombstone=dict(t))
            return out
        out["candidates"] = suggest_sessions(store, sources, query)
        return out
    # bare
    rows = store.con.execute(
        "select * from sessions where session_id=? or key=? order by coalesce(updated_at, 0) desc",
        (query, query),
    ).fetchall()
    if rows:
        out.update(status="ok", row=dict(rows[0]), candidates=[dict(r) for r in rows])
        return out
    rows = _title_matches(store, list(ad.SOURCE_LABELS.keys()), query)
    if rows:
        out.update(status="ok", row=rows[0], candidates=rows, multiple=len(rows) > 1)
        return out
    out["candidates"] = suggest_sessions(store, None, query)
    return out


class Store:
    def __init__(self, home: Optional[Path] = None, create: bool = True):
        self.home = Path(home) if home else ref_home()
        self.db_path = self.home / "index.db"
        if create:
            self.home.mkdir(parents=True, exist_ok=True)
            self.con = sqlite3.connect(str(self.db_path), timeout=10.0)
            self.con.row_factory = sqlite3.Row
            self.con.executescript(SCHEMA)
            self._ensure_meta()
        else:
            if not self.db_path.exists():
                raise FileNotFoundError("index not found: %s" % self.db_path)
            self.con = sqlite3.connect("file:%s?mode=ro" % self.db_path.as_posix(), uri=True, timeout=10.0)
            self.con.row_factory = sqlite3.Row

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
                    self.con.execute("delete from meta where k in ('last_sync')")
                    self.con.execute("update meta set v=? where k='schema_version'", (str(SCHEMA_VERSION),))
        else:
            self.con.execute("insert into meta(k,v) values('schema_version',?)", (str(SCHEMA_VERSION),))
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
        title = title[:160]
        summary = rec.get("summary") or ad.derive_title(msgs[0]["text"] if msgs else title, 200)
        pkey = ad.project_key(rec.get("project_path", ""))
        self.con.execute(
            """
            insert into sessions(key, source, session_id, title, project_key, project_path,
                created_at, updated_at, message_count, archived, kind, fingerprint,
                source_path, summary, meta_json, indexed_at, last_seen)
            values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            on conflict(key) do update set
                title=excluded.title, project_key=excluded.project_key, project_path=excluded.project_path,
                created_at=excluded.created_at, updated_at=excluded.updated_at,
                message_count=excluded.message_count, archived=excluded.archived, kind=excluded.kind,
                fingerprint=excluded.fingerprint, source_path=excluded.source_path,
                summary=excluded.summary, meta_json=excluded.meta_json, indexed_at=excluded.indexed_at,
                last_seen=excluded.last_seen
            """,
            (
                key, rec["source"], rec["session_id"], title, pkey, rec.get("project_path", ""),
                rec.get("created_at"), rec.get("updated_at"), len(msgs), int(bool(rec.get("archived"))),
                rec.get("kind", "chat"), rec.get("fingerprint", ""), rec.get("source_path", ""),
                summary, json.dumps(rec.get("meta") or {}, ensure_ascii=False), now, now,
            ),
        )
        self.con.execute("delete from messages where session_key=?", (key,))
        self.con.executemany(
            "insert into messages(session_key, idx, role, text, ts) values(?,?,?,?,?)",
            [(key, i, m["role"], m["text"], m.get("ts")) for i, m in enumerate(msgs)],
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


# ---------------------------------------------------------------------------
# sync
# ---------------------------------------------------------------------------

def run_sync(store: Store, home: Optional[Path] = None, only: Optional[Sequence[str]] = None,
             full: bool = False, quiet: bool = False) -> List[dict]:
    adapters = ad.build_adapters(home=home, only=only)
    known = {} if full else store.rows_by_key()
    had_sessions = bool(store.con.execute("select 1 from sessions limit 1").fetchone())
    results: List[dict] = []
    scanned_ok = False
    for adapter in adapters:
        probe = adapter.probe()
        res = {
            "source": adapter.source, "label": adapter.label,
            "available": bool(probe.get("available")),
            "paths": probe.get("paths", []), "new": 0, "updated": 0,
            "unchanged": 0, "deleted": 0, "warnings": list(probe.get("warnings", [])),
        }
        if not res["available"]:
            results.append(res)
            continue
        seen = set()
        touched: List[dict] = []
        scan_ok = True
        try:
            for rec in adapter.iter_sessions(known):
                key = "%s:%s" % (rec["source"], rec["session_id"])
                seen.add(key)
                if rec.get("unchanged"):
                    touched.append(rec)
                    res["unchanged"] += 1
                    continue
                existed = key in known
                store.upsert(rec, commit=False)
                if existed:
                    res["updated"] += 1
                else:
                    res["new"] += 1
            # One transaction per source instead of one commit per session.
            store.touch_many(touched, commit=False)
            store.con.commit()
            scanned_ok = True
        except Exception as exc:  # keep other sources working
            try:
                store.con.rollback()
            except Exception:
                pass
            scan_ok = False
            res["warnings"].append("扫描失败: %s: %s" % (type(exc).__name__, exc))
        if scan_ok:
            res["deleted"] = store.mark_missing(adapter.source, seen)
        results.append(res)
    now = ad.now_ms()
    store.set_meta("last_sync", str(now))
    if (full or not had_sessions) and scanned_ok:
        store.set_meta("last_full_sync", str(now))
    return results


def sync_age_seconds(store: Store) -> float:
    last = store.get_meta("last_sync")
    try:
        return (ad.now_ms() - int(last)) / 1000.0 if last else 1e12
    except ValueError:
        return 1e12


def full_sync_due(store: Store, ttl: Optional[int] = None) -> bool:
    limit = FULL_SYNC_TTL if ttl is None else ttl
    last = store.get_meta("last_full_sync")
    try:
        age = (ad.now_ms() - int(last)) / 1000.0 if last else 1e12
    except ValueError:
        age = 1e12
    return age > limit


class SyncLock:
    """Cross-process advisory lock for `<index-home>/sync.lock`."""

    def __init__(self, path: Path):
        self.path = path
        self._fh = None

    def acquire(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(self.path, "a+b")
        except OSError:
            return False
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                fh.close()
            except OSError:
                pass
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        fh = self._fh
        if fh is None:
            return
        self._fh = None
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            fh.close()
        except OSError:
            pass


def acquire_sync_lock(home: Optional[Path] = None, wait: float = 0.0) -> Optional[SyncLock]:
    path = (Path(home) if home else ref_home()) / "sync.lock"
    deadline = time.monotonic() + max(0.0, float(wait))
    while True:
        lock = SyncLock(path)
        if lock.acquire():
            return lock
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.1)


def background_enabled() -> bool:
    return os.environ.get(BACKGROUND_ENV, "1").strip().lower() not in ("0", "false", "no", "off")


def spawn_background_full_sync() -> bool:
    """Start `sync --full --background` detached; the caller returns immediately."""
    if not background_enabled():
        return False
    try:
        script = os.path.abspath(__file__)
        py = sys.executable or "python3"
        cmd = [py, "-B", script, "sync", "--full", "--background"]
        kwargs = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            flags = 0
            for name in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW"):
                flags |= getattr(subprocess, name, 0) or 0
            kwargs["creationflags"] = flags
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(cmd, **kwargs)
        return True
    except Exception:
        return False


def maybe_sync(store: Store, args) -> None:
    if getattr(args, "no_sync", False):
        return
    if sync_age_seconds(store) <= DEFAULT_SYNC_TTL:
        return
    lock = acquire_sync_lock(wait=0.0)
    if lock is None:
        return
    try:
        # Another process may have refreshed while we waited for the lock.
        if sync_age_seconds(store) <= DEFAULT_SYNC_TTL:
            return
        run_sync(store, only=getattr(args, "source", None), quiet=True)
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# legacy .chatref cleanup (mirror mode retired in favour of hook @agent:title)
# ---------------------------------------------------------------------------

def parse_frontmatter(path: Path) -> dict:
    out: dict = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            first = fh.readline().strip()
            if first != "---":
                return out
            for _ in range(40):
                line = fh.readline()
                if not line or line.strip() == "---":
                    break
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                v = v.strip()
                if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
                    try:
                        v = json.loads(v)
                    except Exception:
                        v = v.strip('"')
                out[k.strip()] = v
    except OSError:
        pass
    return out


def clean_legacy_mirrors(cwd: Path) -> int:
    """Remove `.chatref/*.md` files generated by the retired mirror mode."""
    mdir = Path(cwd) / LEGACY_MIRROR_DIR_NAME
    removed = 0
    if not mdir.is_dir():
        return 0
    for p in sorted(mdir.glob("*.md")):
        fm = parse_frontmatter(p)
        if str(fm.get("session_ref", "")) == "1":
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
    try:
        if not any(mdir.iterdir()):
            mdir.rmdir()
    except OSError:
        pass
    return removed


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def cmd_sync(args) -> int:
    background = bool(getattr(args, "background", False))
    lock = acquire_sync_lock(wait=5.0 if background else 30.0)
    if lock is None:
        if background:
            return 0
        print("另一个同步进程正在运行，请稍后重试。", file=sys.stderr)
        return 1
    store = Store()
    try:
        if background and args.full and not full_sync_due(store):
            return 0
        results = run_sync(store, only=args.source, full=args.full)
        total_new = sum(r["new"] for r in results)
        total_upd = sum(r["updated"] for r in results)
        total_del = sum(r["deleted"] for r in results)
        if args.json:
            out = {"sources": results, "new": total_new, "updated": total_upd, "deleted": total_del}
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print("增量同步完成：新增 %d，更新 %d，源端删除 %d" % (total_new, total_upd, total_del))
            for r in results:
                if not r["available"]:
                    print("- %-17s 未发现本地数据（跳过）" % r["source"])
                    continue
                line = "- %-17s 新 %d / 更 %d / 未变 %d / 删 %d" % (
                    r["source"], r["new"], r["updated"], r["unchanged"], r["deleted"])
                print(line)
                for w in r["warnings"]:
                    print("    注意：%s" % w)
    finally:
        store.close()
        lock.release()
    return 0


def _parse_when(value: str, is_end: bool = False) -> int:
    s = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        d = datetime.strptime(s, "%Y-%m-%d")
        if is_end:
            return int((d.replace(hour=23, minute=59, second=59, tzinfo=timezone.utc)).timestamp() * 1000)
        return int((d.replace(tzinfo=timezone.utc)).timestamp() * 1000)
    ms = ad.ms_from(s)
    if not ms:
        raise ValueError("无法解析时间：%s" % value)
    return ms


def search_sessions(store: Store, query: str, sources: Optional[List[str]] = None,
                    project: str = "", since: Optional[int] = None, until: Optional[int] = None,
                    include_archived: bool = False, include_subagents: bool = False,
                    limit: int = 8, deep: bool = False) -> List[dict]:
    """Search the session-title index.

    Default matches titles only (fast, matches the `agent:title` reference
    model). Pass ``deep=True`` to also match summaries and message bodies.
    Matching is case-insensitive and ignores space/hyphen differences
    (`claudecode` finds `Claude Code`); whitespace-separated terms are ANDed.
    A leading ``agent:`` / ``@agent:title`` prefix restricts the sources.
    Each hit carries ``_match``: exact | title | folded | deep | recent.
    """
    prefix_sources, text = split_agent_query(query or "")
    if prefix_sources:
        if sources:
            sources = [s for s in sources if s in prefix_sources]
            if not sources:
                return []
        else:
            sources = list(prefix_sources)
    terms = [t for t in re.split(r"\s+", clean_title(text)) if t]

    base = ["select s.* from sessions s where 1=1"]
    params: List = []
    if sources:
        base.append("and s.source in (%s)" % ",".join("?" for _ in sources))
        params.extend(sources)
    if not include_archived:
        base.append("and s.archived=0")
    if not include_subagents:
        base.append("and s.kind != 'subagent'")
    if since:
        base.append("and coalesce(s.updated_at, 0) >= ?")
        params.append(since)
    if until:
        base.append("and coalesce(s.updated_at, 0) <= ?")
        params.append(until)
    if project:
        p = ad.project_key(project)
        base.append("and (s.project_key like ? escape '\\' or s.project_path like ? escape '\\')")
        params.extend(["%" + _like_escape(p) + "%", "%" + _like_escape(project) + "%"])
    base_sql = " ".join(base)
    base_params = list(params)

    if deep and terms:
        conds = []
        qparams: List = []
        for term in terms:
            pat = "%" + _like_escape(term) + "%"
            conds.append(
                "(s.title like ? escape '\\' or s.summary like ? escape '\\' or exists ("
                "select 1 from messages m where m.session_key = s.key and m.text like ? escape '\\'))"
            )
            qparams.extend([pat, pat, pat])
        rows = [dict(r) for r in store.con.execute(
            base_sql + " and " + " and ".join(conds), base_params + qparams).fetchall()]
        seen = {r["key"] for r in rows}
        # SQLite LIKE misses folded titles (e.g. `claudecode` vs `Claude Code`)
        for r in store.con.execute(base_sql, base_params).fetchall():
            row = dict(r)
            if row["key"] in seen:
                continue
            tf = _fold(row.get("title") or "")
            if tf and all(_fold(t) and _fold(t) in tf for t in terms):
                rows.append(row)
                seen.add(row["key"])
    else:
        rows = [dict(r) for r in store.con.execute(base_sql, base_params).fetchall()]

    phrase_cf = clean_title(text).casefold()
    phrase_fold = _fold(text)
    hits: List[Tuple[float, dict]] = []
    for row in rows:
        title = row.get("title") or ""
        summary = row.get("summary") or ""
        tcf = title.casefold()
        tf = _fold(title)
        score = 0.0
        match_msg: Optional[dict] = None
        match_kind = "recent"
        msgs: List[dict] = []
        if terms:
            if deep:
                msgs = store.messages(row["key"])
            matched_all = True
            title_hit = False
            folded_only = False
            body_hit = False
            for term in terms:
                tc = term.casefold()
                tfold = _fold(term)
                term_score = 0.0
                if tc and tc in tcf:
                    term_score += 6 + (1 if tcf.startswith(tc) else 0)
                    title_hit = True
                elif tfold and tfold in tf:
                    term_score += 4
                    title_hit = True
                    folded_only = True
                if deep:
                    if tc and tc in summary.casefold():
                        term_score += 2
                        body_hit = True
                    c = 0
                    if tc:
                        for m in msgs:
                            if tc in (m.get("text") or "").casefold():
                                c += 1
                                if match_msg is None:
                                    match_msg = m
                    if c:
                        body_hit = True
                    term_score += min(c, 3)
                if term_score <= 0:
                    matched_all = False
                    break
                score += term_score
            if not matched_all:
                continue
            if phrase_fold and phrase_fold == tf:
                score += 12
            elif phrase_cf and phrase_cf in tcf:
                score += 5
            elif phrase_fold and phrase_fold in tf:
                score += 3
            if title_hit and not folded_only:
                match_kind = "title"
            elif title_hit:
                match_kind = "folded"
            elif body_hit:
                match_kind = "deep"
        if row.get("kind") == "subagent":
            score -= 2
        if row.get("archived"):
            score -= 1
        score += min(1.0, (row.get("updated_at") or 0) / 1e17)
        if match_msg:
            snippet = _snippet(match_msg["text"], terms[0])
        else:
            hint = summary or (msgs[0]["text"] if msgs else "") or title
            snippet = ad.derive_title(hint, 140)
        row["_score"] = round(score, 3)
        row["_snippet"] = snippet
        if not terms:
            row["_match"] = "recent"
        elif phrase_fold and tf == phrase_fold:
            row["_match"] = "exact"
        else:
            row["_match"] = match_kind
        hits.append((score, row))
    hits.sort(key=lambda x: (-x[0], -(x[1].get("updated_at") or 0)))
    return [h[1] for h in hits[:limit]]


def _snippet(text: str, term: str, width: int = 90) -> str:
    t = re.sub(r"\s+", " ", text or "").strip()
    if not t:
        return ""
    pos = t.lower().find(term.lower()) if term else -1
    if pos < 0:
        return t[: width * 2] + ("…" if len(t) > width * 2 else "")
    start = max(0, pos - width)
    end = min(len(t), pos + len(term) + width)
    out = t[start:end]
    if start > 0:
        out = "…" + out
    if end < len(t):
        out = out + "…"
    return out


def _search_item_json(h: dict, fuzzy: bool = False) -> dict:
    item = {k: v for k, v in h.items() if not k.startswith("_")}
    item["score"] = h.get("_score", 0)
    item["snippet"] = h.get("_snippet", "")
    item["match"] = "fuzzy" if fuzzy else h.get("_match", "title")
    if fuzzy:
        item["fuzzy"] = True
    return item


def _print_hit_list(hits: List[dict], fuzzy: bool = False) -> None:
    for i, h in enumerate(hits, 1):
        print("")
        tail = ""
        if fuzzy:
            tail = " · 相似度 %.2f" % h.get("_fuzzy_score", 0)
        elif h.get("_match") == "folded":
            tail = " · 忽略空格/连字符匹配"
        print("%d. **%s** — `%s`%s" % (i, h["ref"], h["key"], tail))
        meta = "   %s · %s · %s" % (
            ad.SOURCE_LABELS.get(h["source"], h["source"]),
            h.get("project_path") or "未标注项目",
            ad.fmt_time(h.get("updated_at")) or "时间未知",
        )
        if h.get("kind") == "digest":
            meta += " · 摘要型"
        if h.get("archived"):
            meta += " · 已归档"
        print(meta)
        print("   > %s" % h["_snippet"])


def cmd_search(args) -> int:
    store = Store()
    maybe_sync(store, args)
    since = _parse_when(args.since, False) if args.since else None
    until = _parse_when(args.until, True) if args.until else None
    sources = args.source
    deep = getattr(args, "deep", False)
    prefix_sources, text = split_agent_query(args.query)
    hits = search_sessions(store, args.query, sources=sources, project=args.project or "",
                           since=since, until=until, include_archived=args.include_archived,
                           include_subagents=args.include_subagents, limit=args.limit,
                           deep=deep)
    for h in hits:
        h["ref"] = format_ref(h)

    fuzzy_hits: List[dict] = []
    source_hits: List[dict] = []
    source_note = ""
    if not hits:
        # A bare client name/label (`claude code`, `codex`) lists that source's sessions.
        if not prefix_sources:
            srcs = source_keys_for(args.query)
            if srcs:
                source_hits = search_sessions(
                    store, "", sources=srcs, project=args.project or "", since=since, until=until,
                    include_archived=args.include_archived,
                    include_subagents=args.include_subagents, limit=args.limit)
                for h in source_hits:
                    h["ref"] = format_ref(h)
                    h["_match"] = "source"
                source_note = "、".join(ad.SOURCE_LABELS.get(s, s) for s in srcs)
        if not source_hits:
            if prefix_sources:
                hint_sources = [s for s in sources if s in prefix_sources] if sources else list(prefix_sources)
            else:
                hint_sources = sources
            q = text if prefix_sources else args.query
            if q:
                fuzzy_hits = suggest_sessions(store, hint_sources, q, limit=min(args.limit, 5),
                                              fallback_recent=False)
                for h in fuzzy_hits:
                    h["ref"] = format_ref(h)
                    h["_score"] = h.get("_fuzzy_score", 0)
                    h["_snippet"] = ad.derive_title(h.get("summary") or h.get("title") or "", 140)

    if args.json:
        if hits:
            payload = [_search_item_json(h) for h in hits]
        elif fuzzy_hits:
            payload = [_search_item_json(h, fuzzy=True) for h in fuzzy_hits]
        elif source_hits:
            payload = [_search_item_json(h) for h in source_hits]
        else:
            payload = []
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif hits:
        scope = "标题索引 + 正文" if deep else "标题索引"
        extra = "，忽略空格/连字符" if any(h.get("_match") == "folded" for h in hits) else ""
        print("找到 %d 条匹配（%s%s，按相关度排序）：" % (len(hits), scope, extra))
        _print_hit_list(hits)
        print("")
        print("在对话中输入 `@%s` 可直接引用（需安装 Hook）；或 `get \"<ref>\"` 读取。" % hits[0]["ref"])
    elif fuzzy_hits:
        print("没有找到精确匹配的会话。你是不是想找（模糊匹配，忽略大小写、空格与少量错字）：")
        _print_hit_list(fuzzy_hits, fuzzy=True)
        print("")
        print("可直接 `get \"<ref>\"` 读取，或用更精确的关键词重新搜索。")
    elif source_hits:
        print("没有找到标题匹配；按来源「%s」列出最近会话：" % source_note)
        _print_hit_list(source_hits)
    else:
        hint = "可先运行 `sync --full` 重建索引，或用 `--deep` 搜索正文。"
        print("没有找到匹配的会话。" + (hint if not deep else "可先运行 `sync --full` 重建索引，或放宽关键词/过滤条件。"))
    store.close()
    return 0


def _render_messages(msgs: List[dict], max_chars: int, roles: Optional[List[str]]) -> str:
    role_names = {"user": "用户", "assistant": "助手", "digest": "摘要"}
    out: List[str] = []
    used = 0
    per_msg = 2000 if max_chars else 0
    truncated = False
    for m in msgs:
        if roles and m["role"] not in roles:
            continue
        text = m["text"]
        if per_msg and len(text) > per_msg:
            text = text[:per_msg].rstrip() + "\n…（单条已截断）"
        block = "### %s%s\n\n%s\n" % (
            role_names.get(m["role"], m["role"]),
            " · " + ad.fmt_time(m.get("ts")) if m.get("ts") else "",
            ad.redact(text),
        )
        if max_chars and used + len(block) > max_chars:
            remain = max_chars - used
            if remain > 80:
                out.append(block[:remain].rstrip() + "\n…（输出已达上限，可用 --max-chars 0 查看完整内容）\n")
            truncated = True
            break
        out.append(block)
        used += len(block)
    body = "\n".join(out).strip()
    if not body:
        body = "（没有符合角色过滤的消息）"
    return body


def load_live_session(store: Store, key: str) -> dict:
    """Re-read one session from its source store and refresh the index row.

    Returns {"status": "ok"|"deleted"|"missing"|"unavailable"|"no_adapter",
             "row": ..., "messages": [...], "changed": bool}.
    """
    row = store.get_session(key)
    if not row:
        return {"status": "missing"}
    adapter = ad.adapter_for(row["source"])
    if adapter is None:
        return {"status": "no_adapter", "row": row}
    if not adapter.probe().get("available"):
        return {"status": "unavailable", "row": row}
    rec = adapter.load(row["session_id"], stored=row)
    if rec is None:
        store.remove_key(key, "missing_on_read")
        return {"status": "deleted", "row": row}
    changed = rec.get("fingerprint") != row.get("fingerprint")
    store.upsert(rec)
    live = store.get_session(key)
    msgs = store.messages(key)
    live["message_count"] = len(msgs)
    return {"status": "ok", "row": live, "messages": msgs, "changed": changed}


def cmd_get(args) -> int:
    store = Store()
    cwd = Path(args.cwd)
    target = args.ref
    # Legacy compatibility: accept an old .chatref mirror file path.
    if target.lower().endswith(".md") and os.path.exists(target):
        fm = parse_frontmatter(Path(target))
        if fm.get("key"):
            target = fm["key"]
    res = resolve_ref(store, target)
    if res["status"] != "ok":
        if res["status"] == "deleted":
            tomb = res.get("tombstone") or {}
            msg = "该会话已在源端删除，内容不可用（%s，标题：%s）。" % (
                ad.fmt_time(tomb.get("deleted_at")), tomb.get("title") or "-")
            if args.json:
                print(json.dumps({"deleted": True, "tombstone": tomb, "message": msg}, ensure_ascii=False, indent=2))
            else:
                print(msg)
            store.close()
            return 2
        sug = res.get("candidates") or []
        if args.json:
            print(json.dumps({"found": False, "ref": res["ref"], "suggestions": [
                {"ref": format_ref(r), "key": r["key"]} for r in sug]}, ensure_ascii=False, indent=2))
        else:
            print("未找到会话：%s。" % args.ref, file=sys.stderr)
            if sug:
                print("最接近的会话：", file=sys.stderr)
                for r in sug:
                    print("  - %s（`%s` · %s）" % (format_ref(r), r["key"], ad.fmt_time(r.get("updated_at")) or "-"),
                          file=sys.stderr)
            print("可先运行 `session-ref search <关键词>` 确认标题或 key。", file=sys.stderr)
        store.close()
        return 2
    row = res["row"]
    key = row["key"]
    live = load_live_session(store, key)
    if live["status"] == "deleted":
        clean_legacy_mirrors(cwd)
        msg = "源端已无此会话，判定为已删除；已清理索引项。"
        if args.json:
            print(json.dumps({"deleted": True, "key": key, "message": msg}, ensure_ascii=False, indent=2))
        else:
            print(msg)
        store.close()
        return 2
    if live["status"] == "unavailable":
        print("来源 %s 当前不可用（本地数据目录不存在），无法回源实时校验。" % row["source"], file=sys.stderr)
        store.close()
        return 3
    if live["status"] == "no_adapter":
        print("未知来源：%s" % row["source"], file=sys.stderr)
        store.close()
        return 2
    cur = live["row"]
    msgs = live["messages"]
    changed = live["changed"]
    result = {
        "key": key,
        "ref": format_ref(cur),
        "source": cur["source"],
        "source_label": ad.SOURCE_LABELS.get(cur["source"], cur["source"]),
        "session_id": cur["session_id"],
        "title": cur["title"],
        "project_path": cur["project_path"],
        "created_at": cur["created_at"],
        "updated_at": cur["updated_at"],
        "message_count": len(msgs),
        "archived": bool(cur["archived"]),
        "kind": cur["kind"],
        "refreshed": True,
        "index_updated": changed,
        "ambiguous": bool(res.get("multiple")),
        "messages": [m for m in msgs if m["role"] in (args.roles or ["user", "assistant", "digest"])],
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("## %s" % (cur["title"] or cur["session_id"]))
        print("")
        print("- 引用：`@%s`" % result["ref"])
        print("- 来源：%s (`%s`) · `%s`" % (result["source_label"], cur["source"], key))
        print("- 项目：%s" % (cur["project_path"] or "未标注"))
        print("- 时间：%s ~ %s" % (ad.fmt_time(cur["created_at"]) or "-", ad.fmt_time(cur["updated_at"]) or "-"))
        print("- 消息：%d 条 · 类型：%s%s" % (
            len(msgs), cur["kind"], " · 已归档" if cur["archived"] else ""))
        print("- 回源状态：已实时读取（索引%s）" % ("已更新" if changed else "未变化"))
        if res.get("multiple"):
            print("- 提示：存在 %d 条同名会话，已取最近更新的一条；可用 `get <完整 key>` 精确读取。" % len(res["candidates"]))
        print("")
        print("---")
        print("")
        print(_render_messages(msgs, args.max_chars, args.roles))
    store.close()
    return 0


def cmd_projects(args) -> int:
    store = Store()
    maybe_sync(store, args)
    rows = store.con.execute(
        "select project_path, project_key, source, count(*) as n, max(updated_at) as last from sessions "
        "where archived=0 and kind != 'subagent' group by project_key, source order by last desc"
    ).fetchall()
    groups: Dict[str, dict] = {}
    for r in rows:
        g = groups.setdefault(r["project_key"], {"project_path": r["project_path"] or "（未标注项目）",
                                                  "sources": {}, "total": 0, "last": 0})
        g["sources"][r["source"]] = r["n"]
        g["total"] += r["n"]
        g["last"] = max(g["last"], r["last"] or 0)
    data = sorted(groups.values(), key=lambda x: -x["last"])
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print("| 项目 | 会话数 | 来源分布 | 最近更新 |")
        print("|---|---|---|---|")
        for g in data[: args.limit]:
            dist = "、".join("%s %d" % (ad.SOURCE_LABELS.get(k, k), v) for k, v in
                            sorted(g["sources"].items(), key=lambda kv: -kv[1]))
            print("| `%s` | %d | %s | %s |" % (g["project_path"], g["total"], dist, local_dt(g["last"])))
    store.close()
    return 0


def cmd_timeline(args) -> int:
    store = Store()
    maybe_sync(store, args)
    sql = ["select * from sessions where archived=0 and kind != 'subagent'"]
    params: List = []
    if args.project:
        p = ad.project_key(args.project)
        sql.append("and (project_key like ? or project_path like ?)")
        params.extend(["%" + p + "%", "%" + args.project + "%"])
    if args.query:
        q = "%" + _like_escape(args.query) + "%"
        sql.append("and (title like ? escape '\\' or summary like ? escape '\\' or exists ("
                   "select 1 from messages m where m.session_key=sessions.key and m.text like ? escape '\\'))")
        params.extend([q, q, q])
    sql.append("order by coalesce(updated_at,0) asc limit ?")
    params.append(args.limit)
    rows = store.con.execute(" ".join(sql), params).fetchall()
    if args.json:
        print(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=2))
    else:
        if not rows:
            print("没有匹配的会话。")
        else:
            print("| 更新时间 | 来源 | 项目 | 标题 | key |")
            print("|---|---|---|---|---|")
            for r in rows:
                print("| %s | %s | %s | %s | `%s` |" % (
                    local_dt(r["updated_at"]), ad.SOURCE_LABELS.get(r["source"], r["source"]),
                    r["project_path"] or "-", (r["title"] or "").replace("|", "\\|"), r["key"]))
    store.close()
    return 0


def cmd_status(args) -> int:
    store = Store()
    probes = [a.probe() for a in ad.build_adapters()]
    counts = {r["source"]: r["n"] for r in store.con.execute(
        "select source, count(*) as n from sessions group by source")}
    tomb = {r["source"]: r["n"] for r in store.con.execute(
        "select source, count(*) as n from tombstones group by source")}
    total = sum(counts.values())
    last_sync = store.get_meta("last_sync")
    last_full = store.get_meta("last_full_sync")
    data = {
        "index": {
            "path": str(store.db_path), "sessions": total,
            "last_sync": local_dt(int(last_sync)) if last_sync else "",
            "last_full_sync": local_dt(int(last_full)) if last_full else "",
        },
        "sources": [
            {
                "source": p["source"], "label": p.get("label", ""), "available": p.get("available", False),
                "sessions": counts.get(p["source"], 0), "tombstones": tomb.get(p["source"], 0),
                "paths": p.get("paths", []), "files": p.get("files", 0),
                "warnings": p.get("warnings", []),
            }
            for p in probes
        ],
    }
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print("索引：`%s`（%d 条会话，上次同步 %s，上次全量 %s）" % (
            data["index"]["path"], total, data["index"]["last_sync"] or "从未",
            data["index"]["last_full_sync"] or "从未"))
        print("")
        print("| 来源 | 状态 | 会话 | 本地路径 | 备注 |")
        print("|---|---|---|---|---|")
        for s in data["sources"]:
            note = "；".join(s["warnings"]) if s["warnings"] else ""
            print("| %s (`%s`) | %s | %d | %s | %s |" % (
                s["label"], s["source"], "可用" if s["available"] else "未发现",
                s["sessions"], "<br>".join("`%s`" % p for p in s["paths"][:2]) or "-", note or "-"))
        print("")
        print("说明：会话格式属于各客户端内部实现，升级后可能变化；读取失败时会显式提示，不会写回源数据。")
    store.close()
    return 0


def cmd_clean(args) -> int:
    cwd = Path(args.cwd)
    if args.mirror or not (args.index or args.tombstones):
        removed = clean_legacy_mirrors(cwd)
        print("已清理旧版 .chatref 镜像文件 %d 个（仅删除带 session_ref 标记的文件）。" % removed)
    if args.index:
        home = ref_home()
        for name in ("index.db", "index.db-wal", "index.db-shm", "index.db-journal"):
            p = home / name
            if p.exists():
                try:
                    p.unlink()
                except OSError as e:
                    print("删除失败：%s (%s)" % (p, e))
        print("已删除索引数据库（下次运行会重建）。")
    if args.tombstones:
        store = Store()
        n = store.con.execute("delete from tombstones").rowcount
        store.con.commit()
        store.close()
        print("已清理墓碑记录 %d 条。" % n)
    return 0


def cmd_hook(args) -> int:
    import session_ref_hook as hk
    return hk.run_hook(args)


def cmd_install_hooks(args) -> int:
    import session_ref_hook as hk
    return hk.install_hooks(args)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _add_common_sync_flags(p):
    p.add_argument("--source", action="append", metavar="SOURCE",
                   help="仅处理指定来源或别名（如 claude、codex、agy、wb；可重复）")
    p.add_argument("--no-sync", action="store_true", help="跳过自动增量同步")
    p.add_argument("--cwd", default=argparse.SUPPRESS, help="工作区路径（默认当前目录）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="session-ref", description="跨客户端本地会话引用与检索（只读）")
    parser.add_argument("--cwd", default=os.getcwd(), help="工作区路径（默认当前目录）")
    sub = parser.add_subparsers(dest="cmd")

    p = sub.add_parser("sync", help="增量扫描所有来源并刷新标题索引")
    p.add_argument("--full", action="store_true", help="忽略缓存全量重扫")
    p.add_argument("--background", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--json", action="store_true")
    _add_common_sync_flags(p)
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("search", help="按标题搜索会话（默认只搜标题，支持别名与模糊建议）")
    p.add_argument("query")
    p.add_argument("--source", action="append", metavar="SOURCE",
                   help="按来源过滤，支持别名（如 claude、codex、agy、wb；可重复）")
    p.add_argument("--project", help="按项目路径过滤（子串匹配）")
    p.add_argument("--since")
    p.add_argument("--until")
    p.add_argument("--include-archived", action="store_true")
    p.add_argument("--include-subagents", action="store_true")
    p.add_argument("--deep", action="store_true", help="同时搜索正文与摘要（较慢）")
    p.add_argument("--limit", type=int, default=8)
    p.add_argument("--no-sync", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--cwd", default=argparse.SUPPRESS, help="工作区路径（默认当前目录）")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("get", help="按 agent:标题、key 或会话 ID 回源实时读取")
    p.add_argument("ref")
    p.add_argument("--roles", help="逗号分隔角色：user,assistant,digest")
    p.add_argument("--max-chars", type=int, default=6000, help="输出字符上限，0 为不限制")
    p.add_argument("--json", action="store_true")
    p.add_argument("--cwd", default=argparse.SUPPRESS, help="工作区路径（默认当前目录）")
    p.set_defaults(func=cmd_get)

    p = sub.add_parser("hook", help="作为客户端生命周期 Hook 运行（stdin JSON → stdout JSON）")
    p.add_argument("--client", choices=["claude", "codex", "antigravity"], required=True)
    p.add_argument("--event", help="SessionStart / UserPromptSubmit / PreInvocation")
    p.add_argument("--ttl", type=int, default=DEFAULT_HOOK_SYNC_TTL, help="标题索引刷新间隔（秒）")
    p.add_argument("--max-chars", type=int, default=6000, help="注入上下文的字符上限")
    p.set_defaults(func=cmd_hook)

    p = sub.add_parser("install-hooks", help="把 session-ref Hook 安装到客户端配置")
    p.add_argument("--client", choices=["claude", "codex", "antigravity", "all"], default="all")
    p.add_argument("--uninstall", action="store_true", help="移除已安装的 Hook")
    p.add_argument("--dry-run", action="store_true", help="只打印将写入的配置，不落盘")
    p.set_defaults(func=cmd_install_hooks)

    p = sub.add_parser("projects", help="按项目聚合统计")
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--json", action="store_true")
    _add_common_sync_flags(p)
    p.set_defaults(func=cmd_projects)

    p = sub.add_parser("timeline", help="跨平台会话时间线")
    p.add_argument("--project")
    p.add_argument("--query")
    p.add_argument("--limit", type=int, default=40)
    p.add_argument("--json", action="store_true")
    _add_common_sync_flags(p)
    p.set_defaults(func=cmd_timeline)

    p = sub.add_parser("status", help="查看来源可用性与索引状态")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("clean", help="清理旧版镜像/索引/墓碑（仅插件自有数据）")
    p.add_argument("--mirror", action="store_true", help="清理当前工作区遗留的 .chatref 镜像（默认）")
    p.add_argument("--index", action="store_true", help="删除索引数据库")
    p.add_argument("--tombstones", action="store_true", help="清空墓碑记录")
    p.add_argument("--cwd", default=argparse.SUPPRESS, help="工作区路径（默认当前目录）")
    p.set_defaults(func=cmd_clean)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    if getattr(args, "roles", None) and isinstance(args.roles, str):
        args.roles = [r.strip() for r in args.roles.split(",") if r.strip()]
    if getattr(args, "source", None):
        try:
            args.source = expand_source_filters(args.source)
        except ValueError as exc:
            parser.error(str(exc))
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print("session-ref 错误：%s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
