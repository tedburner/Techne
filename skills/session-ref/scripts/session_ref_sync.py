"""Incremental synchronization, locking and live reads."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional, Sequence
import session_ref_adapters as ad
from session_ref_search import clean_title, _fold, parse_ref
from session_ref_store import Store, ref_home


DEFAULT_SYNC_TTL = 300
DEFAULT_HOOK_SYNC_TTL = 60
# Background full rebuild cadence; never blocks client startup or prompts.
FULL_SYNC_TTL = 86400
FULL_RETRY_TTL = 900
BACKGROUND_ENV = "SESSION_REF_BACKGROUND"


def run_sync(store: Store, home: Optional[Path] = None, only: Optional[Sequence[str]] = None,
             full: bool = False, quiet: bool = False, retry_failed: bool = False) -> List[dict]:
    # Explicit full scans always visit all requested sources. Only a scheduled
    # retry within the same daily cycle may skip already successful sources.
    pending = _retry_sources(store) if retry_failed and full and not only else []
    adapters = ad.build_adapters(home=home, only=pending or only)
    existing = store.rows_by_key()
    known = {} if full else existing
    first_scan = not store.get_meta("last_full_attempt") and not store.get_meta("last_full_sync")
    full_cycle = not only and (full or first_scan)
    if full_cycle:
        now = str(ad.now_ms())
        if not pending:
            store.set_meta("full_cycle_start", now)
        store.set_meta("last_full_attempt", now)
    results: List[dict] = []
    failures = []
    for adapter in adapters:
        probe = adapter.probe_safe()
        if not probe["available"] and (probe.get("warnings") or adapter.source in pending
                                       or any(row["source"] == adapter.source for row in existing.values())):
            failures.append(adapter.source)
        res = {
            "source": adapter.source, "label": adapter.label,
            "available": bool(probe.get("available")),
            "paths": probe.get("paths", []), "new": 0, "updated": 0,
            "unchanged": 0, "deleted": 0, "warnings": list(probe.get("warnings", [])),
        }
        if not res["available"]:
            results.append(res)
            continue
        adapter.snapshot = store.get_meta("snapshot:" + adapter.source)
        seen = set()
        touched: List[dict] = []
        try:
            for rec in adapter.iter_sessions(known):
                key = "%s:%s" % (rec["source"], rec["session_id"])
                seen.add(key)
                if rec.get("unchanged"):
                    touched.append(rec)
                    res["unchanged"] += 1
                    continue
                existed = key in existing
                if existed and existing[key]["message_count"] and not rec["messages"]:
                    res["warnings"].append("会话正文暂为空，保留索引: " + ad.redact(key))
                    continue
                store.upsert(rec, commit=False)
                if existed and existing[key]["fingerprint"] == rec["fingerprint"]:
                    res["unchanged"] += 1
                elif existed:
                    res["updated"] += 1
                else:
                    res["new"] += 1
            # One transaction per source instead of one commit per session.
            store.touch_many(touched, commit=False)
            for key, old in existing.items():
                if old["source"] == adapter.source and key not in seen:
                    if adapter.is_empty(old):
                        seen.add(key)
                        res["warnings"].append("会话文件暂为空，保留索引: " + ad.redact(key))
                        continue
                    reason = adapter.missing_warning(old)
                    if reason:
                        adapter.errors.append(reason)
                        break
            if adapter.errors:
                failures.append(adapter.source)
                res["warnings"].extend(adapter.errors)
            else:
                res["deleted"] = store.mark_missing(adapter.source, seen)
                if adapter.snapshot:
                    store.set_meta("snapshot:" + adapter.source, adapter.snapshot)
                store.set_meta("last_sync:" + adapter.source, str(ad.now_ms()))
            store.con.commit()
        except Exception as exc:  # keep other sources working
            try:
                store.con.rollback()
            except Exception:
                pass
            failures.append(adapter.source)
            res.update(new=0, updated=0, unchanged=0, deleted=0)
            res["warnings"].append(ad.redact("扫描失败: %s: %s" % (type(exc).__name__, exc)))
        if res["warnings"] or store.get_meta("warning:" + adapter.source):
            store.set_meta("warning:" + adapter.source, json.dumps(res["warnings"][:10], ensure_ascii=False))
        results.append(res)
    if not only:
        now = str(ad.now_ms())
        if not pending:
            store.set_meta("last_sync", now)
        if full_cycle:
            if failures:
                store.set_meta("full_retry_sources", json.dumps(failures))
            else:
                store.set_meta("last_full_sync", now)
                store.set_meta("full_retry_sources", "[]")
    return results


def sync_age_seconds(store: Store, sources=None) -> float:
    if sources:
        return max(_age(store.get_meta("last_sync:" + src)) for src in sources)
    return _age(store.get_meta("last_sync"))


def _age(last) -> float:
    try:
        return (ad.now_ms() - int(last)) / 1000.0 if last else 1e12
    except ValueError:
        return 1e12


def _retry_sources(store):
    if _age(store.get_meta("full_cycle_start")) >= FULL_SYNC_TTL:
        return []
    return json.loads(store.get_meta("full_retry_sources", "[]"))


def full_sync_due(store: Store, ttl: Optional[int] = None) -> bool:
    if _retry_sources(store):
        return _age(store.get_meta("last_full_attempt")) >= FULL_RETRY_TTL
    return _age(store.get_meta("last_full_sync")) > (FULL_SYNC_TTL if ttl is None else ttl)


class SyncLock:
    """Cross-process advisory lock for `<index-home>/sync.lock`."""

    def __init__(self, path: Path):
        self.path = path
        self._fh = None

    def acquire(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(self.path, "a+b")
        except OSError:
            return False
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                fh.close()
            except OSError:
                pass
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        fh = self._fh
        if fh is None:
            return
        self._fh = None
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            fh.close()
        except OSError:
            pass


def acquire_sync_lock(home: Optional[Path] = None, wait: float = 0.0) -> Optional[SyncLock]:
    path = (Path(home) if home else ref_home()) / "sync.lock"
    deadline = time.monotonic() + max(0.0, float(wait))
    while True:
        lock = SyncLock(path)
        if lock.acquire():
            return lock
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.1)


def background_enabled() -> bool:
    return os.environ.get(BACKGROUND_ENV, "1").strip().lower() not in ("0", "false", "no", "off")


def spawn_background_full_sync() -> bool:
    """Start `sync --full --background` detached; the caller returns immediately."""
    if not background_enabled():
        return False
    try:
        script = str(Path(__file__).absolute().with_name("session_ref.py"))
        py = sys.executable or "python3"
        cmd = [py, "-X", "utf8", "-B", script, "sync", "--full", "--background"]
        kwargs = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            flags = 0
            for name in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW"):
                flags |= getattr(subprocess, name, 0) or 0
            kwargs["creationflags"] = flags
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(cmd, **kwargs)
        return True
    except Exception:
        return False


def maybe_sync(store: Store, args) -> None:
    if getattr(args, "no_sync", False):
        return
    if sync_age_seconds(store, getattr(args, "source", None)) <= DEFAULT_SYNC_TTL:
        return
    lock = acquire_sync_lock(wait=0.0)
    if lock is None:
        return
    try:
        # Another process may have refreshed while we waited for the lock.
        if sync_age_seconds(store, getattr(args, "source", None)) <= DEFAULT_SYNC_TTL:
            return
        run_sync(store, only=getattr(args, "source", None), quiet=True)
    finally:
        lock.release()


def _cache_live(store, row, rec):
    """Never wait on a concurrent sync or overwrite a newer snapshot."""
    lock = acquire_sync_lock(store.home)
    if lock is None:
        return False
    timeout = store.con.execute("pragma busy_timeout").fetchone()[0]
    try:
        store.con.execute("pragma busy_timeout=0")
        cur = store.get_session(row["key"])
        if not cur or any(cur[k] != row[k] for k in ("fingerprint", "indexed_at", "source_path")):
            return False
        if rec is None:
            store.remove_key(row["key"], "missing_on_read")
        else:
            store.upsert(rec)
        return True
    except sqlite3.OperationalError as exc:
        store.con.rollback()
        if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
            raise
        return False
    finally:
        store.con.execute("pragma busy_timeout=%d" % timeout)
        lock.release()


def load_live_session(store: Store, key: str) -> dict:
    row = store.get_session(key)
    if not row:
        return {"status": "missing"}
    adapter = ad.adapter_for(row["source"])
    if adapter is None:
        return {"status": "no_adapter", "row": row}
    try:
        if not adapter.probe().get("available"):
            return {"status": "unavailable", "row": row}
        rec = adapter.load(row["session_id"], stored=row)
        if (rec is None and adapter.is_empty(row)) or (rec and not rec["messages"] and row["message_count"]):
            raise ad.SourceError("会话文件暂为空，保留索引")
        if rec is None:
            warning = adapter.missing_warning(row)
            if warning:
                raise ad.SourceError(warning)
        if rec and rec["session_id"] != row["session_id"]:
            raise ad.SourceError("会话标识已变化")
    except Exception as exc:
        return {"status": "unavailable", "row": row, "warning": ad.redact(str(exc))}
    if rec is None:
        _cache_live(store, row, None)
        return {"status": "deleted", "row": row}
    changed = any(rec[k] != row[k] for k in ("fingerprint", "source_path"))
    updated = changed and _cache_live(store, row, rec)
    msgs = [dict(m, session_key=key, idx=i) for i, m in enumerate(rec["messages"])]
    live = dict(row, **{k: v for k, v in rec.items() if k in row})
    live.update(title=clean_title(rec["title"])[:160], message_count=len(msgs))
    return {"status": "ok", "row": live, "messages": msgs, "changed": changed, "updated": updated}


def refresh_references(store, refs):
    sources = []
    for ref in refs:
        _, scope, _ = parse_ref(ref)
        if not scope:
            sources = None
            break
        sources.extend(scope)
    lock = acquire_sync_lock(store.home, wait=5.0 if not store.get_meta("last_sync") else 0.0)
    if lock:
        try:
            run_sync(store, only=sources, quiet=True)
        finally:
            lock.release()


def matches_live(res, row):
    if res.get("by_id"):
        return True
    if row["archived"] or row["kind"] == "subagent":
        return False
    return _fold(res["row"]["title"]) == _fold(row["title"])
