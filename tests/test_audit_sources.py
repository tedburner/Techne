"""Regression cases for legacy indexes and metadata in local client formats."""
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SKILLS = Path(__file__).resolve().parents[1] / "skills"
for name in ("session-ref", "token-usage"):
    scripts = str(SKILLS / name / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)

import session_ref
import session_ref_store
import usage_store
from usage_sync import run_sync


class IsolatedHome(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="techne-sources-")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = mock.patch.object(os, "environ", {**os.environ,
            "GEMINI_HOME": str(self.home / ".gemini"),
            "WORKBUDDY_HOME": str(self.home / ".workbuddy"),
            "OPENCODE_HOME": str(self.home / "opencode"),
        })
        env.start()
        self.addCleanup(env.stop)
        for key in ("TECHNE_HOME", "SESSION_REF_HOME", "TOKEN_USAGE_HOME", "ANTIGRAVITY_APP_HOME"):
            os.environ.pop(key, None)
        home = mock.patch.object(Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)


class MigrationTests(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.old = self.home / ".session-ref" / "index.db"
        self.old.parent.mkdir()

    def seed_legacy(self):
        with closing(sqlite3.connect(self.old)) as db:
            db.execute("create table legacy_marker(v text)")
            db.execute("insert into legacy_marker values ('original')")
            db.commit()

    def test_clear_then_reopen_does_not_restore_legacy(self):
        self.seed_legacy()
        with closing(session_ref_store.Store()) as store:
            self.assertEqual(store.con.execute("select v from legacy_marker").fetchone()[0], "original")
        args = SimpleNamespace(cwd=str(self.home), mirror=False, index=True, tombstones=False)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(session_ref.cmd_clean(args), 0)
        self.assertTrue(self.old.is_file())
        with closing(session_ref_store.Store()) as store:
            self.assertIsNone(store.con.execute(
                "select 1 from sqlite_master where name='legacy_marker'").fetchone())

    def test_clean_refuses_active_sync(self):
        with closing(session_ref_store.Store()) as store:
            path = store.db_path
        lock = session_ref.acquire_sync_lock()
        self.assertIsNotNone(lock)
        args = SimpleNamespace(cwd=str(self.home), mirror=False, index=True, tombstones=False)
        try:
            with mock.patch.object(sys, "stderr", io.StringIO()):
                self.assertEqual(session_ref.cmd_clean(args), 1)
            self.assertTrue(path.exists())
        finally:
            lock.release()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(session_ref.cmd_clean(args), 0)
        self.assertFalse(path.exists())

    def test_corrupt_legacy_is_preserved_and_does_not_poison_new_index(self):
        self.old.write_bytes(b"damaged SQLite header")
        with self.assertWarnsRegex(UserWarning, "旧索引损坏"), closing(session_ref_store.Store()) as store:
            self.assertEqual(store.con.execute("pragma quick_check").fetchone()[0], "ok")
            self.assertEqual(store.rows_by_key(), {})
        self.assertEqual(self.old.read_bytes(), b"damaged SQLite header")

    def test_migration_includes_committed_wal_rows(self):
        self.seed_legacy()
        with closing(sqlite3.connect(self.old)) as db:
            self.assertEqual(db.execute("pragma journal_mode=wal").fetchone()[0], "wal")
            db.execute("pragma wal_autocheckpoint=0")
            db.execute("update legacy_marker set v='committed'")
            db.commit()
            with closing(session_ref_store.Store()) as store:
                self.assertEqual(store.con.execute("select v from legacy_marker").fetchone()[0], "committed")

    def test_concurrent_first_open_keeps_all_post_migration_writes(self):
        self.seed_legacy()
        count = 8
        barrier = threading.Barrier(count, timeout=10)

        def open_and_write(i):
            barrier.wait()
            with closing(session_ref_store.Store()) as store:
                store.set_meta(f"worker-{i}", "done")

        with ThreadPoolExecutor(max_workers=count) as pool:
            list(pool.map(open_and_write, range(count)))
        with closing(session_ref_store.Store()) as store:
            self.assertEqual(store.con.execute("select v from legacy_marker").fetchone()[0], "original")
            self.assertEqual([store.get_meta(f"worker-{i}") for i in range(count)], ["done"] * count)


class UsageSourceTests(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.store = usage_store.Store()
        self.addCleanup(self.store.close)

    def sync_one(self, client):
        stats = run_sync(self.store, clients=[client])
        self.assertFalse(stats["errors"])
        rows = self.store.conversations()
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_antigravity_summary_only_update_refreshes_project_role_and_title(self):
        app = self.home / ".gemini" / "antigravity"
        logs = app / "brain" / "child" / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        (logs / "transcript_full.jsonl").write_text(json.dumps({
            "type": "PLANNER_RESPONSE", "response_id": "r1", "created_at": 1765000000000,
            "input_tokens": 123, "output_tokens": 4,
        }) + "\n", encoding="utf-8")
        initial = self.sync_one("antigravity-app")
        db_path = app / "conversation_summaries.db"
        with closing(sqlite3.connect(db_path)) as db:
            db.executescript("""
                create table conversation_summaries(conversation_id text, title text, workspace_uris text,
                                                     parent_conversation_id text, nesting_depth integer);
                insert into conversation_summaries values
                    ('child','排查失败','["file:///f%3A/Team%20X"]','parent',1);
            """)
        child = self.sync_one("antigravity-app")
        self.assertEqual((child["title"], child["project_path"]), ("排查失败", "F:/Team X"))
        self.assertEqual(self.store.breakdown("agent")[0]["k"], "subagent")
        self.assertEqual(child["total"], initial["total"])
        with closing(sqlite3.connect(db_path)) as db:
            db.execute("update conversation_summaries set title='复核新标题', workspace_uris='[\"file:///f:/project\"]'")
            db.commit()
        updated = self.sync_one("antigravity-app")
        self.assertEqual((updated["title"], updated["project_path"]), ("复核新标题", "F:/project"))
        self.assertEqual(updated["total"], initial["total"])

    def test_child_title_falls_back_to_labelled_parent(self):
        app = self.home / ".gemini/antigravity"
        logs = app / "brain/child/.system_generated/logs"
        logs.mkdir(parents=True)
        (logs / "transcript.jsonl").write_text(json.dumps({
            "type": "PLANNER_RESPONSE", "response_id": "1", "created_at": 1765000000000, "output_tokens": 3,
        }), encoding="utf-8")
        with closing(sqlite3.connect(app / "conversation_summaries.db")) as db:
            db.executescript("""
                create table conversation_summaries(conversation_id text, title text, parent_conversation_id text);
                insert into conversation_summaries values ('child',null,'nested'),('nested','','p'),('p','父任务',null);
            """)
        row = self.sync_one("antigravity-app")
        self.assertIn("子代理", row["title"])
        self.assertIn("父任务", row["title"])

    def test_workbuddy_message_user_then_native_title(self):
        log = self.home / ".workbuddy" / "projects" / "p" / "wb.jsonl"
        log.parent.mkdir(parents=True)
        records = [
            {"type": "message", "role": "user", "sessionId": "wb", "content": [{
                "type": "text", "text": "<system-reminder>ignore</system-reminder><user_query>排查超时</user_query>",
            }]},
            {"type": "function_call", "sessionId": "wb", "timestamp": 1765000000000,
             "providerData": {"messageId": "m1", "usage": {"inputTokens": 10, "outputTokens": 1}}},
        ]
        log.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
        self.assertEqual(self.sync_one("workbuddy")["title"], "排查超时")
        with log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "ai-title", "aiTitle": "连接池分析"}) + "\n")
        renamed = self.sync_one("workbuddy")
        self.assertEqual(renamed["title"], "连接池分析")
        self.assertEqual(renamed["total"], 11)

    def test_opencode_v2_wins_over_old_session_metadata(self):
        path = self.home / "opencode" / "opencode.db"
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                create table session(id text, title text, directory text, parent_id text);
                create table session_v2(id text, title text, directory text, parent_id text);
                create table session_message(id text, session_id text, type text, time_created integer, data text);
                insert into session values ('s','old','F:/old',null);
                insert into session_v2 values ('s','new','f:/new/','root');
                insert into session_message values ('m','s','assistant',1765000000000,
                    '{"tokens":{"input":100,"output":15}}');
            """)
        row = self.sync_one("opencode")
        self.assertEqual((row["title"], row["project_path"], row["total"]), ("new", "F:/new", 115))
        self.assertEqual(self.store.breakdown("agent")[0]["k"], "subagent")
