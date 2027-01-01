"""Shared adapter contract, content handling and read-only snapshots."""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple


from techne_sources import (
    _env_path, _parse_iso, _read_maybe_zstd, _zstd_backend, _SqliteSnapshot, _stat_fp, clean_user_text,
    is_injected_user_text, normalize_path, redact,
)

INDEX_TEXT_CAP = 4000

SOURCE_LABELS = {
    "antigravity-app": "Antigravity 桌面端",
    "antigravity-cli": "Antigravity CLI",
    "claude-code": "Claude Code",
    "codex": "Codex",
    "qoder": "Qoder",
    "workbuddy": "WorkBuddy",
    "kiro": "Kiro",
    "grok": "Grok",
    "zcode": "ZCode",
    "trae": "Trae",
    "cursor": "Cursor",
    "opencode": "OpenCode",
    "deepseek-harness": "DeepSeek Harness",
}

# ---------------------------------------------------------------------------
# generic helpers
# ---------------------------------------------------------------------------

def now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def ms_from(value) -> Optional[int]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        n = int(value)
        if n <= 0:
            return None
        if n > 10 ** 14:  # microseconds
            return n // 1000
        if n > 10 ** 11:  # milliseconds
            return n
        if n > 10 ** 8:  # seconds
            return n * 1000
        return None
    s = str(value).strip()
    if re.fullmatch(r"\d+", s):
        return ms_from(int(s))
    dt = _parse_iso(s)
    if dt is not None:
        return dt
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"):
        try:
            d = datetime.strptime(s[:19], fmt)
            return int(d.replace(tzinfo=timezone.utc).timestamp() * 1000)
        except Exception:
            continue
    return None


def fmt_time(ms: Optional[int]) -> str:
    if not ms:
        return ""
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def project_key(raw) -> str:
    p = normalize_path(raw)
    if not p:
        return ""
    if p == ".":
        return ""
    return p.lower()


def decode_dir_slug(slug: str) -> str:
    """Best-effort decode of VS Code-style workspace folder names."""
    if not slug:
        return ""
    # Trae: "-f-Project-person-kapibala--p2-ecb2..."
    base = re.split(r"--p\d+-", slug)[0] if "--p" in slug else slug
    if base.startswith("-"):
        parts = [p for p in base.lstrip("-").split("-") if p]
        if not parts:
            return ""
        if len(parts[0]) == 1 and parts[0].isalpha():
            return normalize_path(parts[0].upper() + ":/" + "/".join(parts[1:]))
        if parts[0] in ("Users", "home"):
            return normalize_path("/" + "/".join(parts))
        return normalize_path("/" + "/".join(parts))
    parts = [p for p in base.split("-") if p]
    if len(parts) >= 2 and len(parts[0]) == 1 and parts[0].isalpha():
        return normalize_path(parts[0].upper() + ":/" + "/".join(parts[1:]))
    return base


def derive_title(text: str, limit: int = 48) -> str:
    t = re.sub(r"\s+", " ", (text or "")).strip()
    if not t:
        return ""
    if len(t) > limit:
        return t[:limit].rstrip() + "…"
    return t


def blocks_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if content.get("type") in ("text", "input_text", "output_text") and isinstance(content.get("text"), str):
            return content["text"]
        if isinstance(content.get("content"), (str, list)):
            return blocks_text(content.get("content"))
        return ""
    if isinstance(content, list):
        parts: List[str] = []
        for b in content:
            if isinstance(b, str):
                parts.append(b)
            elif isinstance(b, dict):
                t = b.get("type")
                if t in ("text", "input_text", "output_text", None) and isinstance(b.get("text"), str):
                    parts.append(b["text"])
                elif t == "tool_result":
                    # tool output is noise for conversation recall
                    continue
        return "\n".join(p for p in parts if p)
    return ""


def _content_texts(content) -> List[str]:
    """Collect non-empty text blocks from a message content value."""
    if isinstance(content, str):
        return [content] if content.strip() else []
    if isinstance(content, dict):
        if content.get("type") in ("text", "input_text", "output_text", None) and isinstance(content.get("text"), str):
            return [content["text"]] if content["text"].strip() else []
        if isinstance(content.get("content"), (str, list)):
            return _content_texts(content.get("content"))
        return []
    if isinstance(content, list):
        out: List[str] = []
        for b in content:
            if isinstance(b, str) and b.strip():
                out.append(b)
            elif isinstance(b, dict) and b.get("type") in ("text", "input_text", "output_text", None):
                t = b.get("text")
                if isinstance(t, str) and t.strip():
                    out.append(t)
        return out
    return []


def _dsh_injected_user_text(text: str) -> bool:
    head = (text or "").strip()[:400]
    return (
        head.startswith("Current runtime context.")
        or "This snapshot supersedes earlier runtime-context snapshots." in head
    )


def cap_text(text: str, limit: int = INDEX_TEXT_CAP) -> str:
    t = text or ""
    marker = "\n…[truncated]"
    return t if len(t) <= limit else t[:max(0, limit - len(marker))] + marker[:limit]


def _safe_json(text) -> Optional[dict]:
    if isinstance(text, (bytes, bytearray)):
        try:
            text = text.decode("utf-8", "replace")
        except Exception:
            return None
    if not isinstance(text, str):
        return None
    try:
        v = json.loads(text)
        return v if isinstance(v, dict) else None
    except Exception:
        return None


