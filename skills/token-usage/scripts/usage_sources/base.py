"""Common adapter protocol and call normalization."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from usage_common import now_ms


@dataclass
class Unit:
    client: str
    path: Path
    signature: str
    kind: str = "jsonl"
    hint: Dict[str, Any] = field(default_factory=dict)

    @property
    def source_file(self) -> str:
        return str(self.path)


@dataclass
class Parsed:
    calls: List[dict] = field(default_factory=list)
    conversations: List[dict] = field(default_factory=list)


USAGE_FIELDS = {
    "input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens",
    "cache_read_input_tokens", "cache_creation_input_tokens", "reasoning_output_tokens",
    "total_tokens", "inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens",
    "totalTokens", "input", "output", "reasoning", "cache_read_tokens",
}


def make_call(client: str, conversation_id: str, call_id: str, ts: Optional[int], *,
              model: str = "", provider: str = "", project: str = "", role: str = "main",
              input_uncached: int = 0, cache_read: int = 0, cache_write: int = 0,
              output: int = 0, reasoning: int = 0, cost: Optional[float] = None,
              currency: str = "", cost_est: Optional[float] = None,
              bridge: str = "", ts_end: Optional[int] = None,
              source_file: str = "", raw: Any = None) -> Optional[dict]:
    """Build a ledger row; total is always derived from the normalized parts."""
    if ts is None or ts <= 0 or not call_id or not conversation_id:
        return None
    parts = {
        "input_uncached": max(0, int(input_uncached or 0)),
        "cache_read": max(0, int(cache_read or 0)),
        "cache_write": max(0, int(cache_write or 0)),
        "output": max(0, int(output or 0)),
    }
    total = parts["input_uncached"] + parts["cache_read"] + parts["cache_write"] + parts["output"]
    if total <= 0:
        return None
    # Only persist bounded numeric counters. Never serialize client payloads.
    counters = {k: v for k, v in raw.items() if k in USAGE_FIELDS and type(v) is int
                and 0 <= v < 2**63} if isinstance(raw, dict) else {}
    raw_json = json.dumps(counters or parts, separators=(",", ":"))
    if len(raw_json) > 600:
        raw_json = json.dumps(parts, separators=(",", ":"))
    return {
        "client": client,
        "conversation_id": str(conversation_id),
        "call_id": str(call_id),
        "ts": int(ts),
        "ts_end": int(ts_end) if ts_end else None,
        "model": (model or "").strip()[:120],
        "provider": (provider or "").strip()[:80],
        "project_path": project or "",
        "agent_role": role or "main",
        "input_uncached": parts["input_uncached"],
        "cache_read": parts["cache_read"],
        "cache_write": parts["cache_write"],
        "output": parts["output"],
        "reasoning": max(0, int(reasoning or 0)),
        "total": total,
        "cost_reported": float(cost) if isinstance(cost, (int, float)) and cost >= 0 else None,
        "cost_currency": currency or "",
        "cost_est": cost_est,
        "bridge": bridge or "",
        "suppressed": 0,
        "source_file": source_file,
        "raw_json": raw_json,
        "synced_at": now_ms(),
    }


def conversation_row(client: str, conversation_id: str, title: str = "", project_path: str = "",
                     calls: List[dict] = None) -> dict:
    calls = calls or []
    timestamps = [c["ts"] for c in calls if c.get("ts")]
    return {
        "conversation_id": str(conversation_id),
        "title": title or "",
        "project_path": project_path or "",
        "created_at": min(timestamps) if timestamps else None,
        "updated_at": max(timestamps) if timestamps else None,
    }
