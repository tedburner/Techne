"""Local storage for WorkBuddyAdapter."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Iterator, List, Optional

from session_ref_common import (
    SOURCE_LABELS, ms_from, blocks_text, clean_user_text, is_injected_user_text, _stat_fp,
    _required_json, _scan_files, Adapter,
)


class WorkBuddyAdapter(Adapter):
    source = "workbuddy"
    label = SOURCE_LABELS["workbuddy"]

    def __init__(self, home: Optional[Path] = None):
        super().__init__(home)
        env_home = os.environ.get("WORKBUDDY_HOME")
        self.root = (Path(env_home).expanduser() if env_home else self.home / ".workbuddy") / "projects"

    def _files(self) -> List[Path]:
        if not self.root.is_dir():
            return []
        return sorted(_scan_files(self.root, "*/*.jsonl"))

    def probe(self) -> dict:
        files = self._files()
        return {
            "source": self.source, "label": self.label,
            "available": bool(files) or self.root.exists(),
            "paths": [str(self.root)] if self.root.exists() else [],
            "files": len(files), "warnings": [], "notes": "",
        }

    def _parse_file(self, path: Path, sid: str) -> Optional[dict]:
        fp = _stat_fp(path)
        msgs: List[dict] = []
        cwd = ""
        title = ""
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                d = _required_json(line)
                typ = d.get("type")
                if typ == "ai-title" and d.get("aiTitle"):
                    title = str(d["aiTitle"]).strip()
                    continue
                if typ != "message":
                    continue
                role = d.get("role")
                if role not in ("user", "assistant"):
                    continue
                text = blocks_text(d.get("content"))
                if not text.strip():
                    continue
                if role == "user":
                    cleaned = clean_user_text(text)
                    if not cleaned or is_injected_user_text(cleaned):
                        continue
                    text = cleaned
                if d.get("cwd"):
                    cwd = d["cwd"]
                msgs.append({"role": role, "text": text, "ts": ms_from(d.get("timestamp"))})
        if not msgs and not title:
            return self._empty(sid, path)
        return self._result(
            sid, fp, msgs, title=title or None, project_path=cwd,
            created_at=d_first_ts(msgs), updated_at=msgs[-1]["ts"] if msgs else None,
            source_path=str(path),
        )

    def iter_sessions(self, known: Dict[str, dict]) -> Iterator[dict]:
        for path in self._files():
            sid = path.stem
            fp = _stat_fp(path)
            if self._known_fp(known, sid) == fp:
                yield self._minimal(sid, fp, str(path))
                continue
            rec = self._read_one(self._parse_file, path, sid)
            if rec:
                yield rec

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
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
        return self._parse_file(path, session_id) if path else None


def d_first_ts(msgs: List[dict]) -> Optional[int]:
    return next((m.get("ts") for m in msgs if m.get("ts")), None)
