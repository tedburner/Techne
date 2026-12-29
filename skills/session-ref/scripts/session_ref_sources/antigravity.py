"""Local storage for AntigravityAppAdapter, AntigravityCliAdapter."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import List, Optional, Tuple

from session_ref_common import (
    SOURCE_LABELS, redact, ms_from, normalize_path, derive_title, _stat_fp, _SqliteSnapshot,
    _fingerprint, Adapter,
)


def _read_varint(b: bytes, i: int) -> Tuple[int, int]:
    r = 0
    s = 0
    while i < len(b):
        c = b[i]
        i += 1
        r |= (c & 0x7F) << s
        if not c & 0x80:
            return r, i
        s += 7
        if s > 63:
            raise ValueError("varint too long")
    raise ValueError("truncated varint")


def _pb_strings(data: bytes, depth: int = 0, out: Optional[List[str]] = None, max_depth: int = 5) -> List[str]:
    if out is None:
        out = []
    i = 0
    n = len(data)
    while i < n:
        try:
            tag, i = _read_varint(data, i)
        except ValueError:
            return out
        wt = tag & 7
        if wt == 0:
            try:
                _, i = _read_varint(data, i)
            except ValueError:
                return out
        elif wt == 1:
            i += 8
        elif wt == 5:
            i += 4
        elif wt == 2:
            try:
                ln, i = _read_varint(data, i)
            except ValueError:
                return out
            if ln < 0 or i + ln > n:
                return out
            chunk = data[i:i + ln]
            i += ln
            try:
                s = chunk.decode("utf-8")
                if s and len(s) <= 2000 and sum(ch.isprintable() or ch in "\n\t\r" for ch in s) / max(1, len(s)) > 0.92:
                    if len(s) > 1:
                        out.append(s)
                        continue
            except UnicodeDecodeError:
                pass
            if depth < max_depth:
                _pb_strings(chunk, depth + 1, out, max_depth)
        else:
            return out
    return out


_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}$|^[0-9a-fA-F]{20,}$")


def _pick_user_text(payload: Optional[bytes]) -> str:
    if not payload:
        return ""
    best = ""
    best_score = -1.0
    for s in _pb_strings(payload):
        t = s.strip()
        if len(t) < 3 or len(t) > 1500:
            continue
        if _UUID_RE.match(t):
            continue
        if t.startswith(("http://", "https://", "file://", "/", "f:\\", "F:\\", "C:\\")):
            continue
        if "\\" in t and len(t) > 20 and " " not in t and not re.search(r"[\u4e00-\u9fff]", t):
            continue
        cjk = len(re.findall(r"[\u4e00-\u9fff]", t))
        alpha = len(re.findall(r"[A-Za-z]", t))
        if cjk == 0 and alpha < 4:
            continue
        if " " not in t and cjk < 4:
            continue
        score = len(t) + (60 if cjk else 0) - (30 if "/" in t and cjk == 0 else 0)
        if score > best_score:
            best_score = score
            best = t
    # remove leading token artifacts
    best = re.sub(r"^[\s\"'A-Za-z0-9:.,{}()\[\]]{1,3}(?=[\u4e00-\u9fff])", "", best)
    return best.strip()


class _AntigravityAdapter(Adapter):
    subdir = ""

    def __init__(self, home: Optional[Path] = None):
        super().__init__(home)
        env_gemini = os.environ.get("GEMINI_HOME")
        base = Path(env_gemini).expanduser() if env_gemini else self.home / ".gemini"
        self.base = base / self.subdir
        self.summary_db = self.base / "conversation_summaries.db"
        self.conv_dir = self.base / "conversations"

    def probe(self) -> dict:
        available = self.summary_db.is_file()
        return {
            "source": self.source, "label": self.label,
            "available": available,
            "paths": [str(self.base)] if self.base.exists() else [],
            "files": len(list(self.conv_dir.glob("*.db"))) if self.conv_dir.is_dir() else 0,
            "warnings": [],
            "notes": "",
        }

    def _summaries(self, con, has_fts):
        arch = {}
        if has_fts:
            for row in con.execute("select conversation_id, max(archived) from conversations_fts group by conversation_id"):
                arch[str(row[0])] = bool(int(row[1] or 0))
        rows = con.execute("""
            select conversation_id, title, preview, step_count, last_modified_time,
                   workspace_uris, status, project_id, parent_conversation_id,
                   nesting_depth, last_user_input_time
            from conversation_summaries
        """)
        for r in rows:
            ws = ""
            try:
                uris = json.loads(r["workspace_uris"] or "[]")
                if isinstance(uris, list) and uris:
                    ws = normalize_path(uris[0])
            except Exception:
                ws = ""
            sid = str(r["conversation_id"])
            conv_db = self.conv_dir / (sid + ".db")
            fp = _fingerprint(dict(r), arch.get(sid), _stat_fp(conv_db), _stat_fp(Path(str(conv_db) + "-wal")))
            yield {
                "sid": sid, "title": (r["title"] or "").strip(), "preview": (r["preview"] or "").strip(),
                "step_count": r["step_count"], "updated": ms_from(r["last_modified_time"]),
                "created": ms_from(r["last_user_input_time"]) or ms_from(r["last_modified_time"]),
                "project_path": ws or (str(r["project_id"] or "") if r["project_id"] else ""),
                "project_id": r["project_id"], "parent_id": r["parent_conversation_id"],
                "nesting_depth": r["nesting_depth"], "archived": arch.get(sid, False),
                "fp": fp, "conv_db": conv_db,
                "kind": "subagent" if (r["parent_conversation_id"] or (r["nesting_depth"] or 0) > 0) else "chat",
            }

    @staticmethod
    def _fts_bodies(con, ids):
        result = {sid: ([], []) for sid in ids}
        placeholders = ",".join("?" for _ in ids)
        for sid, user, agent in con.execute(
                "select conversation_id, user_body, agent_body from conversations_fts "
                "where conversation_id in (%s) order by chunk_index" % placeholders, ids):
            users, agents = result[str(sid)]
            if user:
                users.append(str(user))
            if agent:
                agents.append(str(agent))
        return {k: ("\n".join(u), "\n".join(v)) for k, (u, v) in result.items()}

    def _step_messages(self, conv_db: Path) -> List[dict]:
        if not conv_db.exists():
            return []
        msgs: List[dict] = []
        with _SqliteSnapshot(conv_db) as con:
            rows = con.execute(
                "select idx, step_type, step_payload from steps where step_type in (14, 15) order by idx"
            ).fetchall()
        for r in rows:
            if r["step_type"] == 14:
                t = _pick_user_text(r["step_payload"])
                if t:
                    msgs.append({"role": "user", "text": t, "ts": None})
            # type 15 is an opaque assistant envelope; assistant text comes from FTS when available
        return msgs

    def _build_rec(self, s: dict, bodies: Tuple[str, str]) -> dict:
        sid = s["sid"]
        msgs: List[dict] = []
        user_body, agent_body = bodies
        if agent_body.strip() or user_body.strip():
            for line in user_body.splitlines():
                line = line.strip()
                if line:
                    msgs.append({"role": "user", "text": line, "ts": None})
            if agent_body.strip():
                msgs.append({"role": "assistant", "text": agent_body, "ts": None})
        if not msgs:
            msgs = self._step_messages(s["conv_db"])
        summary = derive_title(redact(agent_body or user_body or s["preview"]), 240)
        if not msgs and s["preview"]:
            msgs = [{"role": "digest", "text": s["preview"], "ts": None}]
            if s["kind"] == "chat":
                s["kind"] = "digest"
        return self._result(
            sid, s["fp"], msgs, title=s["title"] or None,
            project_path=s["project_path"], created_at=s["created"], updated_at=s["updated"],
            archived=s["archived"], kind=s["kind"],
            source_path=str(s["conv_db"]) if s["conv_db"].exists() else str(self.summary_db),
            summary=summary,
            meta={"project_id": s["project_id"], "parent_id": s["parent_id"], "step_count": s["step_count"]},
        )

    def _records(self, known, target=None):
        # A late FTS write need not update the summary or the conversation DB.
        # Recheck bodies on shared DB changes, but only reindex changed sessions.
        version = _fingerprint(_stat_fp(self.summary_db), _stat_fp(Path(str(self.summary_db) + "-wal")))
        with _SqliteSnapshot(self.summary_db) as con:
            has_fts = bool(con.execute("select 1 from sqlite_master where name='conversations_fts'").fetchone())
            changed = []
            for s in self._summaries(con, has_fts):
                if target is not None and s["sid"] != target:
                    continue
                previous = self._known_fp(known, s["sid"])
                if previous and previous.split(":")[0] == s["fp"] and (not has_fts or self.snapshot == version):
                    yield self._minimal(s["sid"], previous)
                else:
                    changed.append(s)
            for i in range(0, len(changed), 100):
                batch = changed[i:i + 100]
                bodies = self._fts_bodies(con, [s["sid"] for s in batch]) if has_fts else {}
                for s in batch:
                    sid = s["sid"]
                    body = bodies.get(sid, ("", ""))
                    if has_fts:
                        s["fp"] += ":" + _fingerprint(*body)
                    if self._known_fp(known, sid) == s["fp"]:
                        yield self._minimal(sid, s["fp"])
                    elif target is None:
                        rec = self._read_one(self._build_rec, s, body)
                        if rec:
                            yield rec
                    else:
                        yield self._build_rec(s, body)
        self.snapshot = version

    def iter_sessions(self, known):
        yield from self._records(known)

    def load(self, session_id, stored=None):
        return next(self._records({}, session_id), None)


class AntigravityAppAdapter(_AntigravityAdapter):
    source = "antigravity-app"
    label = SOURCE_LABELS["antigravity-app"]
    subdir = "antigravity"


class AntigravityCliAdapter(_AntigravityAdapter):
    source = "antigravity-cli"
    label = SOURCE_LABELS["antigravity-cli"]
    subdir = "antigravity-cli"
