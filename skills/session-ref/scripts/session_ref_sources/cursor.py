"""Local storage for CursorAdapter."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

from session_ref_common import (
    SOURCE_LABELS, decode_dir_slug, blocks_text, _stat_fp, _required_json,
    _scan_files, Adapter,
)


class CursorAdapter(Adapter):
    source = "cursor"
    label = SOURCE_LABELS["cursor"]

    def __init__(self, home: Optional[Path] = None):
        super().__init__(home)
        env_home = os.environ.get("CURSOR_HOME")
        self.base = Path(env_home).expanduser() if env_home else self.home / ".cursor"
        self.root = self.base / "projects"

    def _files(self) -> List[Tuple[Path, str]]:
        out: List[Tuple[Path, str]] = []
        if self.root.is_dir():
            for p in sorted(_scan_files(self.root, "*/agent-transcripts/*/*.jsonl")):
                proj = p.parents[2].name
                out.append((p, decode_dir_slug(proj)))
        return out

    def probe(self) -> dict:
        files = self._files()
        return {
            "source": self.source, "label": self.label,
            "available": bool(files) or self.root.exists(), "paths": [str(self.root)] if self.root.exists() else [],
            "files": len(files), "warnings": [], "notes": "",
        }

    def _parse_file(self, path: Path, project_path: str) -> Optional[dict]:
        sid = path.parent.name
        fp = _stat_fp(path)
        msgs: List[dict] = []
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                d = _required_json(line)
                role = d.get("role")
                if role not in ("user", "assistant"):
                    continue
                msg = d.get("message") if isinstance(d.get("message"), dict) else {}
                text = blocks_text(msg.get("content"))
                if text.strip():
                    msgs.append({"role": role, "text": text, "ts": None})
        if not msgs:
            return self._empty(sid, path)
        st = path.stat()
        updated = int(st.st_mtime * 1000)
        return self._result(
            sid, fp, msgs, project_path=project_path,
            created_at=msgs[0]["ts"] or updated, updated_at=updated, source_path=str(path),
        )

    def iter_sessions(self, known: Dict[str, dict]) -> Iterator[dict]:
        for path, proj in self._files():
            sid = path.parent.name
            fp = _stat_fp(path)
            if self._known_fp(known, sid) == fp:
                yield self._minimal(sid, fp, str(path))
                continue
            rec = self._read_one(self._parse_file, path, proj)
            if rec:
                yield rec

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
        path = None
        if stored and stored.get("source_path"):
            p = Path(stored["source_path"])
            if p.exists():
                path = p
        if path is None:
            for cand, proj in self._files():
                if cand.parent.name == session_id:
                    path = cand
                    break
        if path is None:
            return None
        proj = decode_dir_slug(path.parents[2].name)
        return self._parse_file(path, proj)
