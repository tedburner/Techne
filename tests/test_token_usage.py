import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import http.client
from contextlib import redirect_stderr, redirect_stdout
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "token-usage" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import token_usage as tu  # noqa: E402
import usage_pricing  # noqa: E402
from usage_report import build_payload, render_markdown  # noqa: E402
from usage_store import Store  # noqa: E402
from usage_sync import run_sync  # noqa: E402
from usage_watch import Watcher  # noqa: E402
from usage_web import WebContext, _handler, _to_csv, filters_from_query  # noqa: E402


def _write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _jsonl(path: Path, rows):
    _write(path, "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")


def _sqlite(path: Path, script: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    try:
        con.executescript(script)
        con.commit()
    finally:
        con.close()


class TokenUsageTestCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="tu-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        env = {
            "TECHNE_HOME": str(self.home / ".techne"),
            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
            "QODER_HOME": str(self.home / ".qoder"),
            "QODER_CN_HOME": str(self.home / ".qoder-cn"),
            "CODEX_HOME": str(self.home / ".codex"),
            "GEMINI_HOME": str(self.home / ".gemini"),
            "WORKBUDDY_HOME": str(self.home / ".workbuddy"),
            "WORKBUDDY_AI_HOME": str(self.home / ".workbuddy-ai"),
            "OPENCODE_HOME": str(self.home / "opencode"),
            "ZCODE_HOME": str(self.home / ".zcode"),
            "DSH_HOME": str(self.home / ".dsh"),
            "ALMA_HOME": str(self.home / "alma"),
            "APPDATA": str(self.home / "appdata"),
            "XDG_DATA_HOME": str(self.home / "xdg"),
            "XDG_CONFIG_HOME": str(self.home / "xdg-config"),
        }
        self.env_patch = mock.patch.object(os, "environ", {**os.environ, **env})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        for key in ("TOKEN_USAGE_HOME", "ANTIGRAVITY_CLI_HOME", "ANTIGRAVITY_APP_HOME"):
            os.environ.pop(key, None)
        self._build_fixtures()
        self.store = Store()
        self.addCleanup(self.store.close)
        self.stats = run_sync(self.store)

    # ------------------------------------------------------------------ fixtures
    def _build_fixtures(self):
        h = self.home

        # Claude Code: streaming duplicate id (last wins), sidechain, zero-usage skipped.
        claude_file = h / ".claude" / "projects" / "p1" / "c1.jsonl"
        _jsonl(claude_file, [
            {"type": "user", "cwd": "F:/proj/a", "sessionId": "claude-s1",
             "message": {"role": "user", "content": [{"type": "text", "text": "排查登录超时"}]}},
            {"type": "assistant", "cwd": "F:/proj/a", "sessionId": "claude-s1",
             "timestamp": "2026-12-10T02:00:00Z",
             "message": {"id": "msg_1", "role": "assistant", "model": "claude-sonnet-4-5",
                         "usage": {"input_tokens": 100, "cache_read_input_tokens": 40,
                                   "cache_creation_input_tokens": 5, "output_tokens": 10,
                                   "output_tokens_details": {"thinking_tokens": 2}}}},
            {"type": "assistant", "cwd": "F:/proj/a", "sessionId": "claude-s1",
             "timestamp": "2026-12-10T02:00:03Z",
             "message": {"id": "msg_1", "role": "assistant", "model": "claude-sonnet-4-5",
                         "usage": {"input_tokens": 100, "cache_read_input_tokens": 40,
                                   "cache_creation_input_tokens": 5, "output_tokens": 25,
                                   "output_tokens_details": {"thinking_tokens": 3}}}},
            {"type": "assistant", "isSidechain": True, "cwd": "F:/proj/a", "sessionId": "claude-s1",
             "timestamp": "2026-12-10T02:01:00Z",
             "message": {"id": "msg_2", "role": "assistant", "model": "deepseek/deepseek-flash",
                         "usage": {"input_tokens": 20, "output_tokens": 5}}},
            {"type": "assistant", "cwd": "F:/proj/a", "sessionId": "claude-s1",
             "timestamp": "2026-12-10T02:02:00Z",
             "message": {"id": "msg_zero", "role": "assistant", "model": "claude-sonnet-4-5",
                         "usage": {"input_tokens": 0, "output_tokens": 0}}},
        ])

        # Qoder CN: usage rows exist but every count is zero, so nothing is stored.
        _jsonl(h / ".qoder-cn" / "projects" / "q1" / "q1.jsonl", [
            {"type": "assistant", "sessionId": "qoder-s1", "timestamp": "2026-12-10T02:00:00Z",
             "message": {"id": "q-1", "role": "assistant", "model": "qfmodel",
                         "usage": {"input_tokens": 0, "output_tokens": 0}}},
        ])

        # Codex: primary token_usage_record + raw_response_completed, token_count ignored.
        codex_main = h / ".codex" / "sessions" / "2026" / "12" / "rollout-1.jsonl"
        _jsonl(codex_main, [
            {"timestamp": "2026-12-10T04:00:00Z", "type": "session_meta",
             "payload": {"session_id": "thr-0", "cwd": "F:/proj/codex"}},
            {"timestamp": "2026-12-10T04:00:01Z", "type": "event_msg",
             "payload": {"type": "user_message", "message": "重构缓存层"}},
            {"timestamp": "2026-12-10T04:00:02Z", "type": "token_usage_record",
             "payload": {"thread_id": "thr-1", "session_id": "sid-1", "response_id": "resp-1",
                         "model": "gpt-5-codex",
                         "usage": {"input_tokens": 1000, "cached_input_tokens": 400,
                                   "cache_write_input_tokens": 50, "output_tokens": 100,
                                   "reasoning_output_tokens": 30, "total_tokens": 1100}}},
            {"timestamp": "2026-12-10T04:00:03Z", "type": "event_msg",
             "payload": {"type": "token_count", "info": {
                 "last_token_usage": {"input_tokens": 9999, "output_tokens": 9999}}}},
            {"timestamp": "2026-12-10T04:05:00Z", "type": "event_msg",
             "payload": {"type": "raw_response_completed", "response_id": "resp-2",
                         "guardian": {"model": "codex-auto-review"},
                         "token_usage": {"input_tokens": 500, "cached_input_tokens": 100,
                                         "cache_write_input_tokens": 0, "output_tokens": 50,
                                         "reasoning_output_tokens": 10, "total_tokens": 550}}},
            {"timestamp": "2026-12-10T04:06:00Z", "type": "token_usage_record",
             "payload": {"thread_id": "thr-1", "session_id": "sid-1", "response_id": "resp-1",
                         "model": "gpt-5-codex",
                         "usage": {"input_tokens": 2000, "cached_input_tokens": 0,
                                   "output_tokens": 200}}},
        ])
        codex_old = h / ".codex" / "sessions" / "2026" / "12" / "rollout-old.jsonl"
        _jsonl(codex_old, [
            {"timestamp": "2026-12-09T04:00:00Z", "type": "session_meta",
             "payload": {"session_id": "thr-old", "cwd": "F:/proj/old"}},
            {"timestamp": "2026-12-09T04:00:01Z", "type": "event_msg",
             "payload": {"type": "token_count", "info": {
                 "last_token_usage": {"input_tokens": 300, "cached_input_tokens": 0,
                                      "output_tokens": 30, "total_tokens": 330}}}},
        ])

        # Antigravity CLI: two calls in conv-a (duplicate response id collapses),
        # plus two native calls in nat-bridge that back Alma's ACP bridge row.
        agy_logs = h / ".gemini" / "antigravity-cli" / "brain" / "conv-a" / ".system_generated" / "logs"
        rows = [
            {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": "2026-12-10T03:00:00Z",
             "model": "gemini-4-neon-high", "input_tokens": 500, "cache_read_tokens": 200,
             "output_tokens": 40, "response_id": "ag-r1"},
            {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": "2026-12-10T03:00:00Z",
             "model": "gemini-4-neon-high", "input_tokens": 500, "cache_read_tokens": 200,
             "output_tokens": 45, "response_id": "ag-r1"},
            {"type": "PLANNER_RESPONSE", "step_index": 2, "created_at": "2026-12-10T03:00:05Z",
             "model": "gemini-4-neon-high", "input_tokens": 300, "cache_read_tokens": 0,
             "output_tokens": 10},
            {"type": "PLANNER_RESPONSE", "step_index": 3, "created_at": "2026-12-10T03:00:06Z",
             "model": "gemini-4-neon-high", "input_tokens": 0, "cache_read_tokens": 0,
             "output_tokens": 0, "response_id": "ag-zero"},
        ]
        _jsonl(agy_logs / "transcript_full.jsonl", rows)
        _write(h / ".gemini" / "antigravity-cli" / "annotations" / "conv-a.pbtxt",
               'title:"排查构建失败" last_user_view_time:{seconds:1790000000}\n')
        _jsonl(agy_logs / "transcript.jsonl", [
            {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": "2026-12-10T03:00:00Z",
             "model": "gemini-4-neon-high", "input_tokens": 99999, "output_tokens": 99999,
             "response_id": "ag-r1"}])
        _jsonl(h / ".gemini" / "antigravity-cli" / "brain" / "nat-bridge" / ".system_generated"
               / "logs" / "transcript.jsonl", [
            {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": "2026-12-28T13:30:05Z",
             "model": "gemini-4-hydrogen-medium", "input_tokens": 10, "cache_read_tokens": 0,
             "output_tokens": 60, "response_id": "nat-1"},
            {"type": "PLANNER_RESPONSE", "step_index": 2, "created_at": "2026-12-28T13:30:10Z",
             "model": "gemini-4-hydrogen-medium", "input_tokens": 10, "cache_read_tokens": 0,
             "output_tokens": 40, "response_id": "nat-2"},
        ])

        # Antigravity app: one call, title lives in annotations.
        app_logs = h / ".gemini" / "antigravity" / "brain" / "app-conv" / ".system_generated" / "logs"
        _jsonl(app_logs / "transcript.jsonl", [
            {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": "2026-12-11T05:00:00Z",
             "model": "gemini-4-neon-medium", "input_tokens": 60, "cache_read_tokens": 20,
             "output_tokens": 20, "response_id": "app-r1"},
        ])
        _write(h / ".gemini" / "antigravity" / "annotations" / "app-conv.pbtxt",
               'title:"Friendly Check-in"\n')

        # WorkBuddy: cached tokens subtract from input, duplicate messageId overwrites.
        wb_file = h / ".workbuddy" / "projects" / "p1" / "s1.jsonl"
        _jsonl(wb_file, [
            {"type": "user", "sessionId": "wb-s1", "cwd": "F:/proj/wb", "timestamp": 1765001000000,
             "content": "分析现金流"},
            {"type": "function_call", "sessionId": "wb-s1", "cwd": "F:/proj/wb", "timestamp": 1765001001000,
             "providerData": {"messageId": "wm1", "model": "glm-5.3-flash", "agent": "cli",
                              "usage": {"inputTokens": 1000, "outputTokens": 100, "totalTokens": 1100,
                                        "inputTokensDetails": [{"cached_tokens": 400}],
                                        "outputTokensDetails": [{"reasoning_tokens": 30}]}}},
            {"type": "function_call", "sessionId": "wb-s1", "cwd": "F:/proj/wb", "timestamp": 1765001002000,
             "providerData": {"messageId": "wm1", "model": "glm-5.3-flash", "agent": "cli",
                              "usage": {"inputTokens": 1000, "outputTokens": 100, "totalTokens": 1100,
                                        "inputTokensDetails": [{"cached_tokens": 400}],
                                        "outputTokensDetails": [{"reasoning_tokens": 30}]}}},
            {"type": "function_call", "sessionId": "wb-s1", "cwd": "F:/proj/wb", "timestamp": 1765001003000,
             "providerData": {"messageId": "wm2", "model": "glm-5.3-flash", "agent": "general-purpose",
                              "usage": {"inputTokens": 500, "outputTokens": 50, "totalTokens": 550,
                                        "inputTokensDetails": [{"cached_tokens": 100}],
                                        "outputTokensDetails": [{"reasoning_tokens": 10}]}}},
        ])

        # OpenCode: session_message wins over legacy message rows for the same session.
        _sqlite(h / "opencode" / "opencode.db", """
            create table session(id text primary key, title text, directory text, parent_id text);
            create table session_message(id text, session_id text, type text, time_created integer, data text);
            create table message(id text, session_id text, time_created integer, data text);
            insert into session values ('ses1','OC 会话','F:/proj/oc',null);
            insert into session values ('ses2','子代理会话','F:/proj/oc','ses1');
            insert into session_message values ('sm1','ses1','assistant',1765000000000,
              '{"agent":"build","model":{"providerID":"opencode","id":"m-free"},"cost":0,
                "tokens":{"input":100,"output":20,"reasoning":10,"cache":{"read":30,"write":5}},
                "time":{"created":1765000000000}}');
            insert into message values ('m1','ses1',1765000000000,
              '{"role":"assistant","modelID":"m-free","providerID":"opencode","tokens":{"input":999,"output":999}}');
            insert into message values ('m2','ses2',1765000100000,
              '{"role":"assistant","modelID":"gpt-x","providerID":"openai","cost":0.01,
                "tokens":{"input":50,"output":5,"reasoning":2,"cache":{"read":10,"write":0}},
                "time":{"created":1765000100000}}');
        """)

        # ZCode: model_usage rows, account: provider is internal and stripped.
        _sqlite(h / ".zcode" / "cli" / "db" / "db.sqlite", """
            create table session(id text, title text);
            create table model_usage(
                id text, session_id text, model_id text, provider_id text, query_source text,
                agent text, status text, started_at integer, completed_at integer,
                input_tokens integer, output_tokens integer, reasoning_tokens integer,
                cache_creation_input_tokens integer, cache_read_input_tokens integer,
                provider_total_tokens integer, computed_total_tokens integer, raw_usage_json text);
            insert into session values ('zs1','ZCode 会话');
            insert into model_usage values ('u1','zs1','GLM-5.3-Flash','account:plan','main_turn',
                'zcode-agent','completed',1765002000000,1765002001000,1000,100,0,0,400,1100,1100,'{}');
            insert into model_usage values ('u2','zs1','GLM-5.3-Flash','account:plan','subagent',
                'zcode-agent','completed',1765002010000,1765002011000,200,20,0,0,0,220,220,'{}');
        """)

        # DeepSeek Harness: plain JSONL session.
        _jsonl(h / ".dsh" / "sessions" / "proj" / "sess-dsh" / "session.v4.jsonl", [
            {"type": "session", "data": {"id": "dsh-s1"}},
            {"type": "request/header", "time": 1765000200000,
             "data": {"header": {"config": {"provider": "deepseek", "model": "deepseek-v4-flash"}}}},
            {"type": "user/message", "data": {"content": "持续集成配置"}},
            {"type": "assistant/message", "time": 1765000205000,
             "data": {"message": {"id": "dm1"},
                      "usage": {"inputTokens": 100, "outputTokens": 20, "cacheReadTokens": 50,
                                "cacheWriteTokens": 0, "totalTokens": 170}}},
        ])

        # Alma: one ACP bridge row covered by Antigravity native calls, one uncovered
        # bridge row (kept by dedupe fallback), one normal row.
        _sqlite(h / "alma" / "chat_threads.db", """
            create table chat_threads(id text primary key, title text, workspace_id text);
            create table usage_records(id text, message_id text, thread_id text, model text,
                provider_id text, input_tokens integer, output_tokens integer,
                cached_input_tokens integer, cache_write_input_tokens integer,
                reasoning_tokens integer, total_tokens integer, timestamp text, created_at text);
            create table agent_op_traces(id text, message_id text, provider_response_id text,
                started_at text, ended_at text);
            insert into chat_threads values ('th1','Alma 桥接会话','F:/proj/alma');
            insert into chat_threads values ('th2','Alma 独立桥接','F:/proj/alma');
            insert into usage_records values ('u1','m-u1','th1','antigravity-acp:gemini-4-hydrogen',
                'antigravity-acp',1000,100,400,0,20,1100,'2026-12-28T13:30:13.597Z','2026-12-28T13:30:29.221Z');
            insert into agent_op_traces values ('tr1','m-u1','aitxt-1',
                '2026-12-28T13:30:00.000Z','2026-12-28T13:30:20.000Z');
            insert into usage_records values ('u2','m-u2','th1','claude-sonnet-4-5',
                'anthropic',200,20,0,0,0,220,'2026-12-28T14:00:00.000Z','2026-12-28T14:00:02.000Z');
            insert into usage_records values ('u3','m-u3','th2','antigravity-acp:gemini-4-hydrogen',
                'antigravity-acp',100,999,0,0,0,1099,'2026-12-29T08:00:00.000Z','2026-12-29T08:00:01.000Z');
        """)

    # ------------------------------------------------------------------ helpers
    def _calls(self, client: str, include_suppressed: bool = True):
        rows = self.store.con.execute(
            "select * from calls where client=?" + ("" if include_suppressed else " and suppressed=0")
            + " order by ts, call_id", (client,)).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ tests
    def test_claude_dedupes_streaming_snapshots_and_keeps_sidechain(self):
        calls = self._calls("claude-code")
        self.assertEqual(len(calls), 2)
        first = next(c for c in calls if c["call_id"] == "msg_1")
        self.assertEqual(first["input_uncached"], 100)
        self.assertEqual(first["cache_read"], 40)
        self.assertEqual(first["cache_write"], 5)
        self.assertEqual(first["output"], 25)  # last snapshot wins
        self.assertEqual(first["reasoning"], 3)
        self.assertEqual(first["total"], 170)
        self.assertEqual(first["model"], "claude-sonnet-4-5")
        self.assertEqual(first["project_path"], "F:/proj/a")
        second = next(c for c in calls if c["call_id"] == "msg_2")
        self.assertEqual(second["agent_role"], "subagent")
        self.assertEqual(second["model"], "deepseek-flash")
        self.assertEqual(second["provider"], "deepseek")
        self.assertEqual(second["total"], 25)
        conv = self.store.con.execute(
            "select * from conversations where client='claude-code' and conversation_id='claude-s1'").fetchone()
        self.assertEqual(conv["title"], "排查登录超时")

    def test_qoder_zero_usage_is_skipped(self):
        self.assertEqual(self._calls("qoder-cn"), [])

    def test_codex_prefers_token_usage_records_and_fills_guardian_calls(self):
        calls = self._calls("codex")
        self.assertEqual(len(calls), 3)
        r1 = next(c for c in calls if c["call_id"] == "resp-1")
        # duplicate record overwrote to the later usage snapshot
        self.assertEqual(r1["input_uncached"], 2000)
        self.assertEqual(r1["cache_read"], 0)
        self.assertEqual(r1["output"], 200)
        self.assertEqual(r1["total"], 2200)
        self.assertEqual(r1["conversation_id"], "thr-1")
        self.assertEqual(r1["project_path"], "F:/proj/codex")
        self.assertEqual(r1["model"], "gpt-5-codex")
        r2 = next(c for c in calls if c["call_id"] == "resp-2")
        self.assertEqual(r2["agent_role"], "auto-review")
        self.assertEqual(r2["input_uncached"], 400)
        self.assertEqual(r2["cache_read"], 100)
        self.assertEqual(r2["output"], 50)
        self.assertEqual(r2["total"], 550)
        r3 = next(c for c in calls if c["conversation_id"] == "thr-old")
        self.assertEqual(r3["total"], 330)
        self.assertEqual(r3["call_id"], "token-count-0")
        conv = self.store.con.execute(
            "select title from conversations where client='codex' and conversation_id='thr-1'").fetchone()
        self.assertEqual(conv["title"], "重构缓存层")

    def test_antigravity_reads_transcript_annotations_and_dedupes_response_id(self):
        calls = self._calls("antigravity-cli")
        self.assertEqual(len(calls), 4)
        a = next(c for c in calls if c["call_id"] == "ag-r1")
        self.assertEqual(a["input_uncached"], 500)
        self.assertEqual(a["cache_read"], 200)
        self.assertEqual(a["output"], 45)  # duplicate response_id overwritten by later row
        self.assertEqual(a["total"], 745)
        step = [c for c in calls if c["call_id"].startswith("step-2-")]
        self.assertEqual(len(step), 1)
        conv = self.store.con.execute(
            "select * from conversations where client='antigravity-cli' and conversation_id='conv-a'").fetchone()
        self.assertEqual(conv["title"], "排查构建失败")
        app_calls = self._calls("antigravity-app")
        self.assertEqual(len(app_calls), 1)
        self.assertEqual(app_calls[0]["total"], 100)
        app_conv = self.store.con.execute(
            "select title from conversations where client='antigravity-app' and conversation_id='app-conv'").fetchone()
        self.assertEqual(app_conv["title"], "Friendly Check-in")

    def test_workbuddy_subtracts_cached_and_maps_subagents(self):
        calls = self._calls("workbuddy")
        self.assertEqual(len(calls), 2)
        main = next(c for c in calls if c["call_id"] == "wm1")
        self.assertEqual(main["input_uncached"], 600)
        self.assertEqual(main["cache_read"], 400)
        self.assertEqual(main["output"], 100)
        self.assertEqual(main["reasoning"], 30)
        self.assertEqual(main["total"], 1100)
        self.assertEqual(main["agent_role"], "main")
        self.assertEqual(main["project_path"], "F:/proj/wb")
        sub = next(c for c in calls if c["call_id"] == "wm2")
        self.assertEqual(sub["agent_role"], "subagent")
        self.assertEqual(sub["input_uncached"], 400)
        self.assertEqual(sub["total"], 550)

    def test_opencode_new_table_wins_and_reasoning_is_added_to_output(self):
        calls = self._calls("opencode")
        self.assertEqual(len(calls), 2)
        new = next(c for c in calls if c["call_id"] == "sm1")
        self.assertEqual(new["input_uncached"], 100)
        self.assertEqual(new["cache_read"], 30)
        self.assertEqual(new["cache_write"], 5)
        self.assertEqual(new["output"], 30)  # 20 output + 10 reasoning
        self.assertEqual(new["reasoning"], 10)
        self.assertEqual(new["total"], 165)
        self.assertEqual(new["provider"], "opencode")
        self.assertEqual(new["model"], "m-free")
        old = next(c for c in calls if c["call_id"] == "m2")
        self.assertEqual(old["conversation_id"], "ses2")
        self.assertEqual(old["agent_role"], "subagent")
        self.assertEqual(old["total"], 67)
        self.assertAlmostEqual(old["cost_reported"], 0.01)
        self.assertEqual(old["currency"] if "currency" in old else old["cost_currency"], "USD")
        conv = self.store.con.execute(
            "select * from conversations where client='opencode' and conversation_id='ses1'").fetchone()
        self.assertEqual(conv["title"], "OC 会话")
        self.assertEqual(conv["project_path"], "F:/proj/oc")

    def test_zcode_strips_account_provider_and_keeps_roles(self):
        calls = self._calls("zcode")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["input_uncached"], 600)
        self.assertEqual(calls[0]["cache_read"], 400)
        self.assertEqual(calls[0]["total"], 1100)
        self.assertEqual(calls[0]["provider"], "")
        self.assertEqual(calls[0]["agent_role"], "main")
        self.assertEqual(calls[1]["agent_role"], "subagent")
        conv = self.store.con.execute(
            "select title from conversations where client='zcode' and conversation_id='zs1'").fetchone()
        self.assertEqual(conv["title"], "ZCode 会话")

    def test_deepseek_harness_plain_session(self):
        calls = self._calls("deepseek-harness")
        self.assertEqual(len(calls), 1)
        c = calls[0]
        self.assertEqual(c["conversation_id"], "dsh-s1")
        self.assertEqual(c["model"], "deepseek-v4-flash")
        self.assertEqual(c["provider"], "deepseek")
        self.assertEqual(c["total"], 170)
        self.assertEqual(c["call_id"], "dm1")
        conv = self.store.con.execute(
            "select title from conversations where client='deepseek-harness' and conversation_id='dsh-s1'").fetchone()
        self.assertEqual(conv["title"], "持续集成配置")

    def test_alma_bridge_is_suppressed_only_when_upstream_matches(self):
        calls = self._calls("alma")
        self.assertEqual(len(calls), 3)
        by_id = {c["call_id"]: c for c in calls}
        self.assertEqual(by_id["u1"]["suppressed"], 1)
        self.assertEqual(by_id["u1"]["bridge"], "antigravity-acp")
        self.assertEqual(by_id["u1"]["input_uncached"], 600)
        self.assertEqual(by_id["u1"]["cache_read"], 400)
        self.assertEqual(by_id["u1"]["total"], 1100)
        self.assertEqual(by_id["u3"]["suppressed"], 0)  # no native coverage -> fallback counted
        self.assertEqual(by_id["u2"]["bridge"], "")
        self.assertEqual(by_id["u2"]["suppressed"], 0)
        self.assertEqual(self.stats["bridge_suppressed"], 1)

    def test_input_denominator_and_pricing_coverage(self):
        for r in [self.store.totals(), *self.store.breakdown("model")]:
            self.assertEqual(r["input_total"], r["total"] - r["output"])
            self.assertEqual(r["priced_tokens"] + r["unpriced_tokens"], r["total"])
        self.assertIn("未定价", render_markdown(build_payload(self.store, {})))

    def test_codex_writes_and_reasoning_are_subsets(self):
        path = self.home / ".codex/sessions/cached.jsonl"
        usage = dict(input_tokens=1000, output_tokens=100, total_tokens=1100)
        _jsonl(path, [dict(type="token_usage_record", timestamp=1765000000000,
                           payload=dict(thread_id="cached", response_id=str(i), model="gpt-5-codex",
                                        usage={**usage, **details})) for i, details in enumerate([
            dict(cached_input_tokens=400, cache_write_input_tokens=50, reasoning_output_tokens=30),
            dict(input_tokens_details=dict(cached_tokens=400, cache_write_tokens=50),
                 output_tokens_details=dict(reasoning_tokens=30))])])
        report = self.report_json("--conversation", "cached")
        self.assertEqual(report["totals"]["total"], 2200)
        self.assertEqual(report["totals"]["cache_hit_rate"], 0.4)
        for row in report["calls"]:
            self.assertEqual([row[k] for k in ("input_uncached", "cache_read", "cache_write",
                                               "output", "reasoning")], [550, 400, 50, 100, 30])

    def test_claude_tools_do_not_split_turn_or_duplicate_cache_creation(self):
        path = self.home / ".claude/projects/p1/skill.jsonl"
        usage = dict(input_tokens=100, output_tokens=20, cache_read_input_tokens=60,
                     cache_creation_input_tokens=40,
                     cache_creation=dict(ephemeral_5m_input_tokens=30, ephemeral_1h_input_tokens=10))
        def turn(mid, content):
            return dict(type="assistant", timestamp=1765000000000, sessionId="tools",
                        message=dict(id=mid, content=content, usage=usage, model="claude-sonnet-4-5"))
        _jsonl(path, [
            dict(type="user", message=dict(content="提交")),
            turn("a", [dict(type="tool_use", name="Skill", input=dict(skill="git-commit"))]),
            dict(type="user", message=dict(content=[dict(type="tool_result", content="ok")])),
            dict(type="user", origin=dict(kind="tool"), message=dict(content="tool noise")),
            turn("b", [dict(type="tool_use", name="Bash", input=dict(command="git status"))])])
        row, = self.report_json("--skill", "git-commit", "--conversation", "tools")["skills"]
        self.assertEqual((row["turns"], row["followup_turns"], row["tokens"]), (1, 1, 440))

    def test_duplicate_files_survive_removal_in_either_order(self):
        folder = self.home / ".codex/sessions"
        for removed in ("a", "b"):
            for name in ("a", "b"):
                _jsonl(folder / (name + ".jsonl"), [
                    dict(type="token_usage_record", timestamp=1765000000000, payload=dict(
                        thread_id="copies", response_id="same", usage=dict(output_tokens=7)))])
            run_sync(self.store)
            (folder / (removed + ".jsonl")).unlink()
            run_sync(self.store)
            totals = self.store.totals({"conversation_id": "copies"})
            self.assertEqual((totals["calls"], totals["total"]), (1, 7))
            run_sync(self.store, full=True)
            self.assertEqual(self.store.totals({"conversation_id": "copies"}), totals)

    def test_opencode_bad_snapshot_preserves_previous_but_valid_empty_prunes(self):
        path = self.home / "opencode/opencode.db"
        before = self._calls("opencode")
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        for statement in (
                "update session_message set data='invalid'",
                "update session_message set data='{}'",
                "alter table session_message rename column data to payload"):
            db.execute(statement)
            db.commit()
            self.assertTrue(run_sync(self.store, full=True)["errors"])
            self.assertEqual(self._calls("opencode"), before)
        db.executescript("alter table session_message rename column payload to data;"
                         "delete from session_message; delete from message;")
        self.assertFalse(run_sync(self.store, full=True)["errors"])
        self.assertEqual(self._calls("opencode"), [])
        # A single cancelled assistant message without tokens must not break valid rows.
        db.executescript(
            "insert into session_message values('ok','ses1','assistant',1765000000000,"
            "'{\"tokens\":{\"input\":40,\"output\":10}}');"
            "insert into session_message values('cancelled','ses1','assistant',1765000001000,"
            "'{\"finish\":\"cancelled\"}');"
        )
        self.assertFalse(run_sync(self.store, full=True)["errors"])
        self.assertEqual(len(self._calls("opencode")), 1)
        self.assertEqual(self._calls("opencode")[0]["total"], 50)

    def test_error_does_not_store_raw_log_values(self):
        path = self.home / ".claude/projects/p1/private.jsonl"
        _jsonl(path, [dict(type="assistant", message=dict(id="bad", usage=dict(input_tokens="PRIVATE-SAMPLE")))])
        stats = run_sync(self.store, full=True)
        self.assertTrue(stats["errors"])
        self.assertNotIn("PRIVATE-SAMPLE", json.dumps(stats) + self.store.get_meta("last_sync_json"))

    def test_bridge_single_match_and_interrupted_sync(self):
        path = self.home / ".gemini/antigravity-cli/brain/nat-bridge/.system_generated/logs/transcript.jsonl"
        _jsonl(path, [dict(type="PLANNER_RESPONSE", created_at="2026-12-28T13:30:05Z",
                           response_id=str(n), output_tokens=n) for n in (100, 20)])
        with mock.patch.object(Store, "apply_bridge_suppression", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                run_sync(self.store)
        self.assertTrue(run_sync(self.store)["changed"])
        self.assertEqual(next(r for r in self._calls("alma") if r["call_id"] == "u1")["suppressed"], 1)
        self.assertFalse(run_sync(self.store)["changed"])

    def test_many_projects_and_missing_dimension_filters(self):
        from usage_sources.base import make_call
        rows = [make_call("test", str(i), "call", 1765000000000, project=str(i) if i else "",
                          output=10, model="known" if i else "") for i in range(55)]
        self.store.replace_source("test", "projects", "sig", rows, [])
        result = build_payload(self.store, {"clients": ["test"]})
        self.assertEqual(sum(r["total"] for r in result["by_project"]), 550)
        for field in ("missing_model", "missing_project"):
            filters = filters_from_query({"client": ["test"], field: ["1"]})
            self.assertEqual(self.store.totals(filters)["calls"], 1)

    def test_bounds_and_zero_price(self):
        self.assertEqual(self.report_json("--until", "2026-12-31")["period"], "截至 2026-12-31")
        label = self.report_json("--since", "2026-12-01", "--until", "2026-12-31T12:00:00")["period"]
        self.assertIn("2026-12-31", label)
        from usage_sources.base import make_call
        rows = [make_call("test", str(i), "call", 1765000000000, output=10, model=str(i),
                          cost_est=price) for i, price in enumerate((0.0, None))]
        self.store.replace_source("test", "price", "sig", rows, [])
        data = build_payload(self.store, {"clients": ["test"]})
        self.assertIn("$0", render_markdown(data).split("### 模型 Top 10")[1])
        self.assertEqual({r["cost_est"] for r in data["conversations"]}, {None, 0.0})

    def report_json(self, *args):
        stream = io.StringIO()
        with redirect_stdout(stream):
            self.assertEqual(tu.main(["report", "--json", *args]), 0)
        return json.loads(stream.getvalue())

    def test_title_only_query(self):
        payload = self.report_json("--q", "现金流")
        self.assertEqual(payload["conversations_total"], 1)
        self.assertEqual(payload["conversations"][0]["conversation_id"], "wb-s1")
        self.assertEqual(payload["totals"]["total"], self.store.totals()["total"])

    def test_empty_truncated_and_unreadable_preserve_calls(self):
        path = next((self.home / ".dsh").rglob("*.jsonl"))
        prev = self.store.totals()
        old = path.read_bytes()
        for content in (b"", b'{"type":'):
            path.write_bytes(content)
            result = run_sync(self.store)
            self.assertEqual(self.store.totals(), prev)
            self.assertTrue(result["errors"])
        path.write_bytes(old + b"\n")
        with mock.patch.object(Path, "read_bytes", side_effect=PermissionError()):
            result = run_sync(self.store)
            self.assertTrue(result["errors"])
            self.assertEqual(self.store.totals(), prev)
        self.assertEqual(run_sync(self.store)["files_updated"], 1)

    def test_bad_claude_tail_does_not_replace_saved_rows(self):
        path = self.home / ".claude/projects/p1/c1.jsonl"
        before = self.store.totals()
        path.write_bytes(b'{"type":')
        payload = self.report_json()
        self.assertEqual(payload["totals"], before)
        self.assertTrue(payload["sync_errors"])

    def test_no_event_for_non_usage_append(self):
        # Use the session that already has a title; appending a first user
        # message to an untitled session legitimately changes its metadata.
        path = self.home / ".codex/sessions/2026/12/rollout-1.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            fh.write('{"type":"event_msg","payload":{"type":"user_message","message":"next"}}\n')
        result = run_sync(self.store)
        self.assertFalse(result["changed"])
        self.assertEqual(result["calls_written"], 0)
        self.assertEqual(run_sync(self.store)["files_updated"], 0)

    def test_raw_json_is_numeric_only(self):
        from usage_sources.base import make_call
        sample = make_call("codex", "a", "b", 1, output=7,
                           raw={"text": "z" * 1000, "output_tokens": 7})
        self.assertEqual(json.loads(sample["raw_json"]), {"output_tokens": 7})
        for row in self._calls("codex"):
            self.assertNotIn("thread_id", json.loads(row["raw_json"]))

    def test_codex_response_item_turn(self):
        path = self.home / ".codex/sessions/rollout-custom.jsonl"
        _jsonl(path, [
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "做个检查"}},
            {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "exec",
             "input": "Get-Content C:/x/.codex/skills/minesweeper/SKILL.md"}},
            {"type": "token_usage_record", "timestamp": 1765000000000, "payload": {
                "thread_id": "custom", "response_id": "r", "usage": {"output_tokens": 15}}}])
        row, = self.report_json("--skill", "minesweeper")["skills"]
        self.assertEqual((row["reads"], row["tokens"]), (1, 15))

    def test_dsh_frames_and_header(self):
        # Two independent frames from the same append-only log.
        try:
            import zstandard
        except ImportError:
            self.skipTest("optional zstandard backend unavailable")
        path = self.home / ".dsh/sessions/new/session.v4.jsonl.zstd"
        path.parent.mkdir()
        rows = [{"type": "session", "id": "dsh2", "cwd": "f:/new", "delegationDepth": 1},
                {"type": "assistant/message", "time": 1765000000000, "data": {"usage": {"outputTokens": 7}}}]
        path.write_bytes(b"".join(zstandard.ZstdCompressor().compress((json.dumps(r)+"\n").encode()) for r in rows))
        result = self.report_json("--conversation", "dsh2")
        call, = result["calls"]
        self.assertEqual((call["project_path"], call["agent_role"], call["total"]), ("F:/new", "subagent", 7))

    def test_skill_reads_and_repeat_checks(self):
        path = self.home / ".gemini/antigravity/brain/skill/.system_generated/logs/transcript_full.jsonl"
        _jsonl(path, [
            {"type": "USER_INPUT", "content": "请提交"},
            {"type": "PLANNER_RESPONSE", "created_at": 1765000000000, "response_id": "read",
             "input_tokens": 30, "output_tokens": 8, "tool_calls": [
                 {"name": "read_file", "args": {"Path": "/home/.agents/skills/git-commit/SKILL.md"}},
                 {"name": "run_command", "args": {"CommandLine": "git status"}},
                 {"name": "run_command", "args": {"CommandLine": "git status"}},
             ]},
            {"type": "PLANNER_RESPONSE", "created_at": 1765000000010, "response_id": "more",
             "input_tokens": 12, "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python inspect_git.py"}}]},
        ])
        row, = self.report_json("--skill", "git-commit", "--conversation", "skill")["skills"]
        self.assertEqual((row["reads"], row["tokens"], row["natural_turns"]), (1, 50, 1))
        self.assertEqual(row["repeated_tools"], 1)
        self.assertEqual(row["clients"], {"antigravity-app": 1})
        self.assertEqual(sum(row["daily"].values()), 1)
        self.assertEqual(row["followup_turns"], 1)
        self.assertEqual(row["prefetch_turns"], 1)
        path.unlink()
        self.assertEqual(self.report_json("--skill", "git-commit", "--conversation", "skill")["skills"], [])

    def test_skill_turn_is_bounded_and_ambiguous_turns_are_not_billed(self):
        path = self.home / ".workbuddy/projects/p1/skills.jsonl"
        def event(kind, ms, **kw):
            return dict(type=kind, sessionId="turns", timestamp=1765001000000 + ms, **kw)
        def use(ms, name):
            return event("function_call", ms, name="Skill", arguments={"skill": name},
                         callId=str(ms), providerData={"messageId": str(ms), "usage": {"outputTokens": 10}})
        _jsonl(path, [
            event("message", 1, role="user", content="帮我提交"), use(2, "git-commit"),
            event("message", 3, role="user", content="处理一下"), use(4, "janitor"), use(5, "git-commit"),
            event("message", 6, role="user", content="帮我提交"),
            event("function_call", 7, name="Bash", arguments={}, providerData={
                "messageId": "last", "usage": {"outputTokens": 500}})])
        out = self.report_json("--by", "skill", "--skill", "git-commit")
        row, = out["skills"]
        self.assertEqual(row["invocations"], 2)
        self.assertEqual(row["turns"], 2)
        self.assertEqual(row["tokens"], 10)
        self.assertEqual(row["ambiguous_turns"], 1)
        self.assertGreaterEqual(row["inferred"], 1)
        self.assertEqual(self.report_json("--skill", "git-commit", "--client", "codex")["skills"], [])

    def test_overall_totals_and_bridge_policies(self):
        totals = self.store.totals()
        self.assertEqual(totals["calls"], 19)
        self.assertEqual(totals["total"], 9241)
        self.assertEqual(totals["input_uncached"], 6050)
        # dedupe keeps the uncovered u3 fallback, count also keeps u1, exclude drops both bridge rows
        self.assertEqual(self.store.totals({"bridge_policy": "dedupe"})["calls"], 19)
        self.assertEqual(self.store.totals({"bridge_policy": "count"})["calls"], 20)
        self.assertEqual(self.store.totals({"bridge_policy": "exclude"})["calls"], 18)
        self.assertEqual(self.store.totals({"bridge_policy": "count"})["total"] - totals["total"], 1100)
        self.assertEqual(totals["total"] - self.store.totals({"bridge_policy": "exclude"})["total"], 1099)
        self.assertEqual(totals["cache_hit_rate"], totals["cache_read"] / totals["input_total"])

    def test_sync_is_incremental_and_prunes_deleted_files(self):
        again = run_sync(self.store)
        self.assertEqual(again["files_updated"], 0)
        self.assertEqual(again["calls_written"], 0)
        self.assertEqual(self.store.totals()["calls"], 19)
        # Removing every file of one client prunes its rows (root still exists).
        dsh_session = self.home / ".dsh" / "sessions" / "proj" / "sess-dsh" / "session.v4.jsonl"
        dsh_session.unlink()
        third = run_sync(self.store)
        self.assertEqual(third["files_removed"], 1)
        self.assertEqual(self._calls("deepseek-harness"), [])
        self.assertEqual(self.store.totals()["calls"], 18)

    def test_sync_marks_changed_only_when_a_turn_is_flushed(self):
        self.assertTrue(self.stats["changed"])
        again = run_sync(self.store)
        self.assertFalse(again["changed"])
        self.assertEqual(again["files_updated"], 0)
        # A client flushes one more finished turn into an existing session file.
        claude_file = self.home / ".claude" / "projects" / "p1" / "c1.jsonl"
        with claude_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "assistant", "cwd": "F:/proj/a", "sessionId": "claude-s1",
                "timestamp": "2026-12-10T02:03:00Z",
                "message": {"id": "msg_3", "role": "assistant", "model": "claude-sonnet-4-5",
                            "usage": {"input_tokens": 50, "output_tokens": 7}},
            }) + "\n")
        third = run_sync(self.store)
        self.assertTrue(third["changed"])
        self.assertEqual(third["files_updated"], 1)
        self.assertEqual(third["calls_written"], 3)  # whole source file is re-summarised
        self.assertEqual(self.store.totals()["calls"], 20)
        self.assertFalse(run_sync(self.store)["changed"])

    def test_watcher_polls_and_publishes_only_on_change(self):
        events = []
        watcher = Watcher(self.store, interval=1.0, on_change=events.append)
        with self.assertRaises(ValueError):
            Watcher(self.store, interval=0.1)
        first = watcher.poll_once()
        self.assertFalse(first["changed"])
        self.assertEqual(events, [])
        wb_file = self.home / ".workbuddy" / "projects" / "p1" / "s1.jsonl"
        with wb_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "function_call", "sessionId": "wb-s1", "cwd": "F:/proj/wb",
                "timestamp": 1765001004000,
                "providerData": {"messageId": "wm3", "model": "glm-5.3-flash", "agent": "cli",
                                 "usage": {"inputTokens": 300, "outputTokens": 30,
                                           "totalTokens": 330}},
            }) + "\n")
        second = watcher.poll_once()
        self.assertTrue(second["changed"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["files_updated"], 1)
        self.assertEqual(events[0]["calls_written"], 3)
        self.assertEqual(self.store.totals()["calls"], 20)
        watcher.poll_once()
        self.assertEqual(len(events), 1)
        self.assertEqual(watcher.polls, 3)
        self.assertEqual(watcher.last_error, "")
        watcher.start()
        self.assertTrue(watcher.running)
        watcher.stop()
        self.assertFalse(watcher.running)

    def test_filters_and_rankings(self):
        by_client = {r["k"]: r for r in self.store.breakdown("client")}
        self.assertEqual(by_client["claude-code"]["calls"], 2)
        self.assertEqual(by_client["codex"]["calls"], 3)
        only_codex = self.store.totals({"clients": ["codex"]})
        self.assertEqual(only_codex["calls"], 3)
        since = tu.parse_bound("2026-12-11")
        until = tu.parse_bound("2026-12-11", is_until=True)
        self.assertEqual(self.store.totals({"since": since, "until": until})["calls"], 1)  # antigravity-app only
        projects = {r["k"] for r in self.store.breakdown("project")}
        self.assertIn("F:/proj/wb", projects)
        conversations = self.store.conversations(limit=5)
        self.assertEqual(len(conversations), 5)
        self.assertTrue(all(c["total"] > 0 for c in conversations))
        search = self.store.conversations(query="现金流")
        self.assertEqual(len(search), 1)
        self.assertEqual(search[0]["conversation_id"], "wb-s1")
        detail = self.store.conversation_detail("workbuddy", "wb-s1")
        self.assertEqual(len(detail["calls"]), 2)
        facets = self.store.facets()
        self.assertTrue(any(c["client"] == "workbuddy" for c in facets["clients"]))
        self.assertEqual(facets["bridge_suppressed"], 1)

    def test_year_and_last_year_presets(self):
        from datetime import datetime

        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2027, 5, 6, 15, 30, 0)

        def stamp(y, m, d):
            return int(datetime(y, m, d).timestamp() * 1000)

        with mock.patch.object(tu, "datetime", FrozenDatetime):
            self.assertEqual(tu.parse_bound("year"), stamp(2027, 1, 1))
            self.assertEqual(tu.parse_bound("year", is_until=True), stamp(2028, 1, 1))
            self.assertEqual(tu.parse_bound("last-year"), stamp(2026, 1, 1))
            self.assertEqual(tu.parse_bound("last-year", is_until=True), stamp(2027, 1, 1))
        label = tu.period_label({"since": stamp(2026, 1, 1), "until": stamp(2027, 1, 1)}, "last-year")
        self.assertEqual(label, "2026-01-01 ~ 2026-12-31")
        year = datetime.now().year
        filters = filters_from_query({"since": ["last-year"], "until": ["last-year"]})
        self.assertEqual(filters["since"], stamp(year - 1, 1, 1))
        self.assertEqual(filters["until"], stamp(year, 1, 1))

    def test_annual_report_markdown_json_and_html(self):
        from datetime import datetime as _dt
        from usage_annual import build_annual, default_year, render_annual_html, year_bounds

        self.assertEqual(default_year(_dt(2027, 1, 1)), 2026)
        self.assertEqual(default_year(_dt(2026, 12, 31)), 2025)
        self.assertEqual(default_year(), _dt.now().year - 1)

        with redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(tu.main(["annual", "2026", "--no-sync"]), 0)
        markdown = buf.getvalue()
        for heading in ("# 2026 年 Token 用量年度报告", "## 年度总览", "## 年度之最",
                        "## 月度趋势", "## 与上年对比"):
            self.assertIn(heading, markdown)
        self.assertIn("| 调用 |", markdown)

        with redirect_stdout(io.StringIO()) as jbuf:
            self.assertEqual(tu.main(["annual", "2026", "--no-sync", "--json"]), 0)
        payload = json.loads(jbuf.getvalue())
        self.assertEqual(payload["year"], 2026)
        since, until = year_bounds(2026)
        expected = self.store.totals({"since": since, "until": until})
        self.assertEqual(payload["totals"]["calls"], expected["calls"])
        self.assertEqual(payload["totals"]["total"], expected["total"])
        self.assertEqual(len(payload["monthly"]), 12)
        self.assertEqual(len(payload["hourly"]), 6)
        self.assertEqual(sum(m["calls"] for m in payload["monthly"]), payload["totals"]["calls"])
        prev_since, prev_until = year_bounds(2025)
        prev = self.store.totals({"since": prev_since, "until": prev_until})
        self.assertTrue(payload["comparison"]["has_data"])
        self.assertEqual(payload["comparison"]["calls"], prev["calls"])
        self.assertTrue(payload["peak_day"]["day"].startswith("2026-12"))
        self.assertGreater(payload["active_days"], 0)
        self.assertIsInstance(payload["skills"], list)

        out = self.root / "annual-2026.html"
        with redirect_stdout(io.StringIO()) as obuf:
            self.assertEqual(tu.main(["annual", "2026", "--no-sync", "--out", str(out)]), 0)
        self.assertIn(str(out), obuf.getvalue())
        html = out.read_text(encoding="utf-8")
        self.assertIn("2026 年 Token 年度报告", html)
        self.assertIn('class="bar"', html)
        self.assertNotIn("<script", html.lower())
        self.assertNotIn("http", html)  # 自包含，不引用外部资源

        empty = render_annual_html(build_annual(self.store, 2020, now=_dt(2027, 1, 1)))
        self.assertIn("暂无记录", empty)

        with redirect_stdout(io.StringIO()) as ebuf:
            self.assertEqual(tu.main(["annual", "2020", "--no-sync"]), 0)
        self.assertIn("该年度没有调用记录", ebuf.getvalue())

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(tu.main(["annual", "1200", "--no-sync"]), 2)

    def test_project_display_uses_basename(self):
        from usage_annual import build_annual, render_annual_html, render_annual_markdown
        from usage_report import build_payload, project_name, render_markdown

        self.assertEqual(project_name("F:/proj/a"), "a")
        self.assertEqual(project_name("F:/proj/a/"), "a")
        self.assertEqual(project_name("C:\\work\\demo"), "demo")
        self.assertEqual(project_name(""), "（未标注）")

        payload = build_payload(self.store, {"bridge_policy": "dedupe"})
        markdown = render_markdown(payload, "测试")
        self.assertIn("| a |", markdown)
        self.assertNotIn("F:/proj/a", markdown)

        annual = build_annual(self.store, 2026)
        annual_md = render_annual_markdown(annual)
        self.assertIn("| a |", annual_md)
        self.assertNotIn("F:/proj/", annual_md)
        annual_html = render_annual_html(annual)
        self.assertIn('<span class="name">a</span>', annual_html)
        self.assertNotIn('<span class="name">F:/proj/', annual_html)

    def test_payload_heat_and_model_timeline(self):
        payload = build_payload(self.store, {"bridge_policy": "dedupe"})
        heat = payload["heat"]
        self.assertEqual(heat["buckets"], 6)
        self.assertLessEqual(len(heat["days"]), 31)
        self.assertEqual(sum(c["t"] for row in heat["cells"] for c in row), payload["totals"]["total"])
        self.assertEqual(sum(c["n"] for row in heat["cells"] for c in row), payload["totals"]["calls"])
        timeline = payload["model_daily"]
        self.assertEqual(len(timeline["days"]), len(heat["days"]))
        self.assertEqual(len(timeline["series"]), len(timeline["models"]))
        self.assertLessEqual(len(timeline["models"]), 8)
        by_model = {r["k"] or "（未知模型）": r["total"] for r in self.store.breakdown("model")}
        top = sorted(by_model, key=by_model.get, reverse=True)[:8]
        self.assertEqual(sum(sum(s) for s in timeline["series"]), sum(by_model[m] for m in top))
        self.assertTrue(all(a <= len(timeline["days"]) for a in timeline["active_days"]))

    def test_payload_and_markdown_render(self):
        payload = build_payload(self.store, {"bridge_policy": "dedupe"})
        self.assertEqual(payload["totals"]["calls"], 19)
        self.assertEqual(len(payload["by_client"]), 9)
        markdown = render_markdown(payload, "测试")
        for heading in ("按客户端", "模型 Top 10", "会话 Top 10", "每日趋势", "缓存命中率"):
            self.assertIn(heading, markdown)
        empty = render_markdown(build_payload(self.store, {"clients": ["claude-code"], "since": tu.parse_bound("2030-01-01")}))
        self.assertIn("没有符合条件的调用记录", empty)

    def test_cli_sync_and_report_json(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = tu.main(["sync", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertIn("clients", data)
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = tu.main(["report", "--no-sync", "--json", "--client", "codex"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["totals"]["calls"], 3)
        self.assertEqual([r["k"] for r in payload["by_client"]], ["codex"])
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = tu.main(["report", "--no-sync", "--since", "2026-12-10"])
        self.assertEqual(code, 0)
        self.assertIn("### 按客户端", buf.getvalue())

    def test_pricing_lookup_and_estimate(self):
        pricing = usage_pricing.Pricing({
            "Claude-Sonnet-4-5": {"input": 3, "output": 15, "cache_read": 0.3, "cache_write": 3.75},
            "gemini-4-neon": {"input": 2, "output": 8},
        })
        self.assertIsNotNone(pricing.lookup("claude-sonnet-4-5-20250929"))
        self.assertIsNotNone(pricing.lookup("gemini-4-neon-high"))
        self.assertIsNone(pricing.lookup("unknown-model"))
        cost = pricing.estimate("claude-sonnet-4-5", 1_000_000, 0, 0, 0)
        self.assertAlmostEqual(cost, 3.0)
        cost = pricing.estimate("gemini-4-neon-high", 0, 500_000, 100_000, 200_000)
        # cache prices fall back to input price when absent
        self.assertAlmostEqual(cost, (500_000 + 100_000) * 2 / 1e6 + 200_000 * 8 / 1e6)

    def test_serve_api_security_and_payloads(self):
        ctx = WebContext(self.store, "test-token")
        server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(ctx))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = "http://127.0.0.1:%d" % port

        def get(path):
            with urllib.request.urlopen(base + path, timeout=10) as resp:
                return resp.status, resp.read(), dict(resp.headers)

        status, body, headers = get("/")
        html = body.decode("utf-8")
        self.assertIn('name="techne-token"', html)
        self.assertNotIn("window.__TECHNE_TOKEN__ =", html)
        self.assertIn("script-src 'self'", headers.get("Content-Security-Policy", ""))

        status, body, _ = get("/api/meta")
        self.assertEqual(status, 200)
        meta = json.loads(body)
        self.assertTrue(any(c["client"] == "workbuddy" for c in meta["clients"]))
        self.assertEqual(meta["watch"]["enabled"], False)
        # YYYY-MM-DD date strings in query params must actually filter by time.
        status, body, _ = get("/api/report?since=2026-12-10&bridge_policy=dedupe")
        report = json.loads(body)
        expected_since = self.store.totals({"since": tu.parse_bound("2026-12-10"), "bridge_policy": "dedupe"})
        self.assertIsInstance(report["filters"]["since"], int)
        self.assertEqual(report["totals"]["calls"], expected_since["calls"])
        self.assertLess(report["totals"]["calls"], 19)
        # Pagination & sort
        status, body, _ = get("/api/report?sort=recent&limit=5&offset=0")
        page1 = json.loads(body)
        self.assertEqual(len(page1["conversations"]), 5)
        self.assertGreater(page1["conversations_total"], 5)
        last_ts = [c["last_ts"] for c in page1["conversations"]]
        self.assertEqual(last_ts, sorted(last_ts, reverse=True))
        status, body, _ = get("/api/report?sort=recent&limit=5&offset=5")
        page2 = json.loads(body)
        ids1 = {(c["client"], c["conversation_id"]) for c in page1["conversations"]}
        ids2 = {(c["client"], c["conversation_id"]) for c in page2["conversations"]}
        self.assertFalse(ids1 & ids2)
        # Full report for detail comparison
        _, body, _ = get("/api/report?bridge_policy=dedupe")
        full_report = json.loads(body)
        self.assertNotIn("by_agent", full_report)
        conv = full_report["conversations"][0]
        status, body, _ = get("/api/conversation?" + urllib.parse.urlencode(
            {"client": conv["client"], "id": conv["conversation_id"]}))
        detail = json.loads(body)
        self.assertEqual(len(detail["calls"]), conv["calls"])
        _, body, _ = get("/api/conversation?client=workbuddy&id=wb-s1&until=1765001002500")
        calls = json.loads(body)["calls"]
        self.assertEqual(len(calls), 1)
        self.assertNotIn("raw_json", calls[0])
        self.assertNotIn("source_file", calls[0])
        _, body, _ = get("/api/skills?client=workbuddy")
        self.assertIn("skills", json.loads(body))
        # CSV export respects q and guards spreadsheet formulas.
        csv_path = "/api/export.csv?client=workbuddy"
        _, body, csv_headers = get(csv_path)
        self.assertIn("conversation_id", body.decode("utf-8-sig").splitlines()[0])
        self.assertIn("attachment", csv_headers.get("Content-Disposition", ""))
        wb_total = sum(1 for c in full_report["conversations"] if c["client"] == "workbuddy")
        _, body, _ = get(csv_path + "&q=__no_such_conversation__")
        self.assertEqual(len(body.decode("utf-8-sig").strip().splitlines()), 1)  # header only
        self.assertGreater(wb_total, 0)
        # POST without token is rejected
        req = urllib.request.Request(base + "/api/sync", data=b"", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(caught.exception.code, 403)
        # POST with token but foreign Origin is rejected
        req = urllib.request.Request(base + "/api/sync", data=b"", method="POST",
                                     headers={"X-Techne-Token": "test-token", "Origin": "https://evil.example"})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(caught.exception.code, 403)
        # POST with token works
        req = urllib.request.Request(base + "/api/sync", data=b"", method="POST",
                                     headers={"X-Techne-Token": "test-token"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read())
        self.assertIn("stats", result)
        self.assertEqual(ctx.bus.version, 0)        # A new finished turn makes the manual sync publish an update for other tabs.
        wb_file = self.home / ".workbuddy" / "projects" / "p1" / "s1.jsonl"
        with wb_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "function_call", "sessionId": "wb-s1", "cwd": "F:/proj/wb",
                "timestamp": 1765001005000,
                "providerData": {"messageId": "wm4", "model": "glm-5.3-flash", "agent": "cli",
                                 "usage": {"inputTokens": 40, "outputTokens": 4,
                                           "totalTokens": 44}},
            }) + "\n")
        req = urllib.request.Request(base + "/api/sync", data=b"", method="POST",
                                     headers={"X-Techne-Token": "test-token"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read())
        self.assertTrue(result["stats"]["changed"])
        self.assertEqual(ctx.bus.version, 1)
        # Spoofed Host header is rejected (DNS rebinding guard)
        req = urllib.request.Request(base + "/api/meta", headers={"Host": "evil.example:%d" % port})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(caught.exception.code, 403)

    def test_serve_sse_pushes_update_events(self):
        ctx = WebContext(self.store, "test-token", interval=1.0)
        ctx.watch_enabled = True
        server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(ctx))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        con = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(con.close)
        con.request("GET", "/api/events")
        resp = con.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertTrue(resp.getheader("Content-Type").startswith("text/event-stream"))
        self.assertEqual(resp.readline().strip(), b"retry: 2000")
        self.assertEqual(resp.readline().strip(), b"")
        threading.Timer(0.15, lambda: ctx.bus.publish(
            {"files_updated": 1, "calls_written": 2, "files_removed": 0})).start()
        lines = []
        while True:
            line = resp.readline()
            if not line:
                self.fail("SSE stream closed before update")
            text = line.decode("utf-8").strip()
            if text == "":
                break
            lines.append(text)
        self.assertIn("event: update", lines)
        data_line = [ln for ln in lines if ln.startswith("data: ")][0]
        data = json.loads(data_line[len("data: "):])
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["stats"]["calls_written"], 2)

    def test_orphan_conversations_removed_when_calls_vanish_on_rewrite(self):
        before = self.store.con.execute("select count(*) from conversations").fetchone()[0]
        self.assertGreater(before, 0)
        # Create a conversation, then rewrite its file with only zero-usage rows.
        qfile = self.home / ".qoder" / "projects" / "p1" / "orphan.jsonl"
        _jsonl(qfile, [
            {"type": "assistant", "sessionId": "qoder-orphan-test", "timestamp": "2026-12-12T00:00:00Z",
             "message": {"id": "ok1", "role": "assistant", "model": "m",
                         "usage": {"input_tokens": 20, "output_tokens": 5}}},
        ])
        run_sync(self.store)
        exists = self.store.con.execute(
            "select count(*) from conversations where conversation_id='qoder-orphan-test'").fetchone()[0]
        self.assertEqual(exists, 1)
        _jsonl(qfile, [
            {"type": "assistant", "sessionId": "qoder-orphan-test", "timestamp": "2026-12-12T00:01:00Z",
             "message": {"id": "zero1", "role": "assistant", "model": "m",
                         "usage": {"input_tokens": 0, "output_tokens": 0}}},
        ])
        run_sync(self.store)
        orphan = self.store.con.execute(
            "select count(*) from conversations where conversation_id='qoder-orphan-test'").fetchone()[0]
        self.assertEqual(orphan, 0)

    def test_readonly_uri_handles_hash_and_percent_paths(self):
        folder = self.root / "dir #100% space"
        st = Store(home=folder)
        st.close()
        ro = Store(home=folder, create=False)
        try:
            self.assertEqual(ro.totals()["calls"], 0)
        finally:
            ro.close()

    def test_conversation_sort_filter_and_count(self):
        total_count = self.store.conversations_count({"bridge_policy": "dedupe"})
        self.assertGreaterEqual(total_count, 10)
        calls_sorted = self.store.conversations({"bridge_policy": "dedupe"}, limit=10, sort="calls")
        self.assertEqual([r["calls"] for r in calls_sorted], sorted([r["calls"] for r in calls_sorted], reverse=True))
        found = self.store.conversations(query="claude-s1", limit=50)
        self.assertTrue(found)
        self.assertTrue(all("claude-s1" in r["conversation_id"] for r in found))
        self.assertEqual(self.store.conversations_count(query="claude-s1"), len(found))

    def test_daily_derived_and_conversation_calls_payload(self):
        f = {"bridge_policy": "dedupe"}
        payload = build_payload(self.store, f)
        derived = payload["daily"]
        direct = self.store.daily(f)
        self.assertEqual(len(derived), len(direct))
        for a, b in zip(derived, direct):
            for k in ("day", "calls", "input_uncached", "cache_read", "cache_write", "output", "total", "cost_est"):
                self.assertAlmostEqual(a[k], b[k], places=5, msg=k)
        cid = payload["conversations"][0]
        single = build_payload(self.store, {
            "conversation_id": cid["conversation_id"], "clients": [cid["client"]], "bridge_policy": "dedupe",
        })
        self.assertEqual(len(single["calls"]), cid["calls"])
        md = render_markdown(single)
        self.assertIn("会话调用明细", md)

    def test_csv_formula_guard_and_currency_filter(self):
        csv_text = _to_csv([{
            "client": "c", "conversation_id": "id1", "title": "=cmd|'/c calc'!A1",
            "project_path": "@evil", "models": ["-bad"], "calls": 1, "total": 10,
        }])
        line = csv_text.splitlines()[1]
        self.assertIn("'=cmd", line)
        self.assertIn("'@evil", line)
        self.assertIn("'-bad", line)
        # Non-USD reported costs are not summed into USD totals.
        from usage_sources.base import make_call
        row = make_call("test", "cur-c", "call-c", 1765600000000, input_uncached=10, output=5,
                        cost=100.0, currency="CNY")
        self.store.replace_source("test", "/fake/cur", "sig1", [row], [])
        try:
            t = self.store.totals({"clients": ["test"]})
            self.assertEqual(t["cost_reported"], 0)
            self.assertEqual(t["reported_cost_calls"], 1)
        finally:
            self.store.replace_source("test", "/fake/cur", "sig1", [], [])
            self.store.prune_missing("test", [])

    def test_filters_from_query_handles_invalid_values(self):
        f = filters_from_query({"since": ["not-a-date"], "bridge_policy": ["bad-policy"]})
        self.assertNotIn("since", f)
        self.assertEqual(f["bridge_policy"], "dedupe")
        f2 = filters_from_query({"since": ["2026-12-10"], "until": ["2026-12-11"]})
        self.assertLess(f2["since"], f2["until"])

    def test_home_resolution_prefers_env_then_techne(self):
        from usage_common import norm_project
        self.assertEqual(norm_project("f:\\Project\\person\\Techne\\"), "F:/Project/person/Techne")
        self.assertEqual(norm_project("C:/Users/Thor/"), "C:/Users/Thor")
        self.assertTrue(str(self.store.db_path).startswith(str(self.home / ".techne" / "token-usage")))
        with mock.patch.dict(os.environ, {"TOKEN_USAGE_HOME": str(self.root / "custom")}):
            from usage_common import usage_home
            self.assertEqual(usage_home(), self.root / "custom")


class CliLauncherTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="tu-cli-")
        self.addCleanup(self._tmp.cleanup)
        self.bin = Path(self._tmp.name) / "bin"

    def _run(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = tu.main(list(argv))
        return code, buf.getvalue()

    def test_install_creates_runnable_launcher_and_keeps_on_repeat(self):
        code, out = self._run("install-cli", "--dir", str(self.bin), "--json")
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        target = Path(payload["path"])
        self.assertEqual(payload["action"], "install")
        self.assertTrue(target.is_file())
        self.assertTrue(os.access(target, os.X_OK))
        self.assertIn("techne-token-usage-cli", target.read_text(encoding="utf-8"))
        proc = subprocess.run([str(target), "--help"], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("token-usage", proc.stdout)
        code, out = self._run("install-cli", "--dir", str(self.bin), "--json")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["action"], "keep")
        self.assertEqual(payload["skill"], str(ROOT / "skills" / "token-usage"))

    def test_install_preserves_foreign_command(self):
        self.bin.mkdir(parents=True)
        target = self.bin / "token-usage"
        target.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")
        code, out = self._run("install-cli", "--dir", str(self.bin), "--json")
        self.assertEqual(code, 1)
        self.assertIn("error", json.loads(out))
        self.assertEqual(target.read_text(encoding="utf-8"), "#!/bin/sh\necho custom\n")
        code, out = self._run("uninstall-cli", "--dir", str(self.bin), "--json")
        self.assertEqual(code, 1)
        self.assertTrue(target.is_file())

    def test_uninstall_removes_only_managed_launcher(self):
        code, out = self._run("install-cli", "--dir", str(self.bin))
        self.assertEqual(code, 0, out)
        code, out = self._run("uninstall-cli", "--dir", str(self.bin), "--json")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["action"], "remove")
        self.assertFalse((self.bin / "token-usage").exists())
        code, out = self._run("uninstall-cli", "--dir", str(self.bin), "--json")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["action"], "absent")


if __name__ == "__main__":
    unittest.main()
