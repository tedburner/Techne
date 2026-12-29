#!/usr/bin/env python3
"""Read-only session adapters for major coding-agent clients.

Every adapter only reads local files owned by the current user. No network,
no writes to source stores. SQLite files that currently have a WAL are copied
to a temporary directory before opening, so live clients are never locked or
mutated.
"""
from __future__ import annotations

import glob
import hashlib
import io
import json
import os
import posixpath
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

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

_SECRET_PATTERNS = [
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{16,}"), r"\1[REDACTED]"),
    (re.compile(r"\b(?:sk|ghp|gho|ghu|ghs|github_pat|xoxb|xoxp|xoxa|AKIA|ASIA)[-_A-Za-z0-9]{12,}\b"), "[REDACTED]"),
    (re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|secret|password|passwd)\s*[:=]\s*['\"]?)([^\s'\",;]{8,})"), r"\1[REDACTED]"),
]


def redact(text: str) -> str:
    if not text:
        return ""
    out = str(text)
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _parse_iso(value: str) -> Optional[int]:
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # fromisoformat supports at most microseconds; trim longer fractions.
    m = re.match(r"^(.*?\.\d{6})\d+(.*)$", s)
    if m:
        s = m.group(1) + m.group(2)
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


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


def normalize_path(raw) -> str:
    if not raw:
        return ""
    s = str(raw).strip()
    if s.startswith("file://"):
        parsed = urllib.parse.urlparse(s)
        s = urllib.parse.unquote(parsed.path or "")
        if re.match(r"^/[A-Za-z]:/", s):
            s = s[1:]
    s = s.replace("\\", "/")
    s = re.sub(r"/+", "/", s)
    m = re.match(r"^([A-Za-z]):/(.*)$", s)
    if m:
        rest = posixpath.normpath(m.group(2)) if m.group(2) else ""
        if rest == ".":
            rest = ""
        return m.group(1).upper() + ":/" + rest
    if s.startswith("/"):
        return posixpath.normpath(s)
    return posixpath.normpath(s) if s else ""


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


def _zstd_backend() -> Optional[str]:
    """Return the available zstd decoder: stdlib (3.14+), zstandard, cli, or None."""
    try:
        from compression import zstd as _stdlib_zstd  # type: ignore  # noqa: F401
        return "stdlib"
    except Exception:
        pass
    try:
        import zstandard as _zstandard  # type: ignore  # noqa: F401
        if hasattr(_zstandard, "ZstdDecompressor"):
            return "zstandard"
    except Exception:
        pass
    if shutil.which("zstd"):
        return "cli"
    return None


