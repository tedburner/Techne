"""Local storage for OpenCodeAdapter."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Dict, Iterator, List, Optional

from session_ref_common import (
    SOURCE_LABELS, ms_from, blocks_text, _content_texts, _required_json, _SqliteSnapshot,
    SourceError, _fingerprint, Adapter,
)


class OpenCodeAdapter(Adapter):
    source = "opencode"
    label = SOURCE_LABELS["opencode"]

    def __init__(self, home: Optional[Path] = None):
        super().__init__(home)
        env_home = os.environ.get("OPENCODE_HOME")
        if env_home:
            self.base = Path(env_home).expanduser()
        else:
            xdg = os.environ.get("XDG_DATA_HOME")
            self.base = (Path(xdg).expanduser() if xdg else self.home / ".local" / "share") / "opencode"
        self.db_path = self.base / "opencode.db"

    def probe(self) -> dict:
        return {
            "source": self.source, "label": self.label,
            "available": self.db_path.exists(),
            "paths": [str(self.db_path)] if self.db_path.exists() else [],
            "files": 1 if self.db_path.exists() else 0, "warnings": [], "notes": "",
        }

    @staticmethod
    def _tables(con: sqlite3.Connection) -> set:
        return {r[0] for r in con.execute("select name from sqlite_master where type='table'")}

    @staticmethod
    def _columns(con: sqlite3.Connection, table: str) -> set:
        return {r[1] for r in con.execute("pragma table_info(%s)" % table)}

    def _session_items(self, con: sqlite3.Connection) -> List[dict]:
        tables = self._tables(con)
        items: List[dict] = []
        seen_ids = set()
        if not {"session", "session_v2"} & tables:
            raise SourceError("OpenCode 缺少会话表")
        if "session_v2" in tables and "session_message" not in tables:
            raise SourceError("OpenCode 缺少 session_message 表")
        if "session" in tables and not {"message", "part"} <= tables:
            raise SourceError("OpenCode 旧表不完整")
        if "session_v2" in tables and "session_message" in tables:
            cols = self._columns(con, "session_v2")
            arch = "s.time_archived" if "time_archived" in cols else "NULL"
            sql = """
                select s.id, s.project_id, s.parent_id, s.directory, s.title,
                       s.time_created, s.time_updated, %s as time_archived,
                       (select count(*) from session_message m
                         where m.session_id = s.id and m.type in ('user', 'assistant')) as msg_count,
                       (select max(m.time_updated) from session_message m where m.session_id = s.id) as max_msg
                from session_v2 s
            """ % arch
            for r in con.execute(sql):
                d = dict(r)
                d.setdefault("time_deleted", None)
                d.setdefault("task_type", None)
                fp = _fingerprint("v2", d)
                items.append({"schema": "v2", "row": d, "fp": fp, "parts": "session_part" in tables})
                seen_ids.add(d["id"])
        if "session" in tables and "message" in tables and "part" in tables:
            cols = self._columns(con, "session")
            deleted = "s.time_deleted" if "time_deleted" in cols else "NULL"
            task = "s.task_type" if "task_type" in cols else "NULL"
            arch = "s.time_archived" if "time_archived" in cols else "NULL"
            sql = """
                select s.id, s.project_id, s.parent_id, s.directory, s.title,
                       s.time_created, s.time_updated, %s as time_archived,
                       %s as time_deleted, %s as task_type,
                       (select count(*) from message m where m.session_id = s.id) as msg_count,
                       (select max(m.time_updated) from message m where m.session_id = s.id) as max_msg
                from session s
            """ % (arch, deleted, task)
            for r in con.execute(sql):
                d = dict(r)
                if d["id"] in seen_ids or d.get("time_deleted"):
                    continue
                fp = _fingerprint("v1", d)
                items.append({"schema": "v1", "row": d, "fp": fp})
        return items

    def _parse_v2_messages(self, con: sqlite3.Connection, sid: str, has_parts: bool) -> List[dict]:
        rows = con.execute(
            """
            select id, type, time_created, data
            from session_message
            where session_id = ? and type in ('user', 'assistant')
            order by seq, time_created
            """,
            (sid,),
        ).fetchall()
        part_texts: Dict[str, List[str]] = {}
        if has_parts:
            for pr in con.execute(
                "select message_id, data from session_part where session_id = ? and type = 'text' order by message_id, ordinal",
                (sid,),
            ):
                pd = _required_json(pr["data"]) or {}
                txt = pd.get("text")
                if isinstance(txt, str) and txt.strip():
                    part_texts.setdefault(pr["message_id"], []).append(txt)
        msgs: List[dict] = []
        for r in rows:
            d = _required_json(r["data"]) or {}
            role = r["type"]
            if role == "user":
                raw = d.get("text")
                text = raw if isinstance(raw, str) and raw.strip() else blocks_text(d.get("content"))
                out = [text] if text.strip() else []
            else:
                chunks = list(_content_texts(d.get("content")))
                chunks.extend(part_texts.get(r["id"], []))
                seen = set()
                out = []
                for t in chunks:
                    s = t.strip()
                    if s and s not in seen:
                        seen.add(s)
                        out.append(t)
            text = "\n".join(out).strip()
            if text:
                msgs.append({"role": role, "text": text, "ts": ms_from(r["time_created"])})
        return msgs

    def _parse_v1_messages(self, con: sqlite3.Connection, sid: str) -> List[dict]:
        rows = con.execute(
            """
            select m.id, m.time_created, m.data as mdata, p.data as pdata
            from message m left join part p on p.message_id = m.id
            where m.session_id = ?
            order by m.time_created, p.time_created
            """,
            (sid,),
        ).fetchall()
        grouped: List[List] = []
        index: Dict[str, int] = {}
        for r in rows:
            md = _required_json(r["mdata"]) or {}
            role = md.get("role")
            if role not in ("user", "assistant"):
                continue
            mid = r["id"]
            if mid not in index:
                index[mid] = len(grouped)
                grouped.append([role, ms_from(r["time_created"]), []])
            pd = _required_json(r["pdata"]) if r["pdata"] else None
            if pd and pd.get("type") == "text" and isinstance(pd.get("text"), str) and pd["text"].strip():
                grouped[index[mid]][2].append(pd["text"])
        msgs: List[dict] = []
        for role, ts, parts in grouped:
            text = "\n".join(parts).strip()
            if text:
                msgs.append({"role": role, "text": text, "ts": ts})
        return msgs

    def _parse_item(self, con: sqlite3.Connection, item: dict) -> dict:
        row = item["row"]
        if item["schema"] == "v2":
            msgs = self._parse_v2_messages(con, row["id"], bool(item.get("parts")))
        else:
            msgs = self._parse_v1_messages(con, row["id"])
        kind = "subagent" if (row.get("parent_id") or row.get("task_type") == "subagent_child") else "chat"
        return self._result(
            row["id"], item["fp"], msgs, title=row["title"] or None,
            project_path=row["directory"] or "",
            created_at=ms_from(row["time_created"]), updated_at=ms_from(row["time_updated"]),
            archived=bool(row.get("time_archived")), kind=kind,
            source_path=str(self.db_path),
            meta={"project_id": row["project_id"], "parent_id": row["parent_id"], "schema": item["schema"]},
        )

    def iter_sessions(self, known: Dict[str, dict]) -> Iterator[dict]:
        with _SqliteSnapshot(self.db_path) as con:
            items = self._session_items(con)
            for item in items:
                sid = item["row"]["id"]
                fp = item["fp"]
                if self._known_fp(known, sid) == fp:
                    yield self._minimal(sid, fp, str(self.db_path))
                else:
                    yield self._parse_item(con, item)

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
        with _SqliteSnapshot(self.db_path) as con:
            for item in self._session_items(con):
                if item["row"]["id"] == session_id:
                    return self._parse_item(con, item)
        return None
