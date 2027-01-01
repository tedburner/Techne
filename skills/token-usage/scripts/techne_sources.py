# Generated from session-ref/scripts/techne_sources.py by build_metadata.py.
"""Local client metadata and read-only database helpers shared by both skills."""
from __future__ import annotations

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
from typing import Optional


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


def _stat_fp(path: Path) -> str:
    try:
        st = path.stat()
        return "%d:%d" % (st.st_size, st.st_mtime_ns)
    except FileNotFoundError:
        return ""


def _env_path(name: str, default: Path) -> Path:
    v = os.environ.get(name)
    return Path(v).expanduser() if v else default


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