def _home() -> Path:
    override = os.environ.get("SESSION_REF_HOME_DIR")
    return Path(override).expanduser() if override else Path.home()


def _app_data_dirs(app_name: str, home: Path) -> List[Path]:
    dirs: List[Path] = []
    if os.name == "nt":
        for env in ("APPDATA", "LOCALAPPDATA"):
            base = os.environ.get(env)
            if base:
                dirs.append(Path(base) / app_name)
    elif sys.platform == "darwin":
        dirs.append(home / "Library" / "Application Support" / app_name)
    else:
        dirs.append(home / ".config" / app_name)
    return dirs


# ---------------------------------------------------------------------------
# base adapter
# ---------------------------------------------------------------------------

class SourceError(ValueError):
    """An existing source could not be decoded. Never evidence of deletion."""


def _required_json(raw):
    data = _safe_json(raw)
    if data is None:
        raise SourceError("会话记录不完整或格式不兼容")
    return data


def _fingerprint(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def _scan_files(root: Path, pattern: str):
    """Patterns here use either fixed directory levels or a recursive prefix."""
    parts = pattern.split("/")
    def walk(directory, level):
        part = parts[level]
        with os.scandir(directory) as entries:
            for entry in entries:
                if part == "**":
                    if entry.is_dir(follow_symlinks=False):
                        yield from walk(entry.path, level)
                    elif fnmatch.fnmatch(entry.name, parts[-1]) and entry.is_file():
                        yield Path(entry.path)
                elif fnmatch.fnmatch(entry.name, part):
                    if level == len(parts) - 1 and entry.is_file():
                        yield Path(entry.path)
                    elif level < len(parts) - 1 and entry.is_dir():
                        yield from walk(entry.path, level + 1)
    yield from walk(root, 0)


class Adapter:
    source = ""
    label = ""

    def __init__(self, home: Optional[Path] = None):
        self.home = Path(home) if home is not None else _home()
        self.errors: List[str] = []
        self.snapshot = ""  # optional last successful shared-database version
        self.empty_ids = set()
        self.empty_paths = set()

    def _empty(self, sid, path):
        """File exists but has no usable records. Do not infer deletion."""
        self.empty_ids.add(sid)
        self.empty_paths.add(Path(path))
        return None

    def is_empty(self, stored):
        path = stored.get("source_path")
        return stored["session_id"] in self.empty_ids or bool(path and Path(path) in self.empty_paths)

    def missing_warning(self, stored):
        return ""

    def probe_safe(self):
        try:
            return self.probe()
        except Exception as exc:
            return {"source": self.source, "label": self.label, "available": False,
                    "warnings": [redact("来源不可用: %s" % exc)]}

    def _read_one(self, parse, *args):
        """Keep scanning independent files, but suppress deletion on partial scans."""
        try:
            return parse(*args)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            identifier = args[0] if isinstance(args[0], Path) else "会话"
            self.errors.append(redact("读取失败 %s: %s" % (identifier, exc)))
            return None

    # -- to implement in subclasses
    def probe(self) -> dict:
        raise NotImplementedError

    def iter_sessions(self, known: Dict[str, dict]) -> Iterator[dict]:
        raise NotImplementedError

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
        raise NotImplementedError

    # -- helpers
    def _known_fp(self, known: Dict[str, dict], sid: str) -> Optional[str]:
        row = known.get("%s:%s" % (self.source, sid))
        return row.get("fingerprint") if row else None

    def _minimal(self, sid: str, fp: str, path: str = "") -> dict:
        return {
            "source": self.source,
            "session_id": sid,
            "fingerprint": fp,
            "source_path": path,
            "unchanged": True,
        }

    def _result(self, sid: str, fp: str, msgs: List[dict], **kw) -> dict:
        msgs = _normalize_messages(msgs)
        first_user = next((m["text"] for m in msgs if m["role"] == "user" and m["text"].strip()), "")
        title = kw.pop("title", None) or derive_title(first_user) or sid
        rec = {
            "source": self.source,
            "session_id": sid,
            "title": redact(title),
            "project_path": normalize_path(kw.pop("project_path", "")),
            "created_at": kw.pop("created_at", None) or (msgs[0]["ts"] if msgs else None),
            "updated_at": kw.pop("updated_at", None) or (msgs[-1]["ts"] if msgs else None),
            "archived": bool(kw.pop("archived", False)),
            "kind": kw.pop("kind", "chat") or "chat",
            "fingerprint": fp,
            "source_path": str(kw.pop("source_path", "") or ""),
            "summary": redact(kw.pop("summary", "")) or derive_title(first_user, 180),
            "messages": msgs,
            "meta": kw.pop("meta", {}) or {},
        }
        return rec


def _normalize_messages(msgs: List[dict]) -> List[dict]:
    out: List[dict] = []
    prev_key: Optional[Tuple[str, str]] = None
    for m in msgs:
        role = m.get("role") or "user"
        text = (m.get("text") or "").strip()
        if not text:
            continue
        if role == "user":
            text = clean_user_text(text)
            if not text or is_injected_user_text(text):
                continue
        key = (role, text)
        if key == prev_key:
            continue
        prev_key = key
        out.append({"role": role, "text": redact(text), "ts": m.get("ts")})
    return out
