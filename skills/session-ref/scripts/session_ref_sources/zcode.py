"""Local storage for ZCodeAdapter."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from session_ref_common import (
    SOURCE_LABELS, ms_from, _required_json, _SqliteSnapshot,
    _fingerprint, Adapter,
)


class ZCodeAdapter(Adapter):
    source = "zcode"
    label = SOURCE_LABELS["zcode"]

    def __init__(self, home: Optional[Path] = None):
        super().__init__(home)
        env_home = os.environ.get("ZCODE_HOME")
        self.base = Path(env_home).expanduser() if env_home else self.home / ".zcode"
        self.db_path = self.base / "cli" / "db" / "db.sqlite"

    def probe(self) -> dict:
        return {
            "source": self.source, "label": self.label,
            "available": self.db_path.exists(),
            "paths": [str(self.db_path)] if self.db_path.exists() else [],
            "files": 1 if self.db_path.exists() else 0, "warnings": [], "notes": "",
        }

    def _rows(self, con, sid=None):
        return con.execute(
            """
            select s.id, s.project_id, s.parent_id, s.directory, s.title,
                   s.time_created, s.time_updated, s.time_archived, s.time_deleted,
                   s.task_type,
                   (select count(*) from message m where m.session_id = s.id) as msg_count,
                   (select max(m.time_updated) from message m where m.session_id = s.id) as max_msg
            from session s
            """ + (" where s.id=?" if sid is not None else ""), (sid,) if sid is not None else ()
        ).fetchall()
    def _parse_messages(self, con: sqlite3.Connection, sid: str) -> List[dict]:
        rows = con.execute(
            """
            select m.id, m.time_created, m.data as mdata, p.data as pdata
            from message m left join part p on p.message_id = m.id
            where m.session_id = ?
            order by m.sequence, m.time_created, p.sequence
            """,
            (sid,),
        ).fetchall()
        grouped: List[Tuple[str, int, str, List[str]]] = []
        index: Dict[str, int] = {}
        for r in rows:
            mid = r["id"]
            md = _required_json(r["mdata"]) or {}
            role = md.get("role")
            if role not in ("user", "assistant"):
                continue
            pd = _required_json(r["pdata"]) if r["pdata"] else None
            ptext = ""
            if pd and pd.get("type") == "text" and isinstance(pd.get("text"), str):
                ptext = pd["text"]
            if mid not in index:
                index[mid] = len(grouped)
                grouped.append((role, ms_from(r["time_created"]), "", []))
            role0, ts0, _, parts = grouped[index[mid]]
            if ptext:
                parts.append(ptext)
        msgs = []
        for role, ts, _, parts in grouped:
            text = "\n".join(parts).strip()
            if text:
                msgs.append({"role": role, "text": text, "ts": ts})
        return msgs

    def _records(self, known, sid=None):
        with _SqliteSnapshot(self.db_path) as con:
            for row in self._rows(con, sid):
                if row["time_deleted"]:
                    continue
                key = row["id"]
                fp = _fingerprint(*tuple(row))
                if self._known_fp(known, key) == fp:
                    yield self._minimal(key, fp, str(self.db_path))
                    continue
                kind = "subagent" if row["parent_id"] or row["task_type"] == "subagent_child" else "chat"
                yield self._result(
                    key, fp, self._parse_messages(con, key), title=row["title"], project_path=row["directory"],
                    created_at=ms_from(row["time_created"]), updated_at=ms_from(row["time_updated"]),
                    archived=bool(row["time_archived"]), kind=kind, source_path=str(self.db_path),
                    meta={"project_id": row["project_id"], "parent_id": row["parent_id"]})

    def iter_sessions(self, known):
        yield from self._records(known)

    def load(self, session_id, stored=None):
        return next(self._records({}, session_id), None)
