"""Adapter registry for token-usage."""
from __future__ import annotations

from .alma import AlmaAdapter
from .antigravity import AntigravityAdapter
from .claude_like import ClaudeLikeAdapter
from .codex import CodexAdapter
from .deepseek import DeepSeekAdapter
from .opencode import OpenCodeAdapter
from .workbuddy import WorkBuddyAdapter
from .zcode import ZCodeAdapter

# Bridge providers recorded by a host client that proxy another local client.
BRIDGE_UPSTREAM = {
    "antigravity-acp": ("antigravity-cli", "antigravity-app"),
}


def adapters():
    return [
        ClaudeLikeAdapter(),
        CodexAdapter(),
        AntigravityAdapter(),
        WorkBuddyAdapter(),
        OpenCodeAdapter(),
        ZCodeAdapter(),
        DeepSeekAdapter(),
        AlmaAdapter(),
    ]


def all_clients():
    out = []
    for adapter in adapters():
        out.extend(adapter.clients)
    return out
