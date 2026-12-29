"""Local storage for KiroAdapter."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, Iterator, List, Optional

from session_ref_common import (
    SOURCE_LABELS, ms_from, blocks_text, _stat_fp, _app_data_dirs, SourceError, _fingerprint,
    _scan_files, Adapter,
)


class KiroAdapter(Adapter):
    source = "kiro"
    label = SOURCE_LABELS["kiro"]

    def __init__(self, home: Optional[Path] = None):
        super().__init__(home)
        env_home = os.environ.get("KIRO_HOME")
        dirs: List[Path] = []
        if env_home:
            dirs.append(Path(env_home).expanduser() / "sessions")
        else:
            dirs.append(self.home / ".kiro" / "sessions")
            for base in _app_data_dirs("Kiro", self.home):
                dirs.append(base / "User" / "globalStorage" / "kiro.kiroagent" / "sessions")
        seen = set()
        self.dirs = []
        for d in dirs:
            k = str(d).lower()
            if k not in seen:
                seen.add(k)
                self.dirs.append(d)

    def _index(self) -> Dict[str, dict]:
        out: Dict[str, dict] = {}
        for d in self.dirs:
            p = d / "sessions.json"
            if not p.exists():
                continue
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                raise SourceError("Kiro 会话清单格式不兼容")
            for row in data:
                if isinstance(row, dict) and row.get("sessionId"):
                    out[str(row["sessionId"])] = row
        return out

    def _session_fp(self, path: Path, info: dict) -> str:
        return _fingerprint(
            _stat_fp(path),
            info.get("title") or "",
            info.get("workspaceDirectory") or "",
            info.get("dateCreated") or "",
        )

    def _files(self) -> List[Path]:
        out: List[Path] = []
        for d in self.dirs:
            if d.is_dir():
                out.extend(sorted(p for p in _scan_files(d, "*.json") if p.name != "sessions.json"))
        # dedupe by session id, first dir wins
        seen = set()
        res = []
        for p in out:
            if p.stem in seen:
                continue
            seen.add(p.stem)
            res.append(p)
        return res

    def probe(self) -> dict:
        files = self._files()
        return {
            "source": self.source, "label": self.label,
            "available": bool(files) or any(d.exists() for d in self.dirs), "paths": [str(d) for d in self.dirs if d.exists()],
            "files": len(files), "warnings": [], "notes": "",
        }

    def _parse_file(self, path: Path, idx: Dict[str, dict]) -> Optional[dict]:
        sid = path.stem
        info = idx.get(sid, {})
        fp = self._session_fp(path, info)
        msgs: List[dict] = []
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        history = data.get("history") if isinstance(data, dict) else None
        if not isinstance(history, list):
            raise SourceError("Kiro 会话缺少 history")
        if history:
            for entry in history:
                if not isinstance(entry, dict):
                    continue
                msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
                role = msg.get("role")
                if role not in ("user", "assistant"):
                    continue
                text = blocks_text(msg.get("content"))
                if not text.strip():
                    continue
                msgs.append({"role": role, "text": text, "ts": None})
        ws = info.get("workspaceDirectory") or (data.get("workspaceDirectory") if isinstance(data, dict) else "")
        created = ms_from(info.get("dateCreated"))
        st = path.stat()
        updated = max(created or 0, int(st.st_mtime * 1000)) or created
        return self._result(
            sid, fp, msgs, title=(info.get("title") or None), project_path=ws or "",
            created_at=created or updated, updated_at=updated, source_path=str(path),
        )

    def iter_sessions(self, known: Dict[str, dict]) -> Iterator[dict]:
        idx = self._index()
        for path in self._files():
            sid = path.stem
            fp = self._session_fp(path, idx.get(sid, {}))
            if self._known_fp(known, sid) == fp:
                yield self._minimal(sid, fp, str(path))
                continue
            rec = self._read_one(self._parse_file, path, idx)
            if rec:
                yield rec

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
        idx = self._index()
        path = None
        if stored and stored.get("source_path"):
            p = Path(stored["source_path"])
            if p.exists():
                path = p
        if path is None:
            for cand in self._files():
                if cand.stem == session_id:
                    path = cand
                    break
        return self._parse_file(path, idx) if path else None
