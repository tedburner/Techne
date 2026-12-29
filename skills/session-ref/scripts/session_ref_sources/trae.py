"""Local storage for TraeAdapter."""
from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator, List, Optional

from session_ref_common import (
    SOURCE_LABELS, redact, ms_from, decode_dir_slug, derive_title, blocks_text, _stat_fp,
    _app_data_dirs, _SqliteSnapshot, SourceError, _required_json, _scan_files, Adapter,
)


class TraeAdapter(Adapter):
    source = "trae"
    label = SOURCE_LABELS["trae"]

    def __init__(self, home: Optional[Path] = None):
        super().__init__(home)
        env_home = os.environ.get("TRAE_HOME")
        env_cn = os.environ.get("TRAE_CN_HOME")
        self.trae_home = Path(env_home).expanduser() if env_home else self.home / ".trae"
        self.trae_cn_home = Path(env_cn).expanduser() if env_cn else self.home / ".trae-cn"
        roots: List[Path] = [self.trae_cn_home / "memory" / "projects", self.trae_home / "memory" / "projects"]
        for base in _app_data_dirs("Trae CN", self.home) + _app_data_dirs("Trae", self.home):
            roots.append(base / "memory" / "projects")
        seen = set()
        self.memory_roots = []
        for r in roots:
            k = str(r).lower()
            if k not in seen:
                seen.add(k)
                self.memory_roots.append(r)
        self.state_db = self.trae_home / "cli" / "state_5.sqlite"

    def _warnings(self) -> List[str]:
        notes = []
        for base in _app_data_dirs("Trae CN", self.home) + _app_data_dirs("Trae", self.home):
            enc = base / "ModularData" / "ai-agent" / "database.db"
            if enc.exists():
                notes.append("Trae IDE 会话库为加密格式（%s），不解析；IDE 会话使用 memory 摘要，CLI 会话读取 threads/rollout。" % enc)
                break
        return notes

    def probe(self) -> dict:
        files = self._memory_files()
        has_cli = self.state_db.is_file()
        return {
            "source": self.source, "label": self.label,
            "available": bool(files or has_cli) or any(p.exists() for p in self.memory_roots),
            "paths": [str(p) for p in self.memory_roots if p.exists()] + ([str(self.state_db)] if self.state_db.exists() else []),
            "files": len(files) + int(has_cli),
            "warnings": self._warnings(),
            "notes": "IDE 摘要 + CLI 会话" if files else "CLI 会话",
        }

    def _memory_files(self) -> List[Path]:
        out: List[Path] = []
        for root in self.memory_roots:
            if root.is_dir():
                out.extend(sorted(_scan_files(root, "*/*/session_memory_*.jsonl")))
        return out

    def missing_warning(self, stored):
        if "trae-cli-rollout" in stored.get("meta_json", "") and not self.state_db.exists():
            return "Trae CLI 会话库不可用"
        if stored["kind"] == "digest" and not any(p.is_dir() for p in self.memory_roots):
            return "Trae 摘要目录不可用"
        return ""

    def _thread_rows(self) -> List[dict]:
        if not self.state_db.exists():
            return []
        with _SqliteSnapshot(self.state_db) as con:
            tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
            if "threads" not in tables:
                raise SourceError("Trae 缺少 threads 表")
            rows = con.execute(
                "select id, rollout_path, created_at, updated_at, cwd, title, archived, first_user_message from threads"
            ).fetchall()
            return [dict(r) for r in rows]

    def _read_memory_entries(self, path: Path) -> List[tuple]:
        entries: List[tuple] = []
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                d = _required_json(line)
                ts = None
                mt = d.get("message_summary_time")
                if mt:
                    try:
                        ts = int(datetime.strptime(str(mt)[:19], "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
                    except Exception:
                        ts = None
                if ts is None:
                    dm = re.match(r"(\d{4})(\d{2})(\d{2})", path.parent.name)
                    if dm:
                        try:
                            ts = int(datetime(int(dm.group(1)), int(dm.group(2)), int(dm.group(3))).timestamp() * 1000)
                        except Exception:
                            ts = None
                entries.append((ts or 0, d))
        return entries

    def _digest_groups(self, only_sids: Optional[set] = None, isolate: bool = False) -> Dict[str, dict]:
        groups: Dict[str, dict] = {}
        failed_sids = set()
        for path in self._memory_files():
            m = re.match(r"session_memory_([0-9a-fA-F]+)\.jsonl$", path.name)
            if not m:
                continue
            sid = m.group(1)
            if only_sids is not None and sid not in only_sids:
                continue
            if sid in failed_sids:
                continue
            if isolate:
                entries = self._read_one(self._read_memory_entries, path)
                if entries is None:
                    failed_sids.add(sid)
                    groups.pop(sid, None)
                    continue
            else:
                entries = self._read_memory_entries(path)
            proj_dir = path.parent.parent.name
            proj_path = decode_dir_slug(proj_dir)
            g = groups.setdefault(sid, {
                "files": [], "entries": [], "project_path": proj_path, "project_dir": proj_dir,
            })
            g["files"].append(path)
            g["entries"].extend(entries)
        for g in groups.values():
            g["entries"].sort(key=lambda x: x[0])
        return groups

    def _groups_fp(self) -> Dict[str, str]:
        fps: Dict[str, str] = {}
        for path in self._memory_files():
            m = re.match(r"session_memory_([0-9a-fA-F]+)\.jsonl$", path.name)
            if not m:
                continue
            sid = m.group(1)
            try:
                st = path.stat()
            except FileNotFoundError:
                continue
            st_fp = "%d:%d" % (st.st_size, st.st_mtime_ns)
            size = st.st_size
            prev = fps.get(sid)
            if not prev:
                fps[sid] = "%d|%s" % (size, st_fp)
            else:
                psize, pst = prev.split("|", 1)
                fps[sid] = "%d|%s;%s" % (int(psize) + size, pst, st_fp)
        return fps

    def _rec_digest(self, sid: str, g: dict, fp: str) -> Optional[dict]:
        msgs: List[dict] = []
        for ts, d in g["entries"]:
            intent = str(d.get("intent") or "").strip()
            actions = d.get("actions") if isinstance(d.get("actions"), list) else []
            outcome = str(d.get("outcome") or "").strip()
            learned = d.get("learned") if isinstance(d.get("learned"), list) else []
            lines = []
            if intent:
                lines.append("意图：" + intent)
            if actions:
                lines.append("行动：" + "；".join(str(x) for x in actions))
            if outcome:
                lines.append("结果：" + outcome)
            if learned:
                lines.append("收获：" + "；".join(str(x) for x in learned))
            text = "\n".join(lines).strip()
            if text:
                msgs.append({"role": "digest", "text": text, "ts": ts or None})
        if not msgs:
            raise SourceError("Trae 摘要不完整")
        first_intent = str(g["entries"][0][1].get("intent") or "") if g["entries"] else ""
        created = msgs[0]["ts"]
        updated = msgs[-1]["ts"] or created
        return self._result(
            sid, fp, msgs, title=derive_title(redact(first_intent)) or None,
            project_path=g.get("project_path") or "",
            created_at=created, updated_at=updated, kind="digest",
            source_path=str(g["files"][-1]) if g.get("files") else "",
            meta={"project_dir": g.get("project_dir", ""), "format": "trae-memory-digest"},
        )

    def _rec_cli(self, t: dict) -> Optional[dict]:
        sid = str(t["id"])
        rollout = t.get("rollout_path") or ""
        rp = Path(rollout)
        if rollout and not rp.is_absolute():
            rp = self.trae_home / "cli" / rollout
        fp = "cli:%s:%s" % (t.get("updated_at"), _stat_fp(rp) if rollout else "")
        msgs: List[dict] = []
        title = str(t.get("title") or "")
        if rollout and not rp.is_file():
            raise SourceError("Trae 会话日志不可用")
        if rollout:
            with open(rp, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    d = _required_json(line)
                    typ = d.get("type")
                    ts = ms_from(d.get("timestamp"))
                    if typ == "session_meta":
                        p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
                        title = title or str(p.get("title") or "")
                    elif typ == "response_item":
                        p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
                        if p.get("type") == "message" and p.get("role") in ("user", "assistant"):
                            text = blocks_text(p.get("content"))
                            if text.strip():
                                msgs.append({"role": p["role"], "text": text, "ts": ts})
        if not msgs and t.get("first_user_message"):
            msgs.append({"role": "user", "text": str(t["first_user_message"]), "ts": ms_from(t.get("created_at"))})
        if not msgs and not title:
            raise SourceError("缺少会话数据")
        created = ms_from(t.get("created_at"))
        updated = ms_from(t.get("updated_at")) or created
        return self._result(
            sid, fp, msgs, title=title or None, project_path=t.get("cwd") or "",
            created_at=created, updated_at=updated, archived=bool(t.get("archived")),
            source_path=str(rp) if rollout else "",
            meta={"format": "trae-cli-rollout"},
        )

    def iter_sessions(self, known: Dict[str, dict]) -> Iterator[dict]:
        fps = self._groups_fp()
        changed_sids = {sid for sid, fp in fps.items() if self._known_fp(known, sid) != fp}
        groups: Dict[str, dict] = self._digest_groups(only_sids=changed_sids, isolate=True) if changed_sids else {}
        for sid, fp in fps.items():
            if sid not in changed_sids:
                yield self._minimal(sid, fp)
                continue
            g = groups.get(sid)
            if g:
                rec = self._read_one(self._rec_digest, sid, g, fp)
                if rec:
                    yield rec
        for t in self._thread_rows():
            sid = str(t["id"])
            rollout = t.get("rollout_path") or ""
            rp = Path(rollout)
            if rollout and not rp.is_absolute():
                rp = self.trae_home / "cli" / rollout
            fp = "cli:%s:%s" % (t.get("updated_at"), _stat_fp(rp) if rollout else "")
            if self._known_fp(known, sid) == fp:
                yield self._minimal(sid, fp, str(rp))
                continue
            rec = self._read_one(self._rec_cli, t)
            if rec:
                yield rec

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
        for t in self._thread_rows():
            if str(t["id"]) == session_id:
                rec = self._rec_cli(t)
                if rec:
                    return rec
        groups = self._digest_groups(only_sids={session_id})
        g = groups.get(session_id)
        if not g:
            return None
        # recompute exact fp for this group
        fp = self._groups_fp().get(session_id, "")
        return self._rec_digest(session_id, g, fp)
