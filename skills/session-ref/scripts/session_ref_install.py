"""Safe installation and removal of per-client lifecycle hooks."""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import session_ref as sr
import session_ref_adapters as ad


CLIENTS = ("claude", "codex", "antigravity")
HOOK_GROUP_NAME = "session-ref"


def _script_path() -> Path:
    # Keep the path as invoked (do not resolve symlinks): when a client loads
    # the skill through ~/.claude/skills/session-ref -> <repo>/..., the hook
    # should keep using that stable client-side entry path.
    return Path(os.path.abspath(sr.__file__))


def _env_dir(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser() if value else default


def _skill_roots(client: str) -> List[Path]:
    """Client skill directories in priority order.

    Claude Code only scans ~/.claude/skills (not .agents). Codex and
    Antigravity share ~/.agents/skills; Antigravity prefers
    ~/.gemini/config/skills when the same skill exists in both.
    """
    home = ad._home()
    roots: List[Path] = []
    if client == "claude":
        roots.append(_env_dir("CLAUDE_CONFIG_DIR", home / ".claude") / "skills")
    elif client == "codex":
        roots.append(home / ".agents" / "skills")
        roots.append(_env_dir("CODEX_HOME", home / ".codex") / "skills")
    else:
        gemini = _env_dir("GEMINI_HOME", home / ".gemini")
        roots.append(_env_dir("ANTIGRAVITY_CONFIG_DIR", gemini / "config") / "skills")
        roots.append(home / ".agents" / "skills")
    seen = set()
    unique: List[Path] = []
    for root in roots:
        key = str(root)
        if key not in seen:
            seen.add(key)
            unique.append(root)
    return unique


def installed_script_path(client: str) -> Optional[Path]:
    """Return the session-ref script inside this client's skill directory."""
    for root in _skill_roots(client):
        candidate = root / "session-ref" / "scripts" / "session_ref.py"
        if candidate.is_file():
            return candidate
    return None


def resolve_script_path(client: str) -> Tuple[Path, str]:
    """Pick the per-client installed copy; fall back to the running script."""
    installed = installed_script_path(client)
    if installed is not None:
        return installed, "installed"
    return _script_path(), "current"


def build_command(client: str, event: str, script: Optional[Path] = None) -> str:
    py = sys.executable or "python3"
    path = script or _script_path()
    return '"%s" -X utf8 -B "%s" hook --client %s --event %s' % (py, path.as_posix(), client, event)


def _is_ours_handler(handler) -> bool:
    if not isinstance(handler, dict):
        return False
    cmd = str(handler.get("command") or "")
    return bool(re.search(r"session_ref\.py[\"']?\s+hook\b", cmd))


def _config_path(client: str) -> Path:
    home = ad._home()
    if client == "claude":
        base = os.environ.get("CLAUDE_CONFIG_DIR") or str(home / ".claude")
        return Path(base).expanduser() / "settings.json"
    if client == "codex":
        base = os.environ.get("CODEX_HOME") or str(home / ".codex")
        return Path(base).expanduser() / "hooks.json"
    base = os.environ.get("ANTIGRAVITY_CONFIG_DIR") or str(_env_dir("GEMINI_HOME", home / ".gemini") / "config")
    return Path(base).expanduser() / "hooks.json"


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except Exception as exc:
        raise ValueError("%s 不是合法 JSON（%s），为避免破坏现有配置未做修改。" % (path, exc))
    if not isinstance(data, dict):
        raise ValueError("%s 顶层不是 JSON 对象，未做修改。" % path)
    return data


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".session-ref.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _merge_matcher_hooks(root: dict, events: Dict[str, str], uninstall: bool) -> dict:
    """Merge Claude/Codex style hooks.<event>[{matcher?, hooks:[...]}]."""
    hooks = root.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("hooks 应为对象，已保留原配置")
    for event, cmd in events.items():
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise ValueError("%s 应为数组，已保留原配置" % event)
        kept = []
        for g in groups:
            if not isinstance(g, dict) or not isinstance(g.get("hooks"), list):
                kept.append(g)
                continue
            handlers = [h for h in g["hooks"] if not _is_ours_handler(h)]
            if handlers:
                g2 = dict(g)
                g2["hooks"] = handlers
                kept.append(g2)
        if not uninstall:
            kept.append({"hooks": [{"type": "command", "command": cmd, "timeout": 30}]})
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    if hooks:
        root["hooks"] = hooks
    else:
        root.pop("hooks", None)
    return root


def _merge_antigravity(root: dict, events: Dict[str, str], uninstall: bool) -> dict:
    """Merge Antigravity named-group hooks.json (flat arrays for non-tool events)."""
    if not isinstance(root.get(HOOK_GROUP_NAME, {}), dict):
        raise ValueError("session-ref 应为对象，已保留原配置")
    if uninstall:
        grp = root.get(HOOK_GROUP_NAME)
        if isinstance(grp, dict):
            for event in list(events):
                arr = grp.get(event)
                if isinstance(arr, list):
                    keep = [h for h in arr if not _is_ours_handler(h)]
                    if keep:
                        grp[event] = keep
                    else:
                        grp.pop(event, None)
            if not (set(grp) - {"enabled"}):
                root.pop(HOOK_GROUP_NAME, None)
        return root
    root.setdefault(HOOK_GROUP_NAME, {})["enabled"] = True
    grp = root[HOOK_GROUP_NAME]
    grp.setdefault("enabled", True)
    for event, cmd in events.items():
        arr = grp.get(event, [])
        if not isinstance(arr, list):
            raise ValueError("%s 应为数组，已保留原配置" % event)
        arr = [h for h in arr if not _is_ours_handler(h)]
        arr.append({"type": "command", "command": cmd, "timeout": 30})
        grp[event] = arr
    return root


def _client_events(client: str, script: Path) -> Dict[str, str]:
    if client == "antigravity":
        return {
            "SessionStart": build_command(client, "SessionStart", script),
            "PreInvocation": build_command(client, "PreInvocation", script),
        }
    return {
        "SessionStart": build_command(client, "SessionStart", script),
        "UserPromptSubmit": build_command(client, "UserPromptSubmit", script),
    }


_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|[_-])(?:token|secret|password|passwd|api[_-]?key|auth|authorization|credential|cookie)(?:$|[_-])"
)


