"""Shared path, time, model and compression helpers for token-usage."""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Tuple

from techne_sources import (
    _env_path as env_home, _parse_iso, normalize_path as norm_project,
    clean_user_text, is_injected_user_text, redact,
)

_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}")
_SECRET = [
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{10,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]{10,}"),
    re.compile(r"(?i)(?:api[_-]?key|token|secret|password)\s*[:=]\s*\S+"),
]


def techne_home() -> Path:
    v = os.environ.get("TECHNE_HOME")
    return Path(v).expanduser() if v else Path.home() / ".techne"


def usage_home() -> Path:
    v = os.environ.get("TOKEN_USAGE_HOME")
    if v:
        return Path(v).expanduser()
    return techne_home() / "token-usage"


def now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def parse_ts(value) -> Optional[int]:
    """Convert epoch s/ms or ISO-8601 text to epoch milliseconds (UTC)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if num <= 0:
            return None
        return int(num * 1000) if num < 1e11 else int(num)
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return parse_ts(float(text))
    if _ISO.match(text):
        norm = text.replace("Z", "+00:00")
        norm = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", norm)
        return _parse_iso(norm)
    return None


def user_text(content) -> str:
    text = clean_user_text(extract_text(content))
    if is_injected_user_text(text) or text.startswith("Current runtime context."):
        return ""
    return text


def redact_text(text: str, limit: int = 80) -> str:
    out = re.sub(r"\s+", " ", redact(text)).strip()
    for pat in _SECRET:
        out = pat.sub("[redacted]", out)
    return out[:limit]


def split_model(raw: str, provider: str = "") -> Tuple[str, str]:
    """Split a provider prefix from a model id; unknown prefixes are kept."""
    name = (raw or "").strip()
    prov = (provider or "").strip()
    if prov and name.startswith(prov + ":"):
        name = name[len(prov) + 1:]
    elif ":" in name:
        head, tail = name.split(":", 1)
        if head.endswith("-acp") or head in ("antigravity", "codex", "claude"):
            prov = prov or head
            name = tail
    if "/" in name:
        head, tail = name.split("/", 1)
        if head and tail and " " not in head:
            prov = prov or head
            name = tail
    return prov, name.strip()


def extract_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") in ("text", "input_text", "output_text") and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif not item.get("type") and isinstance(item.get("content"), str):
                    parts.append(item["content"])
        return "\n".join(parts)
    if isinstance(content, dict) and content.get("type") in (None, "text", "input_text", "output_text") and isinstance(content.get("text"), str):
        return content["text"]
    return ""


def stat_signature(*paths: Path) -> str:
    parts = []
    for path in paths:
        try:
            st = path.stat()
            parts.append(f"{path.name}:{st.st_size}:{st.st_mtime_ns}")
        except OSError:
            parts.append(f"{path.name}:-")
    return "|".join(parts)


def readonly_uri(path: Path) -> str:
    """SQLite read-only URI with proper percent-encoding (as_uri)."""
    return Path(path).resolve().as_uri() + "?mode=ro"


def sqlite_signature(db: Path) -> str:
    """Signature for a SQLite source; -shm is skipped because every reader touches it."""
    return stat_signature(db, Path(str(db) + "-wal"))
