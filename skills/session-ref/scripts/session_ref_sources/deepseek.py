"""Local storage for DeepSeekHarnessAdapter."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, Iterator, List, Optional

from session_ref_common import (
    SOURCE_LABELS, ms_from, blocks_text, _zstd_backend, _read_maybe_zstd,
    _dsh_injected_user_text, clean_user_text, is_injected_user_text, _stat_fp, SourceError,
    _required_json, _fingerprint, _scan_files, Adapter,
)


class DeepSeekHarnessAdapter(Adapter):
    source = "deepseek-harness"
    label = SOURCE_LABELS["deepseek-harness"]

    def __init__(self, home: Optional[Path] = None):
        super().__init__(home)
        env_home = os.environ.get("DSH_HOME")
        self.base = Path(env_home).expanduser() if env_home else self.home / ".dsh"
        self.root = self.base / "sessions"
        self.empty_dirs = set()

    def _files(self) -> List[Path]:
        if not self.root.is_dir():
            return []
        chosen = {}
        for pat in ("**/session.v*.jsonl.zstd", "**/session.v*.jsonl"):
            for p in _scan_files(self.root, pat):
                if not p.is_file():
                    continue
                try:
                    version = re.search(r"session\.v(\d+)", p.name)
                    mt = (p.stat().st_mtime_ns, int(version[1]) if version else 0)
                except FileNotFoundError:
                    raise SourceError("扫描期间日志发生变化")
                key = str(p.parent)
                prev = chosen.get(key)
                if prev is None or (mt, p.name) > (prev[1], prev[0].name):
                    chosen[key] = (p, mt)
        return sorted((v[0] for v in chosen.values()), key=lambda x: str(x))

    def probe(self) -> dict:
        files = self._files()
        warnings: List[str] = []
        if any(p.suffix.lower() == ".zstd" for p in files) and _zstd_backend() is None:
            warnings.append("缺少 zstd 解码器（需要 Python 3.14+、zstandard 或 zstd 命令），无法读取 DeepSeek Harness 会话")
        return {
            "source": self.source, "label": self.label,
            "available": bool(files) or self.root.exists(),
            "paths": [str(self.root)] if self.root.exists() else [],
            "files": len(files), "warnings": warnings, "notes": "",
        }

    def _parse_file(self, path: Path) -> Optional[dict]:
        fp = _fingerprint(path.name, _stat_fp(path))
        raw = _read_maybe_zstd(path)
        header: dict = {}
        title = ""
        msgs: List[dict] = []
        last_ts: Optional[int] = None
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            d = _required_json(line)
            typ = d.get("type")
            ts = ms_from(d.get("time"))
            if ts:
                last_ts = ts if last_ts is None else max(last_ts, ts)
            if typ == "session":
                header = d
            elif typ == "session/title":
                data = d.get("data") if isinstance(d.get("data"), dict) else {}
                t = data.get("title")
                if isinstance(t, str) and t.strip():
                    title = t.strip()
            elif typ == "user/message":
                data = d.get("data") if isinstance(d.get("data"), dict) else {}
                content = data.get("content")
                if content is None and isinstance(data.get("message"), dict):
                    content = data["message"].get("content")
                text = blocks_text(content)
                cleaned = clean_user_text(text)
                if not cleaned or is_injected_user_text(cleaned) or _dsh_injected_user_text(cleaned):
                    continue
                msgs.append({"role": "user", "text": cleaned, "ts": ts})
            elif typ == "assistant/message":
                data = d.get("data") if isinstance(d.get("data"), dict) else {}
                msg = data.get("message") if isinstance(data.get("message"), dict) else data
                text = blocks_text(msg.get("content"))
                if text.strip():
                    msgs.append({"role": "assistant", "text": text, "ts": ts})
        sid = str(header.get("id") or "").strip() or path.parent.name or path.stem
        if not msgs and not title:
            return self._empty(sid, path)
        cwd = str(header.get("cwd") or "")
        created = ms_from(header.get("createdAt"))
        origin = str(header.get("origin") or "")
        parent = str(header.get("parentSession") or "")
        depth = header.get("delegationDepth")
        kind = "subagent" if (origin == "subagent" or parent or (isinstance(depth, int) and depth > 0)) else "chat"
        updated = last_ts or (msgs[-1]["ts"] if msgs else None) or created
        meta = {"parent_session": parent} if parent else {}
        return self._result(
            sid, fp, msgs, title=title or None, project_path=cwd,
            created_at=created, updated_at=updated, kind=kind,
            source_path=str(path), meta=meta,
        )

    def iter_sessions(self, known: Dict[str, dict]) -> Iterator[dict]:
        known_by_path = {
            row["source_path"]: row
            for row in known.values()
            if row.get("source") == self.source and row.get("source_path")
        }
        for path in self._files():
            fp = _fingerprint(path.name, _stat_fp(path))
            path_row = known_by_path.get(str(path))
            if path_row and path_row.get("fingerprint") == fp:
                yield self._minimal(path_row["session_id"], fp, str(path))
                continue
            sid = path.parent.name or path.stem
            if self._known_fp(known, sid) == fp:
                yield self._minimal(sid, fp, str(path))
                continue
            rec = self._read_one(self._parse_file, path)
            if rec:
                yield rec

    def is_empty(self, stored):
        # A rotated file can have a different name and no session header yet.
        path = stored.get("source_path")
        return super().is_empty(stored) or bool(path and Path(path).parent in self.empty_dirs)

    def _empty(self, sid, path):
        self.empty_dirs.add(path.parent)
        return super()._empty(sid, path)

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
        files = self._files()
        old = stored.get("source_path") if stored else None
        parent = Path(old).parent if old else None
        # Select the active version in the same directory before inspecting other
        # logs. A header id can differ from the directory name.
        for path in files:
            if path.parent == parent or (parent is None and path.parent.name == session_id):
                return self._parse_file(path)
        for path in files:
            rec = self._read_one(self._parse_file, path)
            if rec and rec["session_id"] == session_id:
                return rec
        if self.errors:
            raise SourceError("部分日志不可读，无法确认会话是否已删除")
        return None
