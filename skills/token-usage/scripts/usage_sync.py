"""Incremental synchronisation from client logs into the SQLite ledger."""
from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
from typing import List, Optional

from usage_common import now_ms
from usage_skills import finish_call
from usage_pricing import load_pricing
from usage_sources import BRIDGE_UPSTREAM, adapters

PARSER_VERSION = 7


def _result_hash(parsed):
    # Ignore ingestion timestamps and suppression, which is computed across clients.
    digest = hashlib.sha256()
    for row in sorted(parsed.calls, key=lambda r: (r["conversation_id"], r["call_id"])) + sorted(
            parsed.conversations, key=lambda r: r["conversation_id"]):
        stable = {k: v for k, v in row.items() if k not in ("synced_at", "suppressed")}
        digest.update(json.dumps(stable, sort_keys=True).encode())
    return digest.hexdigest()


def run_sync(store, *, full: bool = False, clients: Optional[List[str]] = None, lock=None) -> dict:
    """Commit sources, signatures, bridge suppression and metadata together."""
    if not hasattr(store, "source_adapters"):
        store.source_adapters = adapters()
    with store.sync_transaction() as writer:
        stats = _scan(writer, full, clients)
        # Do not change the visible generation halfway through an HTTP report.
        with lock if lock is not None else nullcontext():
            writer.con.commit()
    return stats


def _scan(store, full, clients):
    if isinstance(clients, str):
        clients = [c.strip() for c in clients.split(",") if c.strip()]
    wanted = set(clients) if clients else None
    pricing = None
    stats = {
        "clients": {},
        "files_scanned": 0,
        "files_updated": 0,
        "calls_written": 0,
        "files_removed": 0,
        "bridge_suppressed": 0,
        "changed": False,
        "errors": [],
    }
    changed = False
    for adapter in store.source_adapters:
        for client in adapter.clients:
            if wanted and client not in wanted:
                continue
            client_stat = {"files": 0, "updated": 0, "calls": 0, "available": False}
            stats["clients"][client] = client_stat
            try:
                if not adapter.available(client):
                    continue
                client_stat["available"] = True
                units = adapter.discover(client)
            except Exception as exc:  # keep other clients working
                stats["errors"].append("%s: discover: %s" % (client, type(exc).__name__))
                continue
            previous = store.file_signatures(client)
            seen = set()
            for unit in units:
                seen.add(unit.source_file)
                client_stat["files"] += 1
                stats["files_scanned"] += 1
                signature = "p%d:%s" % (PARSER_VERSION, unit.signature)
                old_sig, _, old_hash = previous.get(unit.source_file, "").rpartition("|result=")
                if not full and old_sig == signature:
                    continue
                try:
                    if unit.path.stat().st_size == 0:
                        if unit.source_file not in previous:
                            continue
                        raise ValueError("empty source, retrying later")
                    parsed = adapter.parse(client, unit)
                except Exception as exc:
                    stats["errors"].append("%s: %s: %s" % (client, "file#%d" % client_stat["files"], type(exc).__name__))
                    continue
                for call in parsed.calls:
                    finish_call(call)
                    if pricing is None:
                        pricing = load_pricing()
                    call["cost_est"] = pricing.estimate(
                        call.get("model", ""), call.get("input_uncached", 0),
                        call.get("cache_read", 0), call.get("cache_write", 0), call.get("output", 0),
                        write_ttl=call.pop("_write_ttl", None),
                    )
                digest = _result_hash(parsed)
                signature += "|result=" + digest
                same = not full and digest == old_hash
                if same:
                    store.update_signature(client, unit.source_file, signature)
                    written = 0
                else:
                    written = store.replace_source(
                        client, unit.source_file, signature, parsed.calls, parsed.conversations
                    )
                stats["files_updated"] += 1
                stats["calls_written"] += written
                client_stat["updated"] += 1
                client_stat["calls"] += written
                if not same and (written or old_hash or unit.source_file in previous):
                    changed = True
            # An incomplete directory walk must never prove a deletion.
            for path in previous.keys() - seen:
                try:
                    Path(path).stat()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    stats["errors"].append("%s: %s" % (client, type(exc).__name__))
                seen.add(path)
            removed = store.prune_missing(client, seen, force=client_stat["updated"] > 0)
            if removed:
                stats["files_removed"] += removed
                changed = True
    stats["changed"] = changed
    if changed or not store.get_meta("last_sync"):
        # Nothing changed on a poll: leave suppression and meta untouched.
        if changed:
            stats["bridge_suppressed"] = store.apply_bridge_suppression(BRIDGE_UPSTREAM)
        store.set_meta("last_sync", str(now_ms()))
        store.set_meta("last_sync_json", json.dumps(stats, ensure_ascii=False))
    return stats