def _mask_preview(value):
    """Mask secrets from an existing client config before printing dry-run."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if isinstance(key, str) and _SENSITIVE_KEY_RE.search(key):
                out[key] = "[REDACTED]" if item not in (None, "") else item
            else:
                out[key] = _mask_preview(item)
        return out
    if isinstance(value, list):
        return [_mask_preview(item) for item in value]
    return ad.redact(value) if isinstance(value, str) else value


def install_hooks(args) -> int:
    targets = list(CLIENTS) if args.client == "all" else [args.client]
    uninstall = bool(getattr(args, "uninstall", False))
    dry = bool(getattr(args, "dry_run", False))
    rc = 0
    for client in targets:
        path = _config_path(client)
        script, origin = resolve_script_path(client)
        try:
            root = _load_json(path)
            events = _client_events(client, script)
            if client in ("claude", "codex"):
                _merge_matcher_hooks(root, events, uninstall)
            else:
                _merge_antigravity(root, events, uninstall)
        except ValueError as exc:
            print("[%s] %s" % (client, exc), file=sys.stderr)
            rc = 1
            continue
        if origin == "installed":
            print("[%s] Hook 脚本（已安装技能）：%s" % (client, script))
        else:
            print("[%s] 未在客户端 skills 目录找到 session-ref，回退当前脚本：%s" % (client, script))
            print("      请先把 skills/session-ref 安装到该客户端 skills 目录；否则移动仓库后 Hook 会失效。")
        action = "卸载" if uninstall else "安装"
        if dry:
            print("[%s] dry-run %s → %s" % (client, action, path))
            print("      （dry-run 仅预览，已有配置中的 token/key/secret 字段已打码）")
            print(json.dumps(_mask_preview(root), ensure_ascii=False, indent=2))
            continue
        _write_json(path, root)
        names = "、".join(events.keys())
        print("[%s] 已%s Hook（%s）→ %s" % (client, action, names, path))
        if client == "codex" and not uninstall:
            print("      首次使用请在 Codex 中输入 /hooks 审核并信任该 Hook（未信任前不会执行）。")
        if client == "antigravity" and not uninstall:
            print("      Antigravity 全局 Hook 位于 ~/.gemini/config/hooks.json；如仅需单工作区生效，"
                  "可把同一组配置放入 <workspace>/.agents/hooks.json。")
    return rc
