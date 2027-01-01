"""DeepSeek Harness session logs (plain or zstd-compressed JSONL)."""
from __future__ import annotations

import json
from pathlib import Path

from usage_common import env_home, norm_project, user_text, parse_ts, redact_text, split_model, stat_signature
from techne_sources import _read_maybe_zstd
from .base import Parsed, Unit, conversation_row, make_call


class DeepSeekAdapter:
    clients = ("deepseek-harness",)

    def _root(self) -> Path:
        return env_home("DSH_HOME", Path.home() / ".dsh")

    def available(self, client: str) -> bool:
        return self._root().is_dir()

    def discover(self, client: str):
        base = self._root() / "sessions"
        if not base.is_dir():
            return []
        units = []
        for path in sorted(base.rglob("session.v*.jsonl*")):
            if path.suffix not in (".jsonl", ".zstd") and not path.name.endswith(".jsonl.zstd"):
                continue
            if not (path.name.endswith(".jsonl") or path.name.endswith(".jsonl.zstd")):
                continue
            units.append(Unit(client, path, stat_signature(path), "binary"))
        return units

    def _lines(self, path: Path):
        if path.suffix == ".zstd":
            return _read_maybe_zstd(path).splitlines()
        return path.read_bytes().decode("utf-8", "replace").splitlines()

    def parse(self, client: str, unit: Unit) -> Parsed:
        session_id = ""
        role = "main"
        model = ""
        provider = ""
        project = ""
        title = ""
        calls = []
        for line in self._lines(unit.path):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except (ValueError, TypeError) as exc:
                raise ValueError("invalid session JSON") from exc
            if not isinstance(obj, dict):
                continue
            typ = obj.get("type")
            data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
            if typ == "session":
                project = norm_project(obj.get("cwd") or data.get("cwd") or "")
                session_id = str(obj.get("id") or data.get("id") or "")
                role = "subagent" if obj.get("delegationDepth") else "main"
            elif typ == "session/title" and data.get("title"):
                title = redact_text(data["title"])
            elif typ == "request/header":
                header = data.get("header") if isinstance(data.get("header"), dict) else {}
                config = header.get("config") if isinstance(header.get("config"), dict) else {}
                raw_model = str(config.get("model") or "")
                raw_provider = str(config.get("provider") or "")
                provider, model = split_model(raw_model, raw_provider)
            elif typ == "user/message" and not title:
                msg = data.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                if content is None:
                    content = data.get("content") if isinstance(data.get("content"), (str, list)) else data.get("text")
                text = user_text(content)
                if text.strip():
                    title = redact_text(text, 80)
            elif typ == "assistant/message":
                usage = data.get("usage")
                if not isinstance(usage, dict):
                    continue
                msg = data.get("message") if isinstance(data.get("message"), dict) else {}
                call_id = msg.get("id") or "seq-%s" % obj.get("seq", len(calls))
                conv = session_id or unit.path.parent.name
                inp = int(usage.get("inputTokens") or 0)
                cr = int(usage.get("cacheReadTokens") or 0)
                cw = int(usage.get("cacheWriteTokens") or 0)
                out = int(usage.get("outputTokens") or 0)
                reasoning = int(usage.get("reasoningTokens") or usage.get("thinkingTokens") or 0)
                ts = parse_ts(obj.get("time") or data.get("time") or data.get("timestamp"))
                row = make_call(
                    client, conv, str(call_id), ts,
                    model=model, provider=provider, project=project, role=role,
                    input_uncached=inp, cache_read=cr, cache_write=cw, output=out,
                    reasoning=reasoning, source_file=unit.source_file, raw=usage,
                )
                if row:
                    calls.append(row)
        if not calls:
            return Parsed()
        conv = calls[0]["conversation_id"]
        return Parsed(calls=calls, conversations=[conversation_row(client, conv, title, project, calls)])