def _read_maybe_zstd(path: Path) -> str:
    """Read a plain or .zstd-compressed JSONL file without touching the source."""
    if path.suffix.lower() != ".zstd":
        return path.read_text(encoding="utf-8", errors="replace")
    backend = _zstd_backend()
    if backend == "stdlib":
        from compression import zstd  # type: ignore
        data = zstd.decompress(path.read_bytes())
        return data.decode("utf-8", "replace")
    if backend == "zstandard":
        import zstandard  # type: ignore
        try:
            with open(path, "rb") as fh:
                reader = zstandard.ZstdDecompressor().stream_reader(fh)
                try:
                    data = reader.read()
                finally:
                    reader.close()
        except Exception as exc:
            raise RuntimeError("zstd 解码失败: %s" % exc)
        return data.decode("utf-8", "replace")
    if backend == "cli":
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        try:
            proc = subprocess.run(
                ["zstd", "-dcq", str(path)],
                capture_output=True, timeout=30, **kwargs
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("zstd 解码失败: %s" % exc)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", "replace").strip()[:200]
            raise RuntimeError("zstd 解码失败: %s" % err)
        return proc.stdout.decode("utf-8", "replace")
    raise RuntimeError("缺少 zstd 解码器（需要 Python 3.14+、zstandard 或 zstd 命令）")


def _dsh_injected_user_text(text: str) -> bool:
    head = (text or "").strip()[:400]
    return (
        head.startswith("Current runtime context.")
        or "This snapshot supersedes earlier runtime-context snapshots." in head
    )


_WRAPPER_TAGS = (
    "system-reminder", "environment_context", "user_info", "permissions instructions",
    "user_instructions", "ide_opened_file", "ide_selection", "command-name",
    "command-message", "local-command-stdout", "local-command-caveat", "timestamp",
    "context", "attachment",
)


def clean_user_text(text: str) -> str:
    if not text:
        return ""
    t = str(text)
    for tag in _WRAPPER_TAGS:
        t = re.sub(r"<%s\b[^>]*>.*?</%s>" % (tag, tag), "", t, flags=re.S | re.I)
    m = re.search(r"<user_query>(.*?)</user_query>", t, flags=re.S)
    if m:
        t = m.group(1)
    t = re.sub(r"^\s*<user_query>\s*|\s*</user_query>\s*$", "", t)
    return t.strip()


def is_injected_user_text(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return True
    head = t[:400]
    markers = (
        "# AGENTS.md", "<INSTRUCTIONS>", "<environment_context>", "<user_instructions>",
        "<permissions instructions>", "<user_info>", "You are an AI coding assistant",
        "<system-reminder", "Knowledge cutoff:", "Here is useful information about the environment",
    )
    return any(m in head for m in markers)


def cap_text(text: str, limit: int = INDEX_TEXT_CAP) -> str:
    t = text or ""
    return t if len(t) <= limit else t[:limit] + "\n…[truncated]"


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


def _stat_fp(path: Path) -> str:
    try:
        st = path.stat()
        return "%d:%d" % (st.st_size, st.st_mtime_ns)
    except OSError:
        return ""


def _home() -> Path:
    override = os.environ.get("SESSION_REF_HOME_DIR")
    return Path(override).expanduser() if override else Path.home()


def _env_path(name: str, default: Path) -> Path:
    v = os.environ.get(name)
    return Path(v).expanduser() if v else default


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


class _SqliteSnapshot:
    """Context manager opening a SQLite DB read-only, snapshotting WAL if needed."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._tmpdir: Optional[str] = None
        self._con: Optional[sqlite3.Connection] = None

    def __enter__(self) -> sqlite3.Connection:
        wal = Path(str(self.path) + "-wal")
        shm = Path(str(self.path) + "-shm")
        target = self.path
        if wal.exists() and wal.stat().st_size > 0:
            self._tmpdir = tempfile.mkdtemp(prefix="session-ref-")
            copy = Path(self._tmpdir) / "snapshot.db"
            # Copy WAL/SHM first, then the DB, to avoid torn copies.
            try:
                shutil.copy2(wal, Path(str(copy) + "-wal"))
                if shm.exists():
                    shutil.copy2(shm, Path(str(copy) + "-shm"))
                shutil.copy2(self.path, copy)
            except OSError:
                pass
            target = copy
            con = sqlite3.connect(str(target), timeout=2.0)
        else:
            uri = "file:%s?mode=ro&immutable=1" % urllib.parse.quote(str(self.path).replace("\\", "/"), safe="/:")
            con = sqlite3.connect(uri, uri=True, timeout=2.0)
        con.row_factory = sqlite3.Row
        self._con = con
        return con

    def __exit__(self, exc_type, exc, tb):
        if self._con is not None:
            try:
                self._con.close()
            except Exception:
                pass
            self._con = None
        if self._tmpdir:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = None
        return False


# ---------------------------------------------------------------------------
# base adapter
# ---------------------------------------------------------------------------

class Adapter:
    source = ""
    label = ""

    def __init__(self, home: Optional[Path] = None):
        self.home = Path(home) if home is not None else _home()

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
            "title": title,
            "project_path": normalize_path(kw.pop("project_path", "")),
            "created_at": kw.pop("created_at", None) or (msgs[0]["ts"] if msgs else None),
            "updated_at": kw.pop("updated_at", None) or (msgs[-1]["ts"] if msgs else None),
            "archived": bool(kw.pop("archived", False)),
            "kind": kw.pop("kind", "chat") or "chat",
            "fingerprint": fp,
            "source_path": str(kw.pop("source_path", "") or ""),
            "summary": kw.pop("summary", "") or derive_title(first_user, 180),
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
        out.append({"role": role, "text": cap_text(redact(text)), "ts": m.get("ts")})
    return out


# ---------------------------------------------------------------------------
# Claude Code / Qoder (JSONL, shared shape)
# ---------------------------------------------------------------------------

class _ClaudeStyleJsonlAdapter(Adapter):
    roots: List[Path] = []
    human_origin_required = False

    def _candidate_files(self) -> List[Path]:
        files: List[Path] = []
        for root in self.roots:
            if root.is_dir():
                files.extend(sorted(root.glob("*/*.jsonl")))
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

    def _parse_file(self, path: Path, sid: str) -> dict:
        fp = _stat_fp(path)
        msgs: List[dict] = []
        cwd = ""
        summary_title = ""
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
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
        except OSError:
            return {}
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

    def iter_sessions(self, known: Dict[str, dict]) -> Iterator[dict]:
        seen: Dict[str, Tuple[Path, str]] = {}
        for path in self._candidate_files():
            sid = path.stem
            fp = _stat_fp(path)
            if sid not in seen or seen[sid][1] < fp:
                seen[sid] = (path, fp)
        for sid, (path, fp) in seen.items():
            if self._known_fp(known, sid) == fp:
                yield self._minimal(sid, fp, str(path))
                continue
            rec = self._parse_file(path, sid)
            if rec:
                yield rec

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
        path = None
        if stored and stored.get("source_path"):
            p = Path(stored["source_path"])
            if p.exists():
                path = p
        if path is None:
            for cand in self._candidate_files():
                if cand.stem == session_id:
                    path = cand
                    break
        if path is None:
            return None
        rec = self._parse_file(path, session_id)
        return rec or None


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


# ---------------------------------------------------------------------------
# Codex
# ---------------------------------------------------------------------------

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
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        d = _safe_json(line)
                        if d and d.get("id") and d.get("thread_name"):
                            out[str(d["id"])] = str(d["thread_name"])
            except OSError:
                pass
        self._index_cache = out
        return out

    def _files(self) -> List[Tuple[Path, bool]]:
        out: List[Tuple[Path, bool]] = []
        for sub, archived in (("sessions", False), ("archived_sessions", True)):
            root = self.base / sub
            if root.is_dir():
                out.extend((p, archived) for p in sorted(root.glob("**/*.jsonl")))
        return out

    def probe(self) -> dict:
        files = self._files()
        return {
            "source": self.source, "label": self.label,
            "available": bool(files) or self.base.exists(),
            "paths": [str(self.base)] if self.base.exists() else [],
            "files": len(files), "warnings": [], "notes": "",
        }

    def _sid_from_path(self, path: Path) -> str:
        m = re.search(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$", path.stem)
        return m.group(1) if m else path.stem

    def _parse_file(self, path: Path, archived: bool) -> Optional[dict]:
        fp = _stat_fp(path)
        msgs: List[dict] = []
        sid = ""
        cwd = ""
        created = None
        title = ""
        kind = "chat"
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    d = _safe_json(line)
                    if not d:
                        continue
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
        except OSError:
            return None
        if not sid:
            sid = self._sid_from_path(path)
        idx_title = self._index().get(sid, "")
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
            fp = _stat_fp(path)
            if self._known_fp(known, sid) == fp:
                yield self._minimal(sid, fp, str(path))
                continue
            rec = self._parse_file(path, archived)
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


# ---------------------------------------------------------------------------
# WorkBuddy
# ---------------------------------------------------------------------------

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
        return sorted(self.root.glob("*/*.jsonl"))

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
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    d = _safe_json(line)
                    if not d:
                        continue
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
        except OSError:
            return None
        if not msgs and not title:
            return None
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
            rec = self._parse_file(path, sid)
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


# ---------------------------------------------------------------------------
# Kiro
# ---------------------------------------------------------------------------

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
            try:
                data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                if isinstance(data, list):
                    for row in data:
                        if isinstance(row, dict) and row.get("sessionId"):
                            out[str(row["sessionId"])] = row
            except Exception:
                continue
        return out

    def _meta_fp(self) -> str:
        parts = []
        for d in self.dirs:
            p = d / "sessions.json"
            parts.append(_stat_fp(p) if p.exists() else "")
        return "|".join(parts)

    def _files(self) -> List[Path]:
        out: List[Path] = []
        for d in self.dirs:
            if d.is_dir():
                out.extend(sorted(p for p in d.glob("*.json") if p.name != "sessions.json"))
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

    def _parse_file(self, path: Path, idx: Dict[str, dict], idx_fp: str) -> Optional[dict]:
        fp = _stat_fp(path) + "|" + idx_fp
        sid = path.stem
        info = idx.get(sid, {})
        msgs: List[dict] = []
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            return None
        history = data.get("history") if isinstance(data, dict) else None
        if isinstance(history, list):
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
        idx_fp = self._meta_fp()
        for path in self._files():
            sid = path.stem
            fp = _stat_fp(path) + "|" + idx_fp
            if self._known_fp(known, sid) == fp:
                yield self._minimal(sid, fp, str(path))
                continue
            rec = self._parse_file(path, idx, idx_fp)
            if rec:
                yield rec

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
        idx = self._index()
        idx_fp = self._meta_fp()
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
        return self._parse_file(path, idx, idx_fp) if path else None


# ---------------------------------------------------------------------------
# Grok (agent-host-daemon per-session SQLite)
# ---------------------------------------------------------------------------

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
            try:
                meta = json.loads(mp.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                meta = {}
        fp = "%s|%s" % (_stat_fp(dbp), _stat_fp(mp))
        msgs: List[dict] = []
        try:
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
        except Exception:
            return None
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

    def iter_sessions(self, known: Dict[str, dict]) -> Iterator[dict]:
        for sdir in self._sessions():
            mp = sdir / "meta.json"
            dbp = sdir / "session.sqlite"
            sid = sdir.name
            if mp.exists():
                meta = _safe_json(mp.read_text(encoding="utf-8", errors="replace")) or {}
                sid = str(meta.get("sessionId") or sid)
            fp = "%s|%s" % (_stat_fp(dbp), _stat_fp(mp))
            if self._known_fp(known, sid) == fp:
                yield self._minimal(sid, fp, str(sdir))
                continue
            rec = self._parse_dir(sdir)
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


# ---------------------------------------------------------------------------
# ZCode (opencode-like SQLite: session/message/part)
# ---------------------------------------------------------------------------

class ZCodeAdapter(Adapter):
    source = "zcode"
    label = SOURCE_LABELS["zcode"]

    def __init__(self, home: Optional[Path] = None):
        super().__init__(home)
        env_home = os.environ.get("ZCODE_HOME")
        self.base = Path(env_home).expanduser() if env_home else self.home / ".zcode"
        self.db_path = self.base / "cli" / "db" / "db.sqlite"

    def probe(self) -> dict:
        return {
            "source": self.source, "label": self.label,
            "available": self.db_path.exists(),
            "paths": [str(self.db_path)] if self.db_path.exists() else [],
            "files": 1 if self.db_path.exists() else 0, "warnings": [], "notes": "",
        }

    def _rows(self) -> List[sqlite3.Row]:
        if not self.db_path.exists():
            return []
        try:
            with _SqliteSnapshot(self.db_path) as con:
                return con.execute(
                    """
                    select s.id, s.project_id, s.parent_id, s.directory, s.title,
                           s.time_created, s.time_updated, s.time_archived, s.time_deleted,
                           s.task_type,
                           (select count(*) from message m where m.session_id = s.id) as msg_count,
                           (select max(m.time_updated) from message m where m.session_id = s.id) as max_msg
                    from session s
                    """
                ).fetchall()
        except Exception:
            return []

    def _parse_messages(self, con: sqlite3.Connection, sid: str) -> List[dict]:
        rows = con.execute(
            """
            select m.id, m.time_created, m.data as mdata, p.data as pdata
            from message m left join part p on p.message_id = m.id
            where m.session_id = ?
            order by m.sequence, m.time_created, p.sequence
            """,
            (sid,),
        ).fetchall()
        grouped: List[Tuple[str, int, str, List[str]]] = []
        index: Dict[str, int] = {}
        for r in rows:
            mid = r["id"]
            md = _safe_json(r["mdata"]) or {}
            role = md.get("role")
            if role not in ("user", "assistant"):
                continue
            pd = _safe_json(r["pdata"]) if r["pdata"] else None
            ptext = ""
            if pd and pd.get("type") == "text" and isinstance(pd.get("text"), str):
                ptext = pd["text"]
            if mid not in index:
                index[mid] = len(grouped)
                grouped.append((role, ms_from(r["time_created"]), "", []))
            role0, ts0, _, parts = grouped[index[mid]]
            if ptext:
                parts.append(ptext)
        msgs = []
        for role, ts, _, parts in grouped:
            text = "\n".join(parts).strip()
            if text:
                msgs.append({"role": role, "text": text, "ts": ts})
        return msgs

    def _rec_from_row(self, row: sqlite3.Row) -> Optional[dict]:
        if row["time_deleted"]:
            return None
        sid = row["id"]
        fp = "%s:%s:%s" % (row["time_updated"], row["msg_count"], row["max_msg"] or 0)
        try:
            with _SqliteSnapshot(self.db_path) as con:
                msgs = self._parse_messages(con, sid)
        except Exception:
            msgs = []
        kind = "subagent" if (row["parent_id"] or row["task_type"] == "subagent_child") else "chat"
        return self._result(
            sid, fp, msgs, title=row["title"] or None, project_path=row["directory"] or "",
            created_at=ms_from(row["time_created"]), updated_at=ms_from(row["time_updated"]),
            archived=bool(row["time_archived"]), kind=kind,
            source_path=str(self.db_path),
            meta={"project_id": row["project_id"], "parent_id": row["parent_id"]},
        )

    def iter_sessions(self, known: Dict[str, dict]) -> Iterator[dict]:
        # open once to compute per-session fingerprints
        if not self.db_path.exists():
            return
        try:
            with _SqliteSnapshot(self.db_path) as con:
                rows = con.execute(
                    """
                    select s.id, s.project_id, s.parent_id, s.directory, s.title,
                           s.time_created, s.time_updated, s.time_archived, s.time_deleted,
                           s.task_type,
                           (select count(*) from message m where m.session_id = s.id) as msg_count,
                           (select max(m.time_updated) from message m where m.session_id = s.id) as max_msg
                    from session s
                    """
                ).fetchall()
        except Exception:
            return
        changed: List[sqlite3.Row] = []
        for row in rows:
            if row["time_deleted"]:
                continue
            sid = row["id"]
            fp = "%s:%s:%s" % (row["time_updated"], row["msg_count"], row["max_msg"] or 0)
            if self._known_fp(known, sid) == fp:
                yield self._minimal(sid, fp, str(self.db_path))
            else:
                changed.append(row)
        if not changed:
            return
        # parse all changed sessions with one connection
        try:
            with _SqliteSnapshot(self.db_path) as con:
                for row in changed:
                    sid = row["id"]
                    fp = "%s:%s:%s" % (row["time_updated"], row["msg_count"], row["max_msg"] or 0)
                    msgs = self._parse_messages(con, sid)
                    kind = "subagent" if (row["parent_id"] or row["task_type"] == "subagent_child") else "chat"
                    yield self._result(
                        sid, fp, msgs, title=row["title"] or None, project_path=row["directory"] or "",
                        created_at=ms_from(row["time_created"]), updated_at=ms_from(row["time_updated"]),
                        archived=bool(row["time_archived"]), kind=kind,
                        source_path=str(self.db_path),
                        meta={"project_id": row["project_id"], "parent_id": row["parent_id"]},
                    )
        except Exception:
            return

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
        if not self.db_path.exists():
            return None
        try:
            with _SqliteSnapshot(self.db_path) as con:
                row = con.execute("select * from session where id = ?", (session_id,)).fetchone()
                if not row:
                    return None
                msgs = self._parse_messages(con, session_id)
                agg = con.execute(
                    "select count(*) as n, max(time_updated) as mx from message where session_id = ?",
                    (session_id,),
                ).fetchone()
        except Exception:
            return None
        if row["time_deleted"]:
            return None
        fp = "%s:%s:%s" % (row["time_updated"], agg["n"] if agg else 0, (agg["mx"] if agg else None) or 0)
        kind = "subagent" if (row["parent_id"] or row["task_type"] == "subagent_child") else "chat"
        return self._result(
            session_id, fp, msgs, title=row["title"] or None, project_path=row["directory"] or "",
            created_at=ms_from(row["time_created"]), updated_at=ms_from(row["time_updated"]),
            archived=bool(row["time_archived"]), kind=kind,
            source_path=str(self.db_path),
            meta={"project_id": row["project_id"], "parent_id": row["parent_id"]},
        )


# ---------------------------------------------------------------------------
# OpenCode (SQLite: session_v2/message/part, legacy session/message/part)
# ---------------------------------------------------------------------------

class OpenCodeAdapter(Adapter):
    source = "opencode"
    label = SOURCE_LABELS["opencode"]

    def __init__(self, home: Optional[Path] = None):
        super().__init__(home)
        env_home = os.environ.get("OPENCODE_HOME")
        if env_home:
            self.base = Path(env_home).expanduser()
        else:
            xdg = os.environ.get("XDG_DATA_HOME")
            self.base = (Path(xdg).expanduser() if xdg else self.home / ".local" / "share") / "opencode"
        self.db_path = self.base / "opencode.db"

    def probe(self) -> dict:
        return {
            "source": self.source, "label": self.label,
            "available": self.db_path.exists(),
            "paths": [str(self.db_path)] if self.db_path.exists() else [],
            "files": 1 if self.db_path.exists() else 0, "warnings": [], "notes": "",
        }

    @staticmethod
    def _tables(con: sqlite3.Connection) -> set:
        return {r[0] for r in con.execute("select name from sqlite_master where type='table'")}

    @staticmethod
    def _columns(con: sqlite3.Connection, table: str) -> set:
        return {r[1] for r in con.execute("pragma table_info(%s)" % table)}

    def _session_items(self, con: sqlite3.Connection) -> List[dict]:
        tables = self._tables(con)
        items: List[dict] = []
        seen_ids = set()
        if "session_v2" in tables and "session_message" in tables:
            cols = self._columns(con, "session_v2")
            arch = "s.time_archived" if "time_archived" in cols else "NULL"
            sql = """
                select s.id, s.project_id, s.parent_id, s.directory, s.title,
                       s.time_created, s.time_updated, %s as time_archived,
                       (select count(*) from session_message m
                         where m.session_id = s.id and m.type in ('user', 'assistant')) as msg_count,
                       (select max(m.time_updated) from session_message m where m.session_id = s.id) as max_msg
                from session_v2 s
            """ % arch
            for r in con.execute(sql):
                d = dict(r)
                d.setdefault("time_deleted", None)
                d.setdefault("task_type", None)
                fp = "v2:%s:%s:%s" % (d["time_updated"], d["msg_count"], d["max_msg"] or 0)
                items.append({"schema": "v2", "row": d, "fp": fp, "parts": "session_part" in tables})
                seen_ids.add(d["id"])
        if "session" in tables and "message" in tables and "part" in tables:
            cols = self._columns(con, "session")
            deleted = "s.time_deleted" if "time_deleted" in cols else "NULL"
            task = "s.task_type" if "task_type" in cols else "NULL"
            arch = "s.time_archived" if "time_archived" in cols else "NULL"
            sql = """
                select s.id, s.project_id, s.parent_id, s.directory, s.title,
                       s.time_created, s.time_updated, %s as time_archived,
                       %s as time_deleted, %s as task_type,
                       (select count(*) from message m where m.session_id = s.id) as msg_count,
                       (select max(m.time_updated) from message m where m.session_id = s.id) as max_msg
                from session s
            """ % (arch, deleted, task)
            for r in con.execute(sql):
                d = dict(r)
                if d["id"] in seen_ids or d.get("time_deleted"):
                    continue
                fp = "v1:%s:%s:%s" % (d["time_updated"], d["msg_count"], d["max_msg"] or 0)
                items.append({"schema": "v1", "row": d, "fp": fp})
        return items

    def _parse_v2_messages(self, con: sqlite3.Connection, sid: str, has_parts: bool) -> List[dict]:
        rows = con.execute(
            """
            select id, type, time_created, data
            from session_message
            where session_id = ? and type in ('user', 'assistant')
            order by seq, time_created
            """,
            (sid,),
        ).fetchall()
        part_texts: Dict[str, List[str]] = {}
        if has_parts:
            for pr in con.execute(
                "select message_id, data from session_part where session_id = ? and type = 'text' order by message_id, ordinal",
                (sid,),
            ):
                pd = _safe_json(pr["data"]) or {}
                txt = pd.get("text")
                if isinstance(txt, str) and txt.strip():
                    part_texts.setdefault(pr["message_id"], []).append(txt)
        msgs: List[dict] = []
        for r in rows:
            d = _safe_json(r["data"]) or {}
            role = r["type"]
            if role == "user":
                raw = d.get("text")
                text = raw if isinstance(raw, str) and raw.strip() else blocks_text(d.get("content"))
                out = [text] if text.strip() else []
            else:
                chunks = list(_content_texts(d.get("content")))
                chunks.extend(part_texts.get(r["id"], []))
                seen = set()
                out = []
                for t in chunks:
                    s = t.strip()
                    if s and s not in seen:
                        seen.add(s)
                        out.append(t)
            text = "\n".join(out).strip()
            if text:
                msgs.append({"role": role, "text": text, "ts": ms_from(r["time_created"])})
        return msgs

    def _parse_v1_messages(self, con: sqlite3.Connection, sid: str) -> List[dict]:
        rows = con.execute(
            """
            select m.id, m.time_created, m.data as mdata, p.data as pdata
            from message m left join part p on p.message_id = m.id
            where m.session_id = ?
            order by m.time_created, p.time_created
            """,
            (sid,),
        ).fetchall()
        grouped: List[List] = []
        index: Dict[str, int] = {}
        for r in rows:
            md = _safe_json(r["mdata"]) or {}
            role = md.get("role")
            if role not in ("user", "assistant"):
                continue
            mid = r["id"]
            if mid not in index:
                index[mid] = len(grouped)
                grouped.append([role, ms_from(r["time_created"]), []])
            pd = _safe_json(r["pdata"]) if r["pdata"] else None
            if pd and pd.get("type") == "text" and isinstance(pd.get("text"), str) and pd["text"].strip():
                grouped[index[mid]][2].append(pd["text"])
        msgs: List[dict] = []
        for role, ts, parts in grouped:
            text = "\n".join(parts).strip()
            if text:
                msgs.append({"role": role, "text": text, "ts": ts})
        return msgs

    def _parse_item(self, con: sqlite3.Connection, item: dict) -> dict:
        row = item["row"]
        if item["schema"] == "v2":
            msgs = self._parse_v2_messages(con, row["id"], bool(item.get("parts")))
        else:
            msgs = self._parse_v1_messages(con, row["id"])
        kind = "subagent" if (row.get("parent_id") or row.get("task_type") == "subagent_child") else "chat"
        return self._result(
            row["id"], item["fp"], msgs, title=row["title"] or None,
            project_path=row["directory"] or "",
            created_at=ms_from(row["time_created"]), updated_at=ms_from(row["time_updated"]),
            archived=bool(row.get("time_archived")), kind=kind,
            source_path=str(self.db_path),
            meta={"project_id": row["project_id"], "parent_id": row["parent_id"], "schema": item["schema"]},
        )

    def iter_sessions(self, known: Dict[str, dict]) -> Iterator[dict]:
        if not self.db_path.exists():
            return
        with _SqliteSnapshot(self.db_path) as con:
            items = self._session_items(con)
            for item in items:
                sid = item["row"]["id"]
                fp = item["fp"]
                if self._known_fp(known, sid) == fp:
                    yield self._minimal(sid, fp, str(self.db_path))
                else:
                    yield self._parse_item(con, item)

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
        if not self.db_path.exists():
            return None
        try:
            with _SqliteSnapshot(self.db_path) as con:
                for item in self._session_items(con):
                    if item["row"]["id"] == session_id:
                        return self._parse_item(con, item)
        except Exception:
            return None
        return None


# ---------------------------------------------------------------------------
# DeepSeek Harness (event log JSONL, optionally zstd-compressed)
# ---------------------------------------------------------------------------

class DeepSeekHarnessAdapter(Adapter):
    source = "deepseek-harness"
    label = SOURCE_LABELS["deepseek-harness"]

    def __init__(self, home: Optional[Path] = None):
        super().__init__(home)
        env_home = os.environ.get("DSH_HOME")
        self.base = Path(env_home).expanduser() if env_home else self.home / ".dsh"
        self.root = self.base / "sessions"

    def _files(self) -> List[Path]:
        if not self.root.is_dir():
            return []
        chosen: Dict[str, Tuple[Path, int]] = {}
        for pat in ("**/session.v*.jsonl.zstd", "**/session.v*.jsonl"):
            for p in self.root.glob(pat):
                if not p.is_file():
                    continue
                try:
                    mt = p.stat().st_mtime_ns
                except OSError:
                    continue
                key = str(p.parent)
                prev = chosen.get(key)
                if prev is None or mt > prev[1]:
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
        fp = _stat_fp(path)
        try:
            raw = _read_maybe_zstd(path)
        except OSError:
            return None
        header: dict = {}
        title = ""
        msgs: List[dict] = []
        last_ts: Optional[int] = None
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            d = _safe_json(line)
            if not d:
                continue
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
        for path in self._files():
            sid = path.parent.name or path.stem
            fp = _stat_fp(path)
            if self._known_fp(known, sid) == fp:
                yield self._minimal(sid, fp, str(path))
                continue
            rec = self._parse_file(path)
            if rec:
                yield rec

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
        files = self._files()
        cand: Optional[Path] = None
        if stored and stored.get("source_path"):
            p = Path(stored["source_path"])
            if p.exists():
                cand = p
        if cand is None:
            for p in files:
                if p.parent.name == session_id:
                    cand = p
                    break
        if cand is None:
            for p in files:
                rec = self._parse_file(p)
                if rec and rec["session_id"] == session_id:
                    return rec
            return None
        return self._parse_file(cand)


# ---------------------------------------------------------------------------
# Trae (CLI threads + IDE memory digest)
# ---------------------------------------------------------------------------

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
        threads = self._thread_rows()
        return {
            "source": self.source, "label": self.label,
            "available": bool(files or threads) or any(p.exists() for p in self.memory_roots) or self.state_db.exists(),
            "paths": [str(p) for p in self.memory_roots if p.exists()] + ([str(self.state_db)] if self.state_db.exists() else []),
            "files": len(files) + len(threads),
            "warnings": self._warnings(),
            "notes": "IDE 摘要 + CLI 会话" if files else "CLI 会话",
        }

    def _memory_files(self) -> List[Path]:
        out: List[Path] = []
        for root in self.memory_roots:
            if root.is_dir():
                out.extend(sorted(root.glob("*/*/session_memory_*.jsonl")))
        return out

    def _thread_rows(self) -> List[dict]:
        if not self.state_db.exists():
            return []
        try:
            with _SqliteSnapshot(self.state_db) as con:
                tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
                if "threads" not in tables:
                    return []
                rows = con.execute(
                    "select id, rollout_path, created_at, updated_at, cwd, title, archived, first_user_message from threads"
                ).fetchall()
                return [dict(r) for r in rows]
        except Exception:
            return []

    def _digest_groups(self) -> Dict[str, dict]:
        groups: Dict[str, dict] = {}
        for path in self._memory_files():
            m = re.match(r"session_memory_([0-9a-fA-F]+)\.jsonl$", path.name)
            if not m:
                continue
            sid = m.group(1)
            # project dir is the ancestor two levels up: <projects>/<slug>/<date>/file
            proj_dir = path.parent.parent.name
            proj_path = decode_dir_slug(proj_dir)
            g = groups.setdefault(sid, {
                "files": [], "entries": [], "project_path": proj_path, "project_dir": proj_dir,
            })
            g["files"].append(path)
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if not line.strip():
                            continue
                        d = _safe_json(line)
                        if not d:
                            continue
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
                        g["entries"].append((ts or 0, d))
            except OSError:
                continue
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
            st = _stat_fp(path)
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            prev = fps.get(sid)
            if not prev:
                fps[sid] = "%d|%s" % (size, st)
            else:
                psize, pst = prev.split("|", 1)
                fps[sid] = "%d|%s;%s" % (int(psize) + size, pst, st)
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
            return None
        first_intent = str(g["entries"][0][1].get("intent") or "") if g["entries"] else ""
        created = msgs[0]["ts"]
        updated = msgs[-1]["ts"] or created
        return self._result(
            sid, fp, msgs, title=derive_title(first_intent) or None,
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
        if rollout and rp.exists():
            try:
                with open(rp, "r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        d = _safe_json(line)
                        if not d:
                            continue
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
            except OSError:
                pass
        if not msgs and t.get("first_user_message"):
            msgs.append({"role": "user", "text": str(t["first_user_message"]), "ts": ms_from(t.get("created_at"))})
        if not msgs and not title:
            return None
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
        groups: Optional[Dict[str, dict]] = None
        for sid, fp in fps.items():
            if self._known_fp(known, sid) == fp:
                yield self._minimal(sid, fp)
                continue
            if groups is None:
                groups = self._digest_groups()
            g = groups.get(sid)
            if g:
                rec = self._rec_digest(sid, g, fp)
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
            rec = self._rec_cli(t)
            if rec:
                yield rec

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
        for t in self._thread_rows():
            if str(t["id"]) == session_id:
                rec = self._rec_cli(t)
                if rec:
                    return rec
        groups = self._digest_groups()
        g = groups.get(session_id)
        if not g:
            return None
        # recompute exact fp for this group
        fp = self._groups_fp().get(session_id, "")
        return self._rec_digest(session_id, g, fp)


# ---------------------------------------------------------------------------
# Cursor (agent-transcripts jsonl)
# ---------------------------------------------------------------------------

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
            for p in sorted(self.root.glob("*/agent-transcripts/*/*.jsonl")):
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
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    d = _safe_json(line)
                    if not d:
                        continue
                    role = d.get("role")
                    if role not in ("user", "assistant"):
                        continue
                    msg = d.get("message") if isinstance(d.get("message"), dict) else {}
                    text = blocks_text(msg.get("content"))
                    if text.strip():
                        msgs.append({"role": role, "text": text, "ts": None})
        except OSError:
            return None
        if not msgs:
            return None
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
            rec = self._parse_file(path, proj)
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


# ---------------------------------------------------------------------------
# Antigravity App / CLI (summaries FTS + per-conversation SQLite protobuf)
# ---------------------------------------------------------------------------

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
        available = self.summary_db.exists() or self.conv_dir.is_dir()
        return {
            "source": self.source, "label": self.label,
            "available": available,
            "paths": [str(self.base)] if self.base.exists() else [],
            "files": len(list(self.conv_dir.glob("*.db"))) if self.conv_dir.is_dir() else 0,
            "warnings": [],
            "notes": "",
        }

    def _archived_map(self, con: sqlite3.Connection) -> Dict[str, bool]:
        out: Dict[str, bool] = {}
        try:
            for r in con.execute("select conversation_id, max(archived) from conversations_fts group by conversation_id"):
                cid = str(r[0])
                v = r[1]
                out[cid] = bool(int(v)) if str(v).isdigit() else bool(v)
        except Exception:
            pass
        return out

    def _summaries(self) -> List[dict]:
        if not self.summary_db.exists():
            return []
        out: List[dict] = []
        try:
            with _SqliteSnapshot(self.summary_db) as con:
                arch = self._archived_map(con)
                rows = con.execute(
                    """
                    select conversation_id, title, preview, step_count, last_modified_time,
                           workspace_uris, status, project_id, parent_conversation_id,
                           nesting_depth, last_user_input_time
                    from conversation_summaries
                    """
                ).fetchall()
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
                fp = "%s:%s:%s" % (r["step_count"], r["last_modified_time"], _stat_fp(conv_db) if conv_db.exists() else "")
                out.append({
                    "sid": sid, "title": (r["title"] or "").strip(), "preview": (r["preview"] or "").strip(),
                    "step_count": r["step_count"], "updated": ms_from(r["last_modified_time"]),
                    "created": ms_from(r["last_user_input_time"]) or ms_from(r["last_modified_time"]),
                    "project_path": ws or (str(r["project_id"] or "") if r["project_id"] else ""),
                    "project_id": r["project_id"], "parent_id": r["parent_conversation_id"],
                    "nesting_depth": r["nesting_depth"], "archived": arch.get(sid, False),
                    "fp": fp, "conv_db": conv_db,
                    "kind": "subagent" if (r["parent_conversation_id"] or (r["nesting_depth"] or 0) > 0) else "chat",
                })
        except Exception:
            return out
        return out

    def _fts_bodies(self, sid: str) -> Tuple[str, str, Optional[int]]:
        if not self.summary_db.exists():
            return "", "", None
        try:
            with _SqliteSnapshot(self.summary_db) as con:
                rows = con.execute(
                    "select user_body, agent_body from conversations_fts where conversation_id = ? order by chunk_index",
                    (sid,),
                ).fetchall()
            users = []
            agents = []
            for r in rows:
                if r["user_body"]:
                    users.append(str(r["user_body"]))
                if r["agent_body"]:
                    agents.append(str(r["agent_body"]))
            return "\n".join(users), "\n".join(agents), len(rows)
        except Exception:
            return "", "", None

    def _step_messages(self, conv_db: Path) -> List[dict]:
        if not conv_db.exists():
            return []
        msgs: List[dict] = []
        try:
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
        except Exception:
            return msgs
        return msgs

    def _build_rec(self, s: dict, bodies: Optional[Tuple[str, str]] = None) -> dict:
        sid = s["sid"]
        msgs: List[dict] = []
        if bodies is None:
            bodies = self._fts_bodies(sid)[:2]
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
        summary = derive_title(agent_body or user_body or s["preview"], 240)
        if not msgs and s["preview"]:
            msgs = [{"role": "digest", "text": s["preview"], "ts": None}]
        return self._result(
            sid, s["fp"], msgs, title=s["title"] or None,
            project_path=s["project_path"], created_at=s["created"], updated_at=s["updated"],
            archived=s["archived"], kind=s["kind"],
            source_path=str(s["conv_db"]) if s["conv_db"].exists() else str(self.summary_db),
            summary=summary,
            meta={"project_id": s["project_id"], "parent_id": s["parent_id"], "step_count": s["step_count"]},
        )

    def iter_sessions(self, known: Dict[str, dict]) -> Iterator[dict]:
        for s in self._summaries():
            if self._known_fp(known, s["sid"]) == s["fp"]:
                yield self._minimal(s["sid"], s["fp"], str(s["conv_db"]))
                continue
            yield self._build_rec(s)

    def load(self, session_id: str, stored: Optional[dict] = None) -> Optional[dict]:
        for s in self._summaries():
            if s["sid"] == session_id:
                return self._build_rec(s)
        return None


class AntigravityAppAdapter(_AntigravityAdapter):
    source = "antigravity-app"
    label = SOURCE_LABELS["antigravity-app"]
    subdir = "antigravity"


class AntigravityCliAdapter(_AntigravityAdapter):
    source = "antigravity-cli"
    label = SOURCE_LABELS["antigravity-cli"]
    subdir = "antigravity-cli"


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------

def build_adapters(home: Optional[Path] = None, only: Optional[Sequence[str]] = None) -> List[Adapter]:
    classes = [
        AntigravityAppAdapter, AntigravityCliAdapter, ClaudeCodeAdapter, CodexAdapter,
        QoderAdapter, WorkBuddyAdapter, KiroAdapter, GrokAdapter, ZCodeAdapter,
        OpenCodeAdapter, DeepSeekHarnessAdapter, TraeAdapter, CursorAdapter,
    ]
    wanted = set(only) if only else None
    out: List[Adapter] = []
    for cls in classes:
        if wanted is not None and cls.source not in wanted:
            continue
        out.append(cls(home))
    return out


def adapter_for(source: str, home: Optional[Path] = None) -> Optional[Adapter]:
    for a in build_adapters(home=home, only=[source]):
        return a
    return None
