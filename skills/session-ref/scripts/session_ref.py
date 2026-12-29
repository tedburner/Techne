#!/usr/bin/env python3
"""session-ref: search and reference local conversations across AI clients.

Commands: sync, search, get, mirror, projects, timeline, status, clean.
Read-only towards every client data store; owns only ~/.session-ref and the
`.chatref/` mirror directory in the current workspace.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import session_ref_adapters as ad  # noqa: E402

SCHEMA_VERSION = 1
MIRROR_DIR_NAME = ".chatref"
DEFAULT_SYNC_TTL = 300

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
        if not cur:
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

    def find_session(self, ref: str) -> Tuple[Optional[dict], Optional[dict]]:
        """Resolve key / bare session_id / mirror path. Returns (session, tombstone)."""
        ref = ref.strip()
        if ref.lower().endswith(".md") and os.path.exists(ref):
            fm = parse_frontmatter(Path(ref))
            if fm.get("key"):
                ref = fm["key"]
        if ":" in ref and ref.split(":", 1)[0] in ad.SOURCE_LABELS:
            row = self.get_session(ref)
            if row:
                return row, None
            t = self.con.execute("select * from tombstones where key=?", (ref,)).fetchone()
            return None, (dict(t) if t else None)
        rows = self.con.execute("select * from sessions where session_id=?", (ref,)).fetchall()
        if rows:
            rows = sorted(rows, key=lambda r: r["updated_at"] or 0, reverse=True)
            return dict(rows[0]), None
        ts = self.con.execute("select * from tombstones where session_id=?", (ref,)).fetchall()
        if ts:
            return None, dict(ts[0])
        return None, None

    def upsert(self, rec: dict):
        key = "%s:%s" % (rec["source"], rec["session_id"])
        now = ad.now_ms()
        msgs = rec.get("messages") or []
        title = rec.get("title") or rec["session_id"]
        summary = rec.get("summary") or ad.derive_title(msgs[0]["text"] if msgs else title, 200)
        pkey = ad.project_key(rec.get("project_path", ""))
        with self.con:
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

    def touch(self, rec: dict):
        key = "%s:%s" % (rec["source"], rec["session_id"])
        now = ad.now_ms()
        with self.con:
            self.con.execute(
                "update sessions set last_seen=?, source_path=coalesce(nullif(?,''), source_path) where key=?",
                (now, rec.get("source_path", ""), key),
            )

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
    results: List[dict] = []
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
        scan_ok = True
        try:
            for rec in adapter.iter_sessions(known):
                key = "%s:%s" % (rec["source"], rec["session_id"])
                seen.add(key)
                if rec.get("unchanged"):
                    store.touch(rec)
                    res["unchanged"] += 1
                    continue
                existed = key in known
                store.upsert(rec)
                if existed:
                    res["updated"] += 1
                else:
                    res["new"] += 1
        except Exception as exc:  # keep other sources working
            scan_ok = False
            res["warnings"].append("扫描失败: %s: %s" % (type(exc).__name__, exc))
        if scan_ok:
            res["deleted"] = store.mark_missing(adapter.source, seen)
        results.append(res)
    store.set_meta("last_sync", str(ad.now_ms()))
    return results


def maybe_sync(store: Store, args) -> None:
    if getattr(args, "no_sync", False):
        return
    last = store.get_meta("last_sync")
    try:
        age = (ad.now_ms() - int(last)) / 1000 if last else 1e9
    except ValueError:
        age = 1e9
    if age > DEFAULT_SYNC_TTL:
        run_sync(store, only=getattr(args, "source", None), quiet=True)


# ---------------------------------------------------------------------------
# mirror (.chatref)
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


def _mirror_content(row: dict) -> str:
    title = (row.get("title") or row["session_id"]).replace('"', '\\"')
    summary = re.sub(r"\s+", " ", row.get("summary") or "").strip()
    meta = {
        "session_ref": "1",
        "key": row["key"],
        "source": row["source"],
        "session_id": row["session_id"],
        "title": row.get("title") or row["session_id"],
        "project": row.get("project_path") or "",
        "updated_at": ad.fmt_time(row.get("updated_at")),
        "indexed_at": ad.fmt_time(row.get("indexed_at")),
        "fingerprint": row.get("fingerprint") or "",
    }
    lines = ["---"]
    for k, v in meta.items():
        if k == "session_ref":
            lines.append("session_ref: 1")
        else:
            lines.append("%s: %s" % (k, json.dumps(v, ensure_ascii=False)))
    lines.append("---")
    lines.append("")
    lines.append("# %s" % (row.get("title") or row["session_id"]))
    lines.append("")
    lines.append("> 这是指向会话的镜像指针，不保存完整正文。读取正文请回源："
                 "`python scripts/session_ref.py get \"%s\"`（或 `/session-ref %s`）。" % (row["key"], row["key"]))
    lines.append("")
    lines.append("- 来源：%s (`%s`)" % (ad.SOURCE_LABELS.get(row["source"], row["source"]), row["source"]))
    if row.get("project_path"):
        lines.append("- 项目：`%s`" % row["project_path"])
    if row.get("updated_at"):
        lines.append("- 更新时间：%s" % ad.fmt_time(row["updated_at"]))
    if summary:
        lines.append("")
        lines.append("## 定位摘要")
        lines.append(summary)
    lines.append("")
    return "\n".join(lines)


def mirror_filename(row: dict) -> str:
    date = local_date(row.get("updated_at") or row.get("created_at"))
    h = hashlib.sha1(row["key"].encode("utf-8")).hexdigest()[:6]
    return "%s-%s-%s-%s.md" % (date, row["source"], _slug(row.get("title") or ""), h)


def run_mirror(store: Store, cwd: Path, all_projects: bool = False, quiet: bool = False) -> dict:
    mdir = Path(cwd) / MIRROR_DIR_NAME
    pkey = ad.project_key(str(cwd))
    if all_projects:
        rows = store.con.execute(
            "select * from sessions where archived=0 and kind != 'subagent' order by updated_at desc"
        ).fetchall()
    else:
        rows = store.con.execute(
            "select * from sessions where archived=0 and kind != 'subagent' and project_key=? order by updated_at desc",
            (pkey,),
        ).fetchall()
    rows = [dict(r) for r in rows]
    desired: Dict[str, str] = {}
    for r in rows:
        desired[mirror_filename(r)] = _mirror_content(r)
    mdir.mkdir(parents=True, exist_ok=True)
    written = 0
    removed = 0
    keep = set()
    for name, content in desired.items():
        path = mdir / name
        keep.add(name)
        old = None
        if path.exists():
            try:
                old = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                old = None
        if old != content:
            tmp = mdir / (name + ".tmp")
            tmp.write_text(content, encoding="utf-8")
            os.replace(tmp, path)
            written += 1
    # remove stale files only if they carry our marker
    for p in sorted(mdir.glob("*.md")):
        if p.name in keep:
            continue
        fm = parse_frontmatter(p)
        if str(fm.get("session_ref", "")) == "1":
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
    if not quiet:
        print("镜像已更新：%s（匹配 %d 条，写入 %d，清理 %d）" % (mdir, len(rows), written, removed))
    return {"dir": str(mdir), "matched": len(rows), "written": written, "removed": removed}


def remove_mirror_for_key(cwd: Path, key: str) -> List[str]:
    mdir = Path(cwd) / MIRROR_DIR_NAME
    removed: List[str] = []
    if not mdir.is_dir():
        return removed
    for p in mdir.glob("*.md"):
        fm = parse_frontmatter(p)
        if str(fm.get("session_ref", "")) == "1" and fm.get("key") == key:
            try:
                p.unlink()
                removed.append(str(p))
            except OSError:
                pass
    return removed


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def cmd_sync(args) -> int:
    store = Store()
    results = run_sync(store, only=args.source, full=args.full)
    total_new = sum(r["new"] for r in results)
    total_upd = sum(r["updated"] for r in results)
    total_del = sum(r["deleted"] for r in results)
    if args.json:
        out = {"sources": results, "new": total_new, "updated": total_upd, "deleted": total_del}
        if not args.no_mirror:
            out["mirror"] = run_mirror(store, Path(args.cwd), all_projects=args.all_projects, quiet=True)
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
        if not args.no_mirror:
            run_mirror(store, Path(args.cwd), all_projects=args.all_projects)
    store.close()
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
                    limit: int = 8) -> List[dict]:
    terms = [t for t in re.split(r"\s+", query.strip()) if t]
    sql = ["select s.* from sessions s where 1=1"]
    params: List = []
    if sources:
        sql.append("and s.source in (%s)" % ",".join("?" for _ in sources))
        params.extend(sources)
    if not include_archived:
        sql.append("and s.archived=0")
    if not include_subagents:
        sql.append("and s.kind != 'subagent'")
    if since:
        sql.append("and coalesce(s.updated_at, 0) >= ?")
        params.append(since)
    if until:
        sql.append("and coalesce(s.updated_at, 0) <= ?")
        params.append(until)
    if project:
        p = ad.project_key(project)
        sql.append("and (s.project_key like ? escape '\\' or s.project_path like ? escape '\\')")
        params.extend(["%" + _like_escape(p) + "%", "%" + _like_escape(project) + "%"])
    for term in terms:
        pat = "%" + _like_escape(term) + "%"
        sql.append(
            "and (s.title like ? escape '\\' or s.summary like ? escape '\\' or exists ("
            "select 1 from messages m where m.session_key = s.key and m.text like ? escape '\\'))"
        )
        params.extend([pat, pat, pat])
    rows = store.con.execute(" ".join(sql), params).fetchall()
    hits: List[Tuple[float, dict]] = []
    for r in rows:
        row = dict(r)
        title = row["title"] or ""
        summary = row["summary"] or ""
        msgs = store.messages(row["key"])
        score = 0.0
        match_msg: Optional[dict] = None
        for term in terms:
            tl = term.lower()
            if tl in title.lower():
                score += 6
            if tl in summary.lower():
                score += 2
            c = 0
            for m in msgs:
                if tl in m["text"].lower():
                    c += 1
                    if match_msg is None:
                        match_msg = m
            score += min(c, 3)
        if terms and score <= 0:
            continue
        if row["kind"] == "subagent":
            score -= 2
        if row.get("archived"):
            score -= 1
        score += min(1.0, (row.get("updated_at") or 0) / 1e17)
        snippet = _snippet(match_msg["text"], terms[0]) if match_msg else ad.derive_title(
            summary or (msgs[0]["text"] if msgs else title), 140)
        row["_score"] = round(score, 3)
        row["_snippet"] = snippet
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


def cmd_search(args) -> int:
    store = Store()
    maybe_sync(store, args)
    since = _parse_when(args.since, False) if args.since else None
    until = _parse_when(args.until, True) if args.until else None
    sources = args.source
    hits = search_sessions(store, args.query, sources=sources, project=args.project or "",
                           since=since, until=until, include_archived=args.include_archived,
                           include_subagents=args.include_subagents, limit=args.limit)
    if args.json:
        print(json.dumps([
            {k: v for k, v in h.items() if not k.startswith("_")} | {"score": h["_score"], "snippet": h["_snippet"]}
            for h in hits
        ], ensure_ascii=False, indent=2))
    else:
        if not hits:
            print("没有找到匹配的会话。可先运行 `sync --full` 重建索引，或放宽关键词/过滤条件。")
        else:
            print("找到 %d 条匹配（全局搜索，按相关度排序）：" % len(hits))
            for i, h in enumerate(hits, 1):
                print("")
                print("%d. **%s** — `%s`" % (i, h["title"] or h["session_id"], h["key"]))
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


def cmd_get(args) -> int:
    store = Store()
    cwd = Path(args.cwd)
    target = args.ref
    # If target is a mirror file path, parse key first
    key_hint = None
    if target.lower().endswith(".md") and os.path.exists(target):
        fm = parse_frontmatter(Path(target))
        key_hint = fm.get("key")
    row, tomb = store.find_session(key_hint or target)
    if row is None and tomb is None and ":" not in (key_hint or target):
        # last resort: try treating as key prefix match
        cand = store.con.execute(
            "select key, session_id, source from sessions where key like ? limit 2",
            (target + "%",),
        ).fetchall()
        if len(cand) == 1:
            row = store.get_session(cand[0]["key"])
    if row is None:
        if tomb:
            msg = "该会话已在源端删除，内容不可用（%s，标题：%s）。" % (ad.fmt_time(tomb.get("deleted_at")), tomb.get("title") or "-")
            if args.json:
                print(json.dumps({"deleted": True, "tombstone": tomb, "message": msg}, ensure_ascii=False, indent=2))
            else:
                print(msg)
            return 2
        print("未找到会话：%s。先运行 `session-ref search <关键词>` 确认 key。" % args.ref, file=sys.stderr)
        return 2
    key = row["key"]
    adapter = ad.adapter_for(row["source"])
    if adapter is None:
        print("未知来源：%s" % row["source"], file=sys.stderr)
        return 2
    probe = adapter.probe()
    if not probe.get("available"):
        print("来源 %s 当前不可用（本地数据目录不存在），无法回源实时校验。" % row["source"], file=sys.stderr)
        return 3
    rec = adapter.load(row["session_id"], stored=row)
    if rec is None:
        # Source vanished: treat as deleted, remove mirror, record tombstone
        removed = remove_mirror_for_key(cwd, key)
        store.remove_key(key, "missing_on_read")
        msg = "源端已无此会话，判定为已删除；已清理索引项%s。" % (
            "，并删除镜像 " + ", ".join(removed) if removed else "")
        if args.json:
            print(json.dumps({"deleted": True, "key": key, "removed_mirrors": removed, "message": msg},
                             ensure_ascii=False, indent=2))
        else:
            print(msg)
        store.close()
        return 2
    changed = rec.get("fingerprint") != row.get("fingerprint")
    store.upsert(rec)
    live = store.get_session(key)
    msgs = store.messages(key)
    live["message_count"] = len(msgs)
    result = {
        "key": key,
        "source": live["source"],
        "source_label": ad.SOURCE_LABELS.get(live["source"], live["source"]),
        "session_id": live["session_id"],
        "title": live["title"],
        "project_path": live["project_path"],
        "created_at": live["created_at"],
        "updated_at": live["updated_at"],
        "message_count": len(msgs),
        "archived": bool(live["archived"]),
        "kind": live["kind"],
        "refreshed": True,
        "index_updated": changed,
        "messages": [m for m in msgs if m["role"] in (args.roles or ["user", "assistant", "digest"])],
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("## %s" % (live["title"] or live["session_id"]))
        print("")
        print("- 来源：%s (`%s`) · `%s`" % (result["source_label"], live["source"], key))
        print("- 项目：%s" % (live["project_path"] or "未标注"))
        print("- 时间：%s ~ %s" % (ad.fmt_time(live["created_at"]) or "-", ad.fmt_time(live["updated_at"]) or "-"))
        print("- 消息：%d 条 · 类型：%s%s" % (
            len(msgs), live["kind"], " · 已归档" if live["archived"] else ""))
        print("- 回源状态：已实时读取（索引%s）" % ("已更新" if changed else "未变化"))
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
    data = {
        "index": {"path": str(store.db_path), "sessions": total, "last_sync": local_dt(int(last_sync)) if last_sync else ""},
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
        print("索引：`%s`（%d 条会话，上次同步 %s）" % (
            data["index"]["path"], total, data["index"]["last_sync"] or "从未"))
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


def cmd_mirror(args) -> int:
    store = Store()
    maybe_sync(store, args)
    res = run_mirror(store, Path(args.cwd), all_projects=args.all_projects)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    store.close()
    return 0


def cmd_clean(args) -> int:
    cwd = Path(args.cwd)
    removed = 0
    if args.mirror or not (args.index or args.tombstones):
        mdir = cwd / MIRROR_DIR_NAME
        if mdir.is_dir():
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
        print("已清理当前工作区镜像文件 %d 个（仅删除带 session_ref 标记的文件）。" % removed)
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


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _add_common_sync_flags(p):
    p.add_argument("--source", action="append", choices=list(ad.SOURCE_LABELS.keys()),
                   help="仅处理指定来源（可重复）")
    p.add_argument("--no-sync", action="store_true", help="跳过自动增量同步")
    p.add_argument("--cwd", default=argparse.SUPPRESS, help="工作区路径（默认当前目录）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="session-ref", description="跨客户端本地会话引用与检索（只读）")
    parser.add_argument("--cwd", default=os.getcwd(), help="工作区路径（默认当前目录）")
    sub = parser.add_subparsers(dest="cmd")

    p = sub.add_parser("sync", help="增量扫描所有来源并刷新索引/镜像")
    p.add_argument("--full", action="store_true", help="忽略缓存全量重扫")
    p.add_argument("--all-projects", action="store_true", help="镜像包含所有项目的会话")
    p.add_argument("--no-mirror", action="store_true", help="只更新索引，不写 .chatref")
    p.add_argument("--json", action="store_true")
    _add_common_sync_flags(p)
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("search", help="全局搜索会话")
    p.add_argument("query")
    p.add_argument("--source", action="append", choices=list(ad.SOURCE_LABELS.keys()))
    p.add_argument("--project", help="按项目路径过滤（子串匹配）")
    p.add_argument("--since")
    p.add_argument("--until")
    p.add_argument("--include-archived", action="store_true")
    p.add_argument("--include-subagents", action="store_true")
    p.add_argument("--limit", type=int, default=8)
    p.add_argument("--no-sync", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--cwd", default=argparse.SUPPRESS, help="工作区路径（默认当前目录）")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("get", help="按 key/会话 ID/镜像文件回源实时读取")
    p.add_argument("ref")
    p.add_argument("--roles", help="逗号分隔角色：user,assistant,digest")
    p.add_argument("--max-chars", type=int, default=6000, help="输出字符上限，0 为不限制")
    p.add_argument("--json", action="store_true")
    p.add_argument("--cwd", default=argparse.SUPPRESS, help="工作区路径（默认当前目录）")
    p.set_defaults(func=cmd_get)

    p = sub.add_parser("mirror", help="为当前工作区生成 .chatref 镜像")
    p.add_argument("--all-projects", action="store_true")
    p.add_argument("--json", action="store_true")
    _add_common_sync_flags(p)
    p.set_defaults(func=cmd_mirror)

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

    p = sub.add_parser("clean", help="清理镜像/索引/墓碑（仅插件自有数据）")
    p.add_argument("--mirror", action="store_true", help="清理当前工作区 .chatref 镜像（默认）")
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
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print("session-ref 错误：%s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
