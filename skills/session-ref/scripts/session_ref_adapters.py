"""Local source registry and public helpers used by the CLI."""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Sequence

from session_ref_common import (
    Adapter, INDEX_TEXT_CAP, SOURCE_LABELS, SourceError, _SqliteSnapshot, _home, _zstd_backend,
    cap_text, clean_user_text, decode_dir_slug, derive_title, fmt_time, ms_from, normalize_path,
    now_ms, project_key, redact,
)
from session_ref_sources.claude import ClaudeCodeAdapter, QoderAdapter
from session_ref_sources.codex import CodexAdapter
from session_ref_sources.workbuddy import WorkBuddyAdapter
from session_ref_sources.kiro import KiroAdapter
from session_ref_sources.grok import GrokAdapter
from session_ref_sources.zcode import ZCodeAdapter
from session_ref_sources.opencode import OpenCodeAdapter
from session_ref_sources.deepseek import DeepSeekHarnessAdapter
from session_ref_sources.trae import TraeAdapter
from session_ref_sources.cursor import CursorAdapter
from session_ref_sources.antigravity import AntigravityAppAdapter, AntigravityCliAdapter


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
