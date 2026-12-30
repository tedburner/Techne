"""Client locations and edits to shared configuration. No client writes here."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/session-ref/scripts"))
import session_ref_install as hooks  # noqa: E402

CLIENTS = hooks.CLIENTS


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def encode(data):
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def canonical(data):
    return digest(json.dumps(data, sort_keys=True, ensure_ascii=False).encode())


class Harness:
    def __init__(self, name):
        self.name = name
        self.hook = hooks._config_path(name).absolute()
        self.config = self.hook.parent
        self.roots = [root.absolute() for root in hooks._skill_roots(name)]
        self.skills = self.roots[0]
        self.rules = self.config / ("AGENTS.md" if name == "codex" else "rules")

    def info(self):
        commands = {"claude": ("claude",), "codex": ("codex",), "antigravity": ("agy", "antigravity")}
        command = next((p for c in commands[self.name] if (p := shutil.which(c))), None)
        detected = bool(command or self.config.is_dir())
        return dict(client=self.name, detected=detected, command=command,
                    skills=str(self.skills), rules=str(self.rules), hooks=str(self.hook))

    def rule_path(self, name):
        return self.rules if self.name == "codex" else self.rules / (name + ".md")


def block_markers(name):
    return (f"<!-- my-skills:rule:{name}:start -->".encode(),
            f"<!-- my-skills:rule:{name}:end -->".encode())


def edit_block(data, name, source, record, *, previous_name=None):
    """Track only a single rule block, preserving unrelated bytes and line endings."""
    text = data or b""
    start, end = block_markers(name)
    if (not record or previous_name) and (start in text or end in text):
        raise ValueError(f"已有未托管规则 {name}")
    if record:
        current = previous_name or name
        left, right = block_markers(current)
        if text.count(left) != 1 or text.count(right) != 1:
            raise ValueError(f"规则标记缺失或重复 {current}")
        i, j = text.index(left), text.index(right) + len(right)
        if i >= j or digest(text[i:j]) != record["hash"]:
            raise ValueError(f"规则已修改 {current}")
        if source is None:
            prefix = record.get("prefix", "").encode()
            if text[j:].startswith(b"\r\n"):
                j += 2
            elif text[j:].startswith(b"\n"):
                j += 1
            if prefix and text[:i].endswith(prefix) and j == len(text):
                i -= len(prefix)
            return text[:i] + text[j:], None
    nl = b"\r\n" if b"\r\n" in text else b"\n"
    block = nl.join([start, source.replace(b"\r\n", b"\n").rstrip(b"\n").replace(b"\n", nl), end])
    if record:
        return text[:i] + block + text[j:], dict(record, hash=digest(block))
    prefix = nl if text and not text.endswith(b"\n") else b""
    return text + prefix + block + nl, dict(hash=digest(block), prefix=prefix.decode())


def edit_hooks(client, data, script, record):
    """Compare just our handlers. Never take ownership of pre-existing handlers."""
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("配置中存在重复 JSON 键，未写入")
        return obj

    root = json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique) if data and data.strip() else {}
    if not isinstance(root, dict):
        raise ValueError("Hook 配置顶层应为对象")
    agy = client.name == "antigravity"
    group = hooks.HOOK_GROUP_NAME if agy else "hooks"
    settings = root.get(group, {})
    if not isinstance(settings, dict):
        raise ValueError("Hook 分组应为对象")
    events = hooks._client_events(client.name, script or Path("session_ref.py"))
    merge = hooks._merge_antigravity if agy else hooks._merge_matcher_hooks

    def owned(config):
        selected = {}
        for event in events:
            entries = config.get(event, [])
            if not isinstance(entries, list):
                raise ValueError(f"{event} 应为数组")
            for entry in entries:
                if agy:
                    found = hooks._is_ours_handler(entry)
                else:
                    handlers = entry.get("hooks") if isinstance(entry, dict) else None
                    found = isinstance(handlers, list) and any(map(hooks._is_ours_handler, handlers))
                if found:
                    selected.setdefault(event, []).append(entry)
        return selected

    current = owned(settings)
    if record:
        if canonical(current) != record["hash"] or (agy and settings.get("enabled") is not True):
            raise ValueError("已托管 Hook 被修改或移除")
    elif current or (agy and group in root):
        raise ValueError("已有未托管的 Session Ref Hook 配置")
    # Build the exact event shape from session-ref, without rewriting other handlers.
    expected = merge({}, events, False)[group]
    if script is not None and current == owned(expected):
        return data, record
    for event in events:
        entries = [e for e in settings.get(event, []) if e not in current.get(event, [])]
        if script is not None:
            entries.extend(expected[event])
        if entries:
            settings[event] = entries
        else:
            settings.pop(event, None)
    if agy:
        if script is not None:
            settings["enabled"] = True
        elif len(settings) == 1:
            settings.pop("enabled", None)
    if settings:
        root[group] = settings
    else:
        root.pop(group, None)
    if script is None:
        return encode(root), None
    return encode(root), dict(hash=canonical(owned(settings)), script=str(script))
