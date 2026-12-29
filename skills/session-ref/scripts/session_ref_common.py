"""Shared adapter contract, content handling and read-only snapshots."""
from __future__ import annotations

import fnmatch
import hashlib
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
from typing import Dict, Iterator, List, Optional, Tuple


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
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)"), "[REDACTED]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]{16,}"), r"\1[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"), "[REDACTED]"),
    (re.compile(r"\b(?:sk|ghp|gho|ghu|ghs|github_pat|xoxb|xoxp|xoxa|AKIA|ASIA|AIza)[-_A-Za-z0-9]{12,}\b"), "[REDACTED]"),
    # Only a bare token count may be numeric. Passwords, PINs and access tokens
    # can be short numbers. Preserve explicit empty/boolean configuration values.
    (re.compile(
        r"""(?i)((?:api[_-]?key|(?:access|refresh|auth)[_-]?token|secret|password|passwd|(?:\b|_)pin)"""
        r"""["']?\s*[:=]\s*"""
        r"""|token["']?\s*[:=]\s*(?!\d{1,5}(?:[\s'",;}\]]|$)))"""
        r"""(?!(?:true|false|null|none|nil|undefined)(?:[\s'",;}\]]|$))"""
        r"""(?:\[REDACTED\]|"[^"]*"|'[^']*'|[^\s'",;}\]]+)"""
    ), r"\1[REDACTED]"),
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


def _stat_fp(path: Path) -> str:
    try:
        st = path.stat()
        return "%d:%d" % (st.st_size, st.st_mtime_ns)
    except FileNotFoundError:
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
        try:
            has_wal = wal.stat().st_size > 0
        except FileNotFoundError:
            has_wal = False
        if has_wal:
            self._tmpdir = tempfile.mkdtemp(prefix="session-ref-")
            copy = Path(self._tmpdir) / "snapshot.db"
            # Let SQLite rebuild the shared-memory index on the private copy.
            try:
                before = (_stat_fp(self.path), _stat_fp(wal))
                shutil.copy2(self.path, copy)
                shutil.copy2(wal, Path(str(copy) + "-wal"))
                if before != (_stat_fp(self.path), _stat_fp(wal)):
                    raise OSError("复制期间 WAL 或主库发生变化")
                con = sqlite3.connect(str(copy), timeout=2.0)
            except Exception:
                self.__exit__(*sys.exc_info())
                raise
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
