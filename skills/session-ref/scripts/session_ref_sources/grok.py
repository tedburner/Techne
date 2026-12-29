"""Local storage for GrokAdapter."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Iterator, List, Optional

from session_ref_common import (
    SOURCE_LABELS, ms_from, blocks_text, _safe_json, _stat_fp, _app_data_dirs, _SqliteSnapshot,
    _required_json, _fingerprint, Adapter,
)


class GrokAdapter(Adapter):
    source = "grok"
    label = SOURCE_LABELS["grok"]

    def __init__(self, home: Optional[Path] = None):
        super().__init__(home)
        env_home = os.environ.get("GROK_HOME")
        cands: List[Path] = []
        if env_home:
            cands.append(Path(env_home).expanduser() / "agent-host-daemon" / "sessions")
        else:
            cands.append(self.home / ".grok" / "agent-host-daemon" / "sessions")
            for base in _app_data_dirs("Grok", self.home) + _app_data_dirs("Grok Bot", self.home):
                cands.append(base / "agent-host-daemon" / "sessions")
        seen = set()
        self.dirs = []
        for d in cands:
            k = str(d).lower()
            if k not in seen:
                seen.add(k)
                self.dirs.append(d)

    def _sessions(self) -> List[Path]:
        out: List[Path] = []
        for d in self.dirs:
            if d.is_dir():
                out.extend(sorted(p for p in d.iterdir() if p.is_dir() and (p / "session.sqlite").exists()))
        return out

    def probe(self) -> dict:
        dirs = self._sessions()
        return {
            "source": self.source, "label": self.label,
            "available": bool(dirs) or any(d.exists() for d in self.dirs), "paths": [str(d) for d in self.dirs if d.exists()],
            "files": len(dirs), "warnings": [], "notes": "",
        }

    def _parse_dir(self, sdir: Path) -> Optional[dict]:
        dbp = sdir / "session.sqlite"
        mp = sdir / "meta.json"
        meta: dict = {}
        if mp.exists():
            meta = _required_json(mp.read_text(encoding="utf-8"))
        fp = _fingerprint(_stat_fp(dbp), _stat_fp(Path(str(dbp) + "-wal")), _stat_fp(mp))
        msgs: List[dict] = []
        with _SqliteSnapshot(dbp) as con:
            rows = con.execute(
                "select value from cursorDiskKV where key like 'agentKv:blob:%' order by rowid"
            ).fetchall()
        for row in rows:
            val = row[0]
            if isinstance(val, (bytes, bytearray)):
                raw = bytes(val)
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    continue
            else:
                text = str(val)
            text = text.strip()
            if not text.startswith("{"):
                continue
            obj = _safe_json(text)
            if not obj:
                continue
            role = obj.get("role")
            if role not in ("user", "assistant"):
                continue
            t = blocks_text(obj.get("content"))
            if not t.strip():
                continue
            msgs.append({"role": role, "text": t, "ts": None})
        sid = str(meta.get("sessionId") or sdir.name)
        created = ms_from(meta.get("createdAtMs"))
        updated = ms_from(meta.get("updatedAtMs"))
        return self._result(
            sid, fp, msgs, title=meta.get("title") or None,
            project_path=meta.get("workspacePath") or meta.get("cwd") or "",
            created_at=created, updated_at=updated,
            archived=bool(meta.get("isArchived")),
            source_path=str(sdir),
            meta={"session_dir": str(sdir)},
        )

    def _read_meta(self, mp: Path) -> dict:
        return _required_json(mp.read_text(encoding="utf-8"))

    def iter_sessions(self, known: Dict[str, dict]) -> Iterator[dict]:
        for sdir in self._sessions():
            mp = sdir / "meta.json"
            dbp = sdir / "session.sqlite"
            sid = sdir.name
            if mp.exists():
                meta = self._read_one(self._read_meta, mp)
                if meta is None:
                    continue
                sid = str(meta.get("sessionId") or sid)
            fp = _fingerprint(_stat_fp(dbp), _stat_fp(Path(str(dbp) + "-wal")), _stat_fp(mp))
            if self._known_fp(known, sid) == fp:
                yield self._minimal(sid, fp, str(sdir))
                continue
            rec = self._read_one(self._parse_dir, sdir)
            if rec:
                yield rec

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
        sdir = None
        if stored and stored.get("source_path"):
            p = Path(stored["source_path"])
            if (p / "session.sqlite").exists():
                sdir = p
        if sdir is None:
            for cand in self._sessions():
                if cand.name == session_id:
                    sdir = cand
                    break
        return self._parse_dir(sdir) if sdir else None
