"""Local storage for ClaudeCodeAdapter, QoderAdapter."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

from session_ref_common import (
    SOURCE_LABELS, ms_from, blocks_text, _stat_fp, _required_json, _scan_files,
    Adapter,
)


class _ClaudeStyleJsonlAdapter(Adapter):
    roots: List[Path] = []
    human_origin_required = False

    def _candidate_files(self) -> List[Path]:
        files: List[Path] = []
        for root in self.roots:
            if root.is_dir():
                files.extend(sorted(_scan_files(root, "*/*.jsonl")))
        return files

    def probe(self) -> dict:
        files = self._candidate_files()
        return {
            "source": self.source,
            "label": self.label,
            "available": bool(files) or any(r.exists() for r in self.roots),
            "paths": [str(p) for p in self.roots if p.exists()],
            "files": len(files),
            "warnings": [],
            "notes": "",
        }

    def _parse_file(self, path: Path, sid: str) -> Optional[dict]:
        fp = _stat_fp(path)
        msgs: List[dict] = []
        cwd = ""
        summary_title = ""
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                d = _required_json(line)
                typ = d.get("type")
                if typ == "summary" and isinstance(d.get("summary"), str) and d["summary"].strip():
                    summary_title = d["summary"].strip()
                    continue
                if typ not in ("user", "assistant"):
                    continue
                if d.get("isSidechain"):
                    continue
                msg = d.get("message") if isinstance(d.get("message"), dict) else {}
                role = msg.get("role") or typ
                if role not in ("user", "assistant"):
                    continue
                if role == "user" and self.human_origin_required:
                    origin = d.get("origin")
                    if isinstance(origin, dict) and origin.get("kind") and origin.get("kind") != "human":
                        continue
                text = blocks_text(msg.get("content"))
                if not text.strip():
                    continue
                ts = ms_from(d.get("timestamp")) or ms_from(d.get("time"))
                if not cwd and d.get("cwd"):
                    cwd = d["cwd"]
                msgs.append({"role": role, "text": text, "ts": ts})
        if not msgs and not summary_title:
            return self._empty(sid, path)
        if not msgs:
            return self._result(sid, fp, [], title=summary_title or sid, project_path=cwd, source_path=str(path))
        rec = self._result(
            sid, fp, msgs,
            title=summary_title or None,
            project_path=cwd,
            created_at=msgs[0]["ts"],
            updated_at=msgs[-1]["ts"],
            source_path=str(path),
        )
        return rec

    def _latest_files(self, target=None):
        seen: Dict[str, Tuple[Path, str, Tuple[int, int]]] = {}
        for path in self._candidate_files():
            sid = path.stem
            if target is not None and target != sid:
                continue
            try:
                st = path.stat()
            except FileNotFoundError:
                continue
            fp = "%d:%d" % (st.st_size, st.st_mtime_ns)
            order = (st.st_mtime_ns, st.st_size)
            if sid not in seen or seen[sid][2] < order:
                seen[sid] = (path, fp, order)
        return seen

    def iter_sessions(self, known: Dict[str, dict]) -> Iterator[dict]:
        for sid, (path, fp, _) in self._latest_files().items():
            if self._known_fp(known, sid) == fp:
                yield self._minimal(sid, fp, str(path))
                continue
            rec = self._read_one(self._parse_file, path, sid)
            if rec:
                yield rec

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
        current = self._latest_files(session_id).get(session_id)
        return self._parse_file(current[0], session_id) if current else None


class ClaudeCodeAdapter(_ClaudeStyleJsonlAdapter):
    source = "claude-code"
    label = SOURCE_LABELS["claude-code"]

    def __init__(self, home: Optional[Path] = None):
        super().__init__(home)
        cfg = os.environ.get("CLAUDE_CONFIG_DIR")
        base = Path(cfg).expanduser() if cfg else self.home / ".claude"
        self.roots = [base / "projects"]


class QoderAdapter(_ClaudeStyleJsonlAdapter):
    source = "qoder"
    label = SOURCE_LABELS["qoder"]
    human_origin_required = True

    def __init__(self, home: Optional[Path] = None):
        super().__init__(home)
        env_home = os.environ.get("QODER_HOME")
        if env_home:
            self.roots = [Path(env_home).expanduser() / "projects"]
        else:
            self.roots = [self.home / ".qoder" / "projects", self.home / ".qoder-cn" / "projects"]
