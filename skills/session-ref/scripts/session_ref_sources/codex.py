"""Local storage for CodexAdapter."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

from session_ref_common import (
    SOURCE_LABELS, ms_from, blocks_text, clean_user_text, is_injected_user_text, _stat_fp,
    _required_json, _fingerprint, _scan_files, Adapter,
)


class CodexAdapter(Adapter):
    source = "codex"
    label = SOURCE_LABELS["codex"]

    def __init__(self, home: Optional[Path] = None):
        super().__init__(home)
        env_home = os.environ.get("CODEX_HOME")
        self.base = Path(env_home).expanduser() if env_home else self.home / ".codex"
        self._index_cache: Optional[Dict[str, str]] = None

    def _index(self) -> Dict[str, str]:
        if self._index_cache is not None:
            return self._index_cache
        out: Dict[str, str] = {}
        p = self.base / "session_index.jsonl"
        if p.exists():
            with open(p, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    d = _required_json(line)
                    if d and d.get("id") and d.get("thread_name"):
                        out[str(d["id"])] = str(d["thread_name"])
        self._index_cache = out
        return out

    def _files(self) -> List[Tuple[Path, bool]]:
        out: List[Tuple[Path, bool]] = []
        for sub, archived in (("sessions", False), ("archived_sessions", True)):
            root = self.base / sub
            if root.is_dir():
                out.extend((p, archived) for p in sorted(_scan_files(root, "**/*.jsonl")))
        return out

    def probe(self) -> dict:
        files = self._files()
        return {
            "source": self.source, "label": self.label,
            "available": bool(files) or any((self.base / name).is_dir() for name in ("sessions", "archived_sessions")),
            "paths": [str(self.base)] if self.base.exists() else [],
            "files": len(files), "warnings": [], "notes": "",
        }

    def missing_warning(self, stored):
        folder = "archived_sessions" if stored["archived"] else "sessions"
        return "" if (self.base / folder).is_dir() else "Codex 会话目录不可用"

    def _fingerprint(self, path, sid, archived):
        return _fingerprint(_stat_fp(path), self._index().get(sid, ""), archived)

    def _sid_from_path(self, path: Path) -> str:
        m = re.search(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$", path.stem)
        return m.group(1) if m else path.stem

    def _parse_file(self, path: Path, archived: bool) -> Optional[dict]:
        msgs: List[dict] = []
        sid = ""
        cwd = ""
        created = None
        kind = "chat"
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                d = _required_json(line)
                typ = d.get("type")
                ts = ms_from(d.get("timestamp"))
                if typ == "session_meta":
                    p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
                    sid = str(p.get("id") or p.get("session_id") or "")
                    cwd = p.get("cwd") or cwd
                    created = ms_from(p.get("timestamp")) or ts or created
                    src = p.get("source")
                    if isinstance(src, dict) and "subagent" in str(src).lower():
                        kind = "subagent"
                    elif isinstance(src, str) and "subagent" in src.lower():
                        kind = "subagent"
                elif typ == "response_item":
                    p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
                    if p.get("type") != "message":
                        continue
                    role = p.get("role")
                    if role not in ("user", "assistant"):
                        continue
                    text = blocks_text(p.get("content"))
                    if not text.strip():
                        continue
                    if role == "user":
                        cleaned = clean_user_text(text)
                        if not cleaned or is_injected_user_text(cleaned):
                            continue
                        text = cleaned
                    msgs.append({"role": role, "text": text, "ts": ts})
        if not sid:
            sid = self._sid_from_path(path)
        idx_title = self._index().get(sid, "")
        if not msgs and not idx_title:
            return self._empty(sid, path)
        fp = self._fingerprint(path, sid, archived)
        rec = self._result(
            sid, fp, msgs,
            title=idx_title or None,
            project_path=cwd,
            created_at=created,
            updated_at=msgs[-1]["ts"] if msgs else None,
            archived=archived,
            kind=kind,
            source_path=str(path),
        )
        return rec

    def iter_sessions(self, known: Dict[str, dict]) -> Iterator[dict]:
        # Filename carries the session id in rollout-<timestamp>-<uuid>.jsonl
        for path, archived in self._files():
            sid = self._sid_from_path(path)
            fp = self._fingerprint(path, sid, archived)
            if self._known_fp(known, sid) == fp:
                yield self._minimal(sid, fp, str(path))
                continue
            rec = self._read_one(self._parse_file, path, archived)
            if rec:
                yield rec

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
        cand: Optional[Tuple[Path, bool]] = None
        if stored and stored.get("source_path"):
            p = Path(stored["source_path"])
            if p.exists():
                cand = (p, "archived_sessions" in p.parts)
        if cand is None:
            for path, archived in self._files():
                if self._sid_from_path(path) == session_id:
                    cand = (path, archived)
                    break
        if cand is None:
            return None
        return self._parse_file(*cand)
