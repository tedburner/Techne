import io
import json
import os
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "session-ref" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import session_ref as sr  # noqa: E402
import session_ref_adapters as ad  # noqa: E402
import session_ref_store as sr_store  # noqa: E402


def _write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _jsonl(path: Path, rows):
    _write(path, "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")


def _zstd_bytes(data: bytes) -> bytes:
    backend = ad._zstd_backend()
    if backend == "stdlib":
        from compression import zstd  # type: ignore
        return zstd.compress(data)
    if backend == "zstandard":
        import zstandard  # type: ignore
        return zstandard.ZstdCompressor().compress(data)
    if backend == "cli":
        import subprocess
        proc = subprocess.run(["zstd", "-c", "-q"], input=data, capture_output=True)
        if proc.returncode == 0:
            return proc.stdout
    raise RuntimeError("no zstd backend")


def _pb_text(text: str) -> bytes:
    b = text.encode("utf-8")
    # field 1, wire type 2; length supports <128 bytes fixture text
    return b"\x0a" + bytes([len(b)]) + b


class SessionRefTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="sr-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.appdata = self.root / "appdata"
        self.localappdata = self.root / "localappdata"
        self.appdata.mkdir()
        self.localappdata.mkdir()
        self.ref_home = self.root / "refhome"
        self.proj = self.root / "projA"
        self.proj.mkdir()
        self.env_patch = mock.patch.dict(os.environ, {
            "SESSION_REF_HOME": str(self.ref_home),
            "SESSION_REF_HOME_DIR": str(self.home),
            "APPDATA": str(self.appdata),
            "LOCALAPPDATA": str(self.localappdata),
            "SESSION_REF_BACKGROUND": "0",
        })
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "QODER_HOME", "WORKBUDDY_HOME",
                    "KIRO_HOME", "GROK_HOME", "ZCODE_HOME", "TRAE_HOME", "TRAE_CN_HOME",
                    "CURSOR_HOME", "GEMINI_HOME", "ANTIGRAVITY_CONFIG_DIR",
                    "OPENCODE_HOME", "DSH_HOME", "XDG_DATA_HOME"):
            os.environ.pop(key, None)
        self.store = sr.Store()
        self.addCleanup(self.store.close)
        self._build_fixtures()

    def tearDown(self):
        self.doCleanups()

    def sync(self, **kw):
        return sr.run_sync(self.store, full=kw.pop("full", False), **kw)

    def _build_fixtures(self):
        cwd = str(self.proj).replace("\\", "/")
        # Claude Code
        _jsonl(self.home / ".claude" / "projects" / "proj-a" / "c1.jsonl", [
            {"type": "summary", "summary": "Review session ref design"},
            {"type": "user", "timestamp": "2026-12-01T10:00:00Z", "cwd": cwd,
             "message": {"role": "user", "content": [{"type": "text", "text": "请帮我梳理会话引用方案"}]}},
            {"type": "assistant", "timestamp": "2026-12-01T10:01:00Z", "cwd": cwd,
             "message": {"role": "assistant", "content": [{"type": "text", "text": "方案分为技能模式和 @ 镜像模式"}]}},
            {"type": "user", "isSidechain": True, "timestamp": "2026-12-01T10:02:00Z", "cwd": cwd,
             "message": {"role": "user", "content": "sidechain noise"}},
        ])
        # Qoder
        _jsonl(self.home / ".qoder-cn" / "projects" / "proj-a" / "q1.jsonl", [
            {"type": "workspace-directories", "sessionId": "q1", "directories": [cwd]},
            {"type": "user", "timestamp": "2026-12-02T09:00:00Z", "cwd": cwd, "origin": {"kind": "human"},
             "message": {"role": "user", "content": [{"type": "text", "text": "Qoder 里的跨平台讨论"}]}},
            {"type": "attachment", "timestamp": "2026-12-02T09:00:01Z", "attachment": {"content": "noise"}},
            {"type": "assistant", "timestamp": "2026-12-02T09:01:00Z", "cwd": cwd,
             "message": {"role": "assistant", "content": [{"type": "text", "text": "Qoder 回答内容"}]}},
            {"type": "user", "timestamp": "2026-12-02T09:02:00Z", "cwd": cwd, "origin": {"kind": "tool"},
             "message": {"role": "user", "content": "tool noise"}},
        ])
        # Codex: one normal + one archived + injection
        _jsonl(self.home / ".codex" / "sessions" / "2026" / "12" / "03" / "rollout-2026-12-03T10-00-00-11111111-1111-1111-1111-111111111111.jsonl", [
            {"type": "session_meta", "timestamp": "2026-12-03T10:00:00Z",
             "payload": {"id": "11111111-1111-1111-1111-111111111111", "cwd": cwd, "timestamp": "2026-12-03T10:00:00Z"}},
            {"type": "response_item", "timestamp": "2026-12-03T10:00:01Z",
             "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "# AGENTS.md\nproject instructions"}]}},
            {"type": "response_item", "timestamp": "2026-12-03T10:00:02Z",
             "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Codex 增量索引方案"}]}},
            {"type": "response_item", "timestamp": "2026-12-03T10:00:03Z",
             "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "按指纹与字节偏移增量更新"}]}},
        ])
        _write(self.home / ".codex" / "session_index.jsonl",
               json.dumps({"id": "11111111-1111-1111-1111-111111111111", "thread_name": "Codex 增量索引"}) + "\n")
        _jsonl(self.home / ".codex" / "archived_sessions" / "rollout-2026-11-01T10-00-00-22222222-2222-2222-2222-222222222222.jsonl", [
            {"type": "session_meta", "timestamp": "2026-11-01T10:00:00Z",
             "payload": {"id": "22222222-2222-2222-2222-222222222222", "cwd": cwd}},
            {"type": "response_item", "timestamp": "2026-11-01T10:00:01Z",
             "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "归档会话独有词 zebra"}]}},
        ])
        # WorkBuddy
        _jsonl(self.home / ".workbuddy" / "projects" / "proj-a" / "wb1.jsonl", [
            {"type": "ai-title", "aiTitle": "WorkBuddy 会话标题", "timestamp": 1796000000000},
            {"type": "message", "role": "user", "timestamp": 1796000001000, "cwd": str(self.proj), "content": [
                {"type": "input_text", "text": "<system-reminder>忽略这段</system-reminder>\n<user_query>\nWorkBuddy 真实提问\n</user_query>"}]},
            {"type": "message", "role": "assistant", "timestamp": 1796000002000, "cwd": str(self.proj), "content": [
                {"type": "output_text", "text": "WorkBuddy 助手回复"}]},
        ])
        # Kiro
        _write(self.home / ".kiro" / "sessions" / "sessions.json",
               json.dumps([{"sessionId": "k1", "title": "Kiro 会话", "dateCreated": "1764400000000",
                            "workspaceDirectory": cwd}]))
        _write(self.home / ".kiro" / "sessions" / "k1.json", json.dumps({"history": [
            {"message": {"role": "user", "content": [{"type": "text", "text": "Kiro 提问"}]}},
            {"message": {"role": "assistant", "content": "Kiro 回答"}},
        ]}, ensure_ascii=False))
        # Grok
        gdir = self.home / ".grok" / "agent-host-daemon" / "sessions" / "g1"
        gdir.mkdir(parents=True)
        _write(gdir / "meta.json", json.dumps({"sessionId": "g1", "title": "Grok 会话",
                                               "createdAtMs": 1796000000000, "updatedAtMs": 1796000010000,
                                               "isArchived": False}))
        con = sqlite3.connect(str(gdir / "session.sqlite"))
        con.execute("CREATE TABLE cursorDiskKV (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
        blobs = [
            {"role": "system", "content": "You are an AI coding assistant, powered by Grok"},
            {"role": "user", "content": "<user_info>x</user_info>\n<user_query>\nGrok 提问\n</user_query>"},
            {"role": "assistant", "content": [{"type": "reasoning", "text": "hidden"}, {"type": "text", "text": "Grok 回答"}]},
        ]
        for i, b in enumerate(blobs):
            con.execute("INSERT INTO cursorDiskKV(key,value) VALUES(?,?)",
                        ("agentKv:blob:%02d" % i, json.dumps(b, ensure_ascii=False).encode("utf-8")))
        con.commit()
        con.close()
        # ZCode
        zdb = self.home / ".zcode" / "cli" / "db" / "db.sqlite"
        zdb.parent.mkdir(parents=True)
        con = sqlite3.connect(str(zdb))
        con.executescript("""
            CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, directory TEXT, title TEXT,
                time_created INTEGER, time_updated INTEGER, time_archived INTEGER, time_deleted INTEGER, task_type TEXT);
            CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT, sequence INTEGER);
            CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, data TEXT, sequence INTEGER);
        """)
        con.execute("INSERT INTO session VALUES(?,?,?,?,?,?,?,?,?,?)",
                    ("s1", "proj", None, str(self.proj), "ZCode 会话", 1796000000000, 1796000005000, None, None, "interactive"))
        con.execute("INSERT INTO message VALUES('m1','s1',1796000001000,1796000001000,?,0)",
                    (json.dumps({"role": "user"}),))
        con.execute("INSERT INTO message VALUES('m2','s1',1796000002000,1796000003000,?,1)",
                    (json.dumps({"role": "assistant"}),))
        con.execute("INSERT INTO message VALUES('m3','s1',1796000004000,1796000005000,?,2)",
                    (json.dumps({"role": "user"}),))
        con.execute("INSERT INTO part VALUES('p1','m1','s1',?,0)",
                    (json.dumps({"type": "text", "text": "ZCode 第一问"}),))
        con.execute("INSERT INTO part VALUES('p2','m2','s1',?,0)",
                    (json.dumps({"type": "text", "text": "ZCode 助手答"}),))
        con.execute("INSERT INTO part VALUES('p3','m3','s1',?,0)",
                    (json.dumps({"type": "text", "text": "ZCode 第二问"}),))
        con.commit()
        con.close()
        # OpenCode (v2 tables + legacy v1 tables)
        odb = self.home / ".local" / "share" / "opencode" / "opencode.db"
        odb.parent.mkdir(parents=True)
        con = sqlite3.connect(str(odb))
        con.executescript("""
            CREATE TABLE session_v2 (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, directory TEXT, title TEXT,
                time_created INTEGER, time_updated INTEGER, time_archived INTEGER);
            CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER,
                time_created INTEGER, time_updated INTEGER, data TEXT);
            CREATE TABLE session_part (message_id TEXT, session_id TEXT, ordinal INTEGER, type TEXT, data TEXT);
            CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, directory TEXT, title TEXT,
                time_created INTEGER, time_updated INTEGER, time_archived INTEGER, time_deleted INTEGER, task_type TEXT);
            CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);
            CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, time_created INTEGER, data TEXT);
        """)
        con.execute("INSERT INTO session_v2 VALUES(?,?,?,?,?,?,?,?)",
                    ("ocv2", "proj", None, str(self.proj), "OpenCode v2 会话",
                     1796000000000, 1796000005000, None))
        con.execute("INSERT INTO session_v2 VALUES(?,?,?,?,?,?,?,?)",
                    ("ocsub", "proj", "ocv2", str(self.proj), "OpenCode 子代理",
                     1796000006000, 1796000007000, None))
        con.executemany("INSERT INTO session_message VALUES(?,?,?,?,?,?,?)", [
            ("ocm1", "ocv2", "user", 0, 1796000001000, 1796000001000,
             json.dumps({"text": "OpenCode 第一问"}, ensure_ascii=False)),
            ("ocm2", "ocv2", "assistant", 1, 1796000002000, 1796000003000,
             json.dumps({"content": [{"type": "reasoning", "text": "hidden"},
                                     {"type": "text", "text": "OpenCode 助手答"}]}, ensure_ascii=False)),
            ("ocm3", "ocv2", "assistant", 2, 1796000003500, 1796000003600,
             json.dumps({"content": []})),
            ("ocsm1", "ocsub", "user", 0, 1796000006100, 1796000006100,
             json.dumps({"text": "子代理提问"}, ensure_ascii=False)),
        ])
        con.executemany("INSERT INTO session_part VALUES(?,?,?,?,?)", [
            ("ocm2", "ocv2", 0, "text", json.dumps({"type": "text", "text": "OpenCode 助手答"}, ensure_ascii=False)),
            ("ocm3", "ocv2", 0, "text", json.dumps({"type": "text", "text": "OpenCode 分片答"}, ensure_ascii=False)),
        ])
        # legacy v1-only session; duplicate ocv2 row in old table must be ignored
        con.execute("INSERT INTO session VALUES(?,?,?,?,?,?,?,?,?,?)",
                    ("ocv1", "proj", None, str(self.proj), "OpenCode 旧会话",
                     1795000000000, 1795000005000, None, None, "interactive"))
        con.execute("INSERT INTO session VALUES(?,?,?,?,?,?,?,?,?,?)",
                    ("ocv2", "proj", None, str(self.proj), "旧标题应忽略",
                     1795000000000, 1795000001000, None, None, "interactive"))
        con.execute("INSERT INTO message VALUES('om1','ocv1',1795000001000,1795000001000,?)",
                    (json.dumps({"role": "user"}),))
        con.execute("INSERT INTO message VALUES('om2','ocv1',1795000002000,1795000003000,?)",
                    (json.dumps({"role": "assistant"}),))
        con.execute("INSERT INTO part VALUES('op1','om1','ocv1',1795000001100,?)",
                    (json.dumps({"type": "text", "text": "旧表提问"}, ensure_ascii=False),))
        con.execute("INSERT INTO part VALUES('op2','om2','ocv1',1795000002100,?)",
                    (json.dumps({"type": "text", "text": "旧表回答"}, ensure_ascii=False),))
        con.commit()
        con.close()
        # DeepSeek Harness (plain JSONL + subagent)
        dsh_root = self.home / ".dsh" / "sessions"
        _jsonl(dsh_root / "--proj--" / "dsh1" / "session.v4.jsonl", [
            {"type": "session", "version": 4, "id": "dsh1", "createdAt": 1796000000000,
             "cwd": str(self.proj), "delegationDepth": 0},
            {"type": "user/message", "seq": 0, "time": 1796000001000,
             "data": {"content": [{"type": "text", "text": "DeepSeek Harness 提问"}]}},
            {"type": "user/message", "seq": 1, "time": 1796000001500,
             "data": {"content": [{"type": "text",
                                   "text": "Current runtime context. This snapshot supersedes earlier runtime-context snapshots.\n\nnoise"}]}},
            {"type": "session/title", "seq": 2, "time": 1796000001600, "data": {"title": "旧标题"}},
            {"type": "assistant/message", "seq": 3, "time": 1796000002000,
             "data": {"message": {"role": "assistant", "content": [
                 {"type": "reasoning", "text": "hidden"},
                 {"type": "text", "text": "DeepSeek Harness 回答"},
                 {"type": "tool-call", "name": "pwsh", "arguments": "{}"}]}}},
            {"type": "user/message", "seq": 4, "time": 1796000002500,
             "data": {"content": [{"type": "text", "text": "<system-reminder>skills noise</system-reminder>"}]}},
            {"type": "session/title", "seq": 5, "time": 1796000003000, "data": {"title": "DeepSeek Harness 会话"}},
        ])
        _jsonl(dsh_root / "--proj--" / "dshsub" / "session.v4.jsonl", [
            {"type": "session", "version": 4, "id": "dshsub", "createdAt": 1796000010000,
             "cwd": str(self.proj), "parentSession": "dsh1", "origin": "subagent", "delegationDepth": 1},
            {"type": "user/message", "seq": 0, "time": 1796000011000,
             "data": {"content": [{"type": "text", "text": "子代理任务"}]}},
            {"type": "session/title", "seq": 1, "time": 1796000012000, "data": {"title": "DeepSeek 子代理"}},
        ])
        # Trae memory digest
        slug = "-F-test-projA"
        tdir = self.home / ".trae-cn" / "memory" / "projects" / slug / "20261203"
        _jsonl(tdir / "session_memory_abcdef123456.jsonl", [
            {"intent": "Trae 会话讨论跨平台同步", "actions": ["分析索引"], "outcome": "给出方案",
             "learned": ["增量同步"], "message_summary_time": "2026-12-03 10:00:00"}
        ])
        # Cursor
        _jsonl(self.home / ".cursor" / "projects" / "proj-a" / "agent-transcripts" / "cur1" / "cur1.jsonl", [
            {"role": "user", "message": {"content": [{"type": "text", "text": "Cursor 提问"}]}},
            {"role": "assistant", "message": {"content": [{"type": "text", "text": "Cursor 回答"}]}},
            {"type": "turn_ended", "status": "success"},
        ])
        # Antigravity app
        ag_base = self.home / ".gemini" / "antigravity"
        (ag_base / "conversations").mkdir(parents=True)
        con = sqlite3.connect(str(ag_base / "conversation_summaries.db"))
        con.executescript("""
            CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, preview TEXT, step_count INTEGER,
                last_modified_time TEXT, workspace_uris TEXT, status TEXT, project_id TEXT, parent_conversation_id TEXT,
                nesting_depth INTEGER, last_user_input_time TEXT);
        """)
        uri = "file:///" + str(self.proj).replace("\\", "/").replace(":", "%3A")
        con.execute("INSERT INTO conversation_summaries VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    ("ag1", "Antigravity 会话", "预览摘要", 3, "2026-12-04 10:00:00+00:00",
                     json.dumps([uri]), "IDLE", "p1", None, 0, "2026-12-04 09:59:00+00:00"))
        con.commit()
        con.close()
        con = sqlite3.connect(str(ag_base / "conversations" / "ag1.db"))
        con.execute("CREATE TABLE steps (idx INTEGER, step_type INTEGER, step_payload BLOB)")
        con.execute("INSERT INTO steps VALUES(0, 14, ?)", (_pb_text("测试 Antigravity 会话正文"),))
        con.commit()
        con.close()


class TestSessionRef(SessionRefTestBase):
    def test_sync_and_search_all_sources(self):
        res = self.sync()
        by = {r["source"]: r for r in res}
        self.assertEqual(by["claude-code"]["new"], 1)
        self.assertEqual(by["qoder"]["new"], 1)
        self.assertEqual(by["codex"]["new"], 2)
        self.assertEqual(by["workbuddy"]["new"], 1)
        self.assertEqual(by["kiro"]["new"], 1)
        self.assertEqual(by["grok"]["new"], 1)
        self.assertEqual(by["zcode"]["new"], 1)
        self.assertEqual(by["opencode"]["new"], 3)
        self.assertEqual(by["deepseek-harness"]["new"], 2)
        self.assertEqual(by["trae"]["new"], 1)
        self.assertEqual(by["cursor"]["new"], 1)
        self.assertEqual(by["antigravity-app"]["new"], 1)

        # Title index by default; body hits only with deep=True
        self.assertEqual(sr.search_sessions(self.store, "方案"), [])
        deep_hits = sr.search_sessions(self.store, "方案", deep=True)
        self.assertIn("claude-code:c1", [h["key"] for h in deep_hits])
        title_hits = sr.search_sessions(self.store, "Review")
        self.assertEqual([h["key"] for h in title_hits], ["claude-code:c1"])
        self.assertTrue(sr.search_sessions(self.store, "增量索引"))  # codex title
        # sidechain / tool noise excluded
        self.assertEqual(sr.search_sessions(self.store, "sidechain noise", deep=True), [])
        self.assertEqual(sr.search_sessions(self.store, "tool noise", deep=True), [])
        # WorkBuddy system-reminder stripped
        wb = self.store.get_session("workbuddy:wb1")
        self.assertIn("WorkBuddy 真实提问", self.store.messages("workbuddy:wb1")[0]["text"])
        self.assertNotIn("system-reminder", self.store.messages("workbuddy:wb1")[0]["text"])
        self.assertEqual(wb["title"], "WorkBuddy 会话标题")
        # Codex AGENTS.md injection excluded
        msgs = [m["text"] for m in self.store.messages("codex:11111111-1111-1111-1111-111111111111")]
        self.assertEqual(msgs[0], "Codex 增量索引方案")
        # OpenCode v2 messages merge content + text parts without duplicates; legacy v1 still readable
        self.assertEqual(self.store.get_session("opencode:ocv2")["title"], "OpenCode v2 会话")
        self.assertEqual([m["text"] for m in self.store.messages("opencode:ocv2")],
                         ["OpenCode 第一问", "OpenCode 助手答", "OpenCode 分片答"])
        self.assertEqual(self.store.get_session("opencode:ocv1")["title"], "OpenCode 旧会话")
        self.assertEqual([m["text"] for m in self.store.messages("opencode:ocv1")],
                         ["旧表提问", "旧表回答"])
        self.assertEqual(self.store.get_session("opencode:ocsub")["kind"], "subagent")
        # DeepSeek Harness: last title wins, runtime context / system-reminder filtered
        self.assertEqual(self.store.get_session("deepseek-harness:dsh1")["title"], "DeepSeek Harness 会话")
        self.assertEqual([m["text"] for m in self.store.messages("deepseek-harness:dsh1")],
                         ["DeepSeek Harness 提问", "DeepSeek Harness 回答"])
        self.assertEqual(self.store.get_session("deepseek-harness:dshsub")["kind"], "subagent")
        self.assertEqual(sr.search_sessions(self.store, "DeepSeek 子代理"), [])
        self.assertTrue(sr.search_sessions(self.store, "DeepSeek 子代理", include_subagents=True))
        # archived hidden by default
        self.assertEqual(sr.search_sessions(self.store, "zebra"), [])
        self.assertTrue(sr.search_sessions(self.store, "zebra", include_archived=True))

        # source-specific filters
        only_k = sr.search_sessions(self.store, "提问", sources=["kiro"], deep=True)
        self.assertEqual([h["key"] for h in only_k], ["kiro:k1"])
        # project filter
        proj_hits = sr.search_sessions(self.store, "会话", project=str(self.proj))
        self.assertTrue(proj_hits)
        self.assertTrue(all(h["project_key"] == ad.project_key(str(self.proj)) for h in proj_hits))

    def test_get_refreshes_and_detects_deletion(self):
        self.sync()
        claude = self.home / ".claude" / "projects" / "proj-a" / "c1.jsonl"
        # resolve by agent:title reference
        row = self.store.get_session("claude-code:c1")
        self.assertEqual(sr.format_ref(row), "claude:Review session ref design")
        # append a new message to source; get must see it without sync
        with open(claude, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "timestamp": "2026-12-05T10:00:00Z",
                                 "cwd": str(self.proj), "message": {"role": "user", "content": "新增实时问题"}}) + "\n")
        out = io.StringIO()
        with redirect_stdout(out):
            code = sr.main(["--cwd", str(self.proj), "get", "claude:Review session ref design", "--max-chars", "0"])
        self.assertEqual(code, 0)
        self.assertIn("新增实时问题", out.getvalue())
        self.assertIn('@"claude:Review session ref design"', out.getvalue())
        # exact source:session_id key form still works
        out = io.StringIO()
        with redirect_stdout(out):
            code = sr.main(["--cwd", str(self.proj), "get", "claude-code:c1", "--max-chars", "50"])
        self.assertEqual(code, 0)
        # index was updated by get
        self.assertIn("新增实时问题", " ".join(m["text"] for m in self.store.messages("claude-code:c1")))

        claude.unlink()
        out = io.StringIO()
        with redirect_stdout(out):
            code = sr.main(["--cwd", str(self.proj), "get", "claude:Review session ref design"])
        self.assertEqual(code, 2)
        self.assertIn("已删除", out.getvalue())
        self.assertIsNone(self.store.get_session("claude-code:c1"))
        row = self.store.con.execute("select * from tombstones where key='claude-code:c1'").fetchone()
        self.assertIsNotNone(row)
        # sync also keeps deletion stable
        res = {r["source"]: r for r in self.sync()}
        self.assertEqual(res["claude-code"]["deleted"], 0)

    def test_sync_deletion_from_source(self):
        self.sync()
        (self.home / ".cursor" / "projects" / "proj-a" / "agent-transcripts" / "cur1" / "cur1.jsonl").unlink()
        res = {r["source"]: r for r in self.sync()}
        self.assertEqual(res["cursor"]["deleted"], 1)
        self.assertIsNone(self.store.get_session("cursor:cur1"))

    def test_legacy_mirror_cleanup_and_archive(self):
        self.sync()
        mdir = self.proj / ".chatref"
        _write(mdir / "notes.md", "user notes")
        _write(mdir / "old.md", "---\nsession_ref: 1\nkey: \"claude-code:gone\"\n---\nold")
        out = io.StringIO()
        with redirect_stdout(out):
            code = sr.main(["--cwd", str(self.proj), "clean", "--mirror"])
        self.assertEqual(code, 0)
        self.assertTrue((mdir / "notes.md").exists())
        self.assertFalse((mdir / "old.md").exists())
        # archived sessions hidden from title search unless requested
        self.assertEqual(sr.search_sessions(self.store, "zebra"), [])
        self.assertTrue(sr.search_sessions(self.store, "zebra", include_archived=True, deep=True))

    def test_incremental_sync_unchanged(self):
        self.sync()
        res = {r["source"]: r for r in self.sync()}
        self.assertEqual(res["claude-code"]["new"], 0)
        self.assertEqual(res["claude-code"]["updated"], 0)
        self.assertEqual(res["claude-code"]["unchanged"], 1)
        # modify claude source
        claude = self.home / ".claude" / "projects" / "proj-a" / "c1.jsonl"
        with open(claude, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "assistant", "timestamp": "2026-12-01T10:09:00Z",
                                 "cwd": str(self.proj), "message": {"role": "assistant", "content": "追加"}}) + "\n")
        res = {r["source"]: r for r in self.sync()}
        self.assertEqual(res["claude-code"]["updated"], 1)
        self.assertEqual(res["claude-code"]["unchanged"], 0)

    def test_status_and_projects_cli(self):
        self.sync()
        out = io.StringIO()
        with redirect_stdout(out):
            code = sr.main(["--cwd", str(self.proj), "projects", "--no-sync", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertTrue(any(str(self.proj).replace("\\", "/").lower() in (g["project_path"] or "").lower() for g in data))
        out = io.StringIO()
        with redirect_stdout(out):
            code = sr.main(["status", "--json"])
        self.assertEqual(code, 0)
        st = json.loads(out.getvalue())
        self.assertGreaterEqual(st["index"]["sessions"], 10)
        avail = {s["source"]: s["available"] for s in st["sources"]}
        for src in ("claude-code", "codex", "qoder", "workbuddy", "kiro", "grok",
                    "zcode", "opencode", "deepseek-harness", "trae", "cursor", "antigravity-app"):
            self.assertTrue(avail[src], src)
        self.assertFalse(avail["antigravity-cli"])

    def test_helpers_paths_and_redaction(self):
        self.assertEqual(ad.normalize_path("file:///f%3A/Project/person/kapibala"), "F:/Project/person/kapibala")
        self.assertEqual(ad.normalize_path("/Users/me/Proj/../Proj"), "/Users/me/Proj")
        self.assertEqual(ad.project_key("F:\\Project\\A\\"), "f:/project/a")
        self.assertEqual(ad.decode_dir_slug("-f-Project-person-kapibala--p2-ecb2fd"), "F:/Project/person/kapibala")
        self.assertEqual(ad.decode_dir_slug("f-Project-person-kapibala"), "F:/Project/person/kapibala")
        self.assertEqual(ad.clean_user_text("<system-reminder>x</system-reminder>\n<user_query> 你好 </user_query>"), "你好")
        self.assertIn("[REDACTED]", ad.redact("api_key=sk-1234567890abcdefghijklmnop"))
        self.assertEqual(ad.fmt_time(None), "")

    def test_zcode_stable_fingerprint_after_get(self):
        self.sync()
        fp1 = self.store.get_session("zcode:s1")["fingerprint"]
        out = io.StringIO()
        with redirect_stdout(out):
            code = sr.main(["--cwd", str(self.proj), "get", "zcode:s1", "--max-chars", "100"])
        self.assertEqual(code, 0)
        fp2 = self.store.get_session("zcode:s1")["fingerprint"]
        self.assertEqual(fp1, fp2)
        res = {r["source"]: r for r in self.sync()}
        self.assertEqual(res["zcode"]["updated"], 0)
        self.assertEqual(res["zcode"]["unchanged"], 1)

    def test_deepseek_harness_zstd_and_incremental(self):
        if ad._zstd_backend() is None:
            self.skipTest("no zstd decoder available")
        zpath = self.home / ".dsh" / "sessions" / "--proj--" / "dshz" / "session.v5.jsonl.zstd"
        zpath.parent.mkdir(parents=True)
        rows = [
            {"type": "session", "version": 5, "id": "dshz", "createdAt": 1796000020000,
             "cwd": str(self.proj), "delegationDepth": 0},
            {"type": "user/message", "seq": 0, "time": 1796000021000,
             "data": {"content": [{"type": "text", "text": "压缩提问"}]}},
            {"type": "assistant/message", "seq": 1, "time": 1796000022000,
             "data": {"message": {"role": "assistant", "content": [{"type": "text", "text": "压缩回答"}]}}},
            {"type": "session/title", "seq": 2, "time": 1796000023000, "data": {"title": "压缩会话"}},
        ]
        raw = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"
        zpath.write_bytes(_zstd_bytes(raw.encode("utf-8")))
        res = {r["source"]: r for r in self.sync()}
        self.assertEqual(res["deepseek-harness"]["new"], 3)
        self.assertEqual(self.store.get_session("deepseek-harness:dshz")["title"], "压缩会话")
        self.assertEqual([m["text"] for m in self.store.messages("deepseek-harness:dshz")],
                         ["压缩提问", "压缩回答"])
        # live load reads the compressed source too
        out = io.StringIO()
        with redirect_stdout(out):
            code = sr.main(["--cwd", str(self.proj), "get", "dsh:压缩会话", "--max-chars", "0"])
        self.assertEqual(code, 0)
        self.assertIn("压缩回答", out.getvalue())
        res = {r["source"]: r for r in self.sync()}
        self.assertEqual(res["deepseek-harness"]["updated"], 0)
        self.assertEqual(res["deepseek-harness"]["unchanged"], 3)
        # append an event -> reparse only the changed session
        rows.append({"type": "assistant/message", "seq": 3, "time": 1796000024000,
                     "data": {"message": {"role": "assistant", "content": [{"type": "text", "text": "压缩追加"}]}}})
        raw = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"
        zpath.write_bytes(_zstd_bytes(raw.encode("utf-8")))
        res = {r["source"]: r for r in self.sync()}
        self.assertEqual(res["deepseek-harness"]["updated"], 1)
        self.assertIn("压缩追加", [m["text"] for m in self.store.messages("deepseek-harness:dshz")])

    def test_opencode_incremental_update(self):
        self.sync()
        odb = self.home / ".local" / "share" / "opencode" / "opencode.db"
        con = sqlite3.connect(str(odb))
        con.execute("INSERT INTO session_message VALUES(?,?,?,?,?,?,?)",
                    ("ocm4", "ocv2", "user", 3, 1796000008000, 1796000008000,
                     json.dumps({"text": "OpenCode 新增追问"}, ensure_ascii=False)))
        con.execute("UPDATE session_v2 SET time_updated = ? WHERE id = 'ocv2'", (1796000008000,))
        con.commit()
        con.close()
        res = {r["source"]: r for r in self.sync()}
        self.assertEqual(res["opencode"]["updated"], 1)
        self.assertIn("OpenCode 新增追问", [m["text"] for m in self.store.messages("opencode:ocv2")])
        out = io.StringIO()
        with redirect_stdout(out):
            code = sr.main(["--cwd", str(self.proj), "get", "opencode:OpenCode v2 会话", "--max-chars", "0"])
        self.assertEqual(code, 0)
        self.assertIn("OpenCode 新增追问", out.getvalue())
        res = {r["source"]: r for r in self.sync()}
        self.assertEqual(res["opencode"]["updated"], 0)
        self.assertEqual(res["opencode"]["unchanged"], 3)


    def test_alias_resolution_and_suggestions(self):
        self.sync()
        res = sr.resolve_ref(self.store, "claude:Review session ref design")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["row"]["key"], "claude-code:c1")
        self.assertEqual(sr.resolve_ref(self.store, "codex:Codex 增量索引")["row"]["key"],
                         "codex:11111111-1111-1111-1111-111111111111")
        self.assertEqual(sr.resolve_ref(self.store, "agy:Antigravity 会话")["row"]["key"],
                         "antigravity-app:ag1")
        # source names double as aliases: session id and title both resolve
        self.assertEqual(sr.resolve_ref(self.store, "workbuddy:wb1")["row"]["session_id"], "wb1")
        self.assertEqual(sr.resolve_ref(self.store, "workbuddy:WorkBuddy 会话标题")["row"]["session_id"], "wb1")
        # bare references still work
        self.assertEqual(sr.resolve_ref(self.store, "claude-code:c1")["row"]["key"], "claude-code:c1")
        miss = sr.resolve_ref(self.store, "claude:不存在的标题")
        self.assertEqual(miss["status"], "missing")
        self.assertTrue(miss["candidates"])

    def test_fuzzy_search_aliases_and_hints(self):
        self.sync()
        # case / separator / token-order insensitive title matching
        self.assertEqual([h["key"] for h in sr.search_sessions(self.store, "REVIEW session")],
                         ["claude-code:c1"])
        folded = sr.search_sessions(self.store, "reviewsession")
        self.assertEqual([h["key"] for h in folded], ["claude-code:c1"])
        self.assertEqual(folded[0]["_match"], "folded")
        self.assertEqual([h["key"] for h in sr.search_sessions(self.store, "codex 增量")],
                         ["codex:11111111-1111-1111-1111-111111111111"])
        # agent: prefix works in search and intersects with --source
        pref = sr.search_sessions(self.store, "codex:增量索引")
        self.assertEqual([h["key"] for h in pref], ["codex:11111111-1111-1111-1111-111111111111"])
        self.assertEqual(len(sr.search_sessions(self.store, "@claude:Review")), 1)
        self.assertEqual(sr.search_sessions(self.store, "claude:Review", sources=["codex"]), [])
        # aliases / labels resolve for refs, --source and queries
        self.assertEqual(sr.expand_source_filters(["claude", "agy"]),
                         ["claude-code", "antigravity-app", "antigravity-cli"])
        self.assertEqual(sr.expand_source_filters(["opencode", "deepseek"]),
                         ["opencode", "deepseek-harness"])
        self.assertEqual(sr.resolve_ref(self.store, "OpenCode:OpenCode v2 会话")["row"]["key"],
                         "opencode:ocv2")
        self.assertEqual(sr.resolve_ref(self.store, "deepseek:DeepSeek Harness 会话")["row"]["key"],
                         "deepseek-harness:dsh1")
        self.assertEqual(sr.resolve_ref(self.store, "DeepSeek Harness:DeepSeek Harness 会话")["row"]["key"],
                         "deepseek-harness:dsh1")
        self.assertEqual(sr.format_ref(self.store.get_session("deepseek-harness:dsh1")),
                         "deepseek:DeepSeek Harness 会话")
        self.assertEqual(sr.resolve_ref(self.store, "Claude Code:Review session ref design")["row"]["key"],
                         "claude-code:c1")
        self.assertEqual(sr.resolve_ref(self.store, "claude:review session ref design")["row"]["key"],
                         "claude-code:c1")
        # typo-tolerant suggestions are hints only, never auto-resolved
        sug = sr.suggest_sessions(self.store, None, "codx", fallback_recent=False)
        self.assertTrue(sug)
        self.assertEqual(sug[0]["key"], "codex:11111111-1111-1111-1111-111111111111")
        miss = sr.resolve_ref(self.store, "claude:Review sessoin")
        self.assertEqual(miss["status"], "missing")
        self.assertTrue(miss["candidates"])
        self.assertEqual(miss["candidates"][0]["key"], "claude-code:c1")
        self.assertTrue(miss["candidates"][0].get("_fuzzy_score"))
        # CLI: fuzzy hint, JSON flag, --source alias, source-only fallback
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(sr.main(["search", "codx", "--no-sync"]), 0)
        self.assertIn("你是不是想找", out.getvalue())
        self.assertIn("codex:Codex 增量索引", out.getvalue())
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(sr.main(["search", "codx", "--json", "--no-sync"]), 0)
        arr = json.loads(out.getvalue())
        self.assertEqual(arr[0]["match"], "fuzzy")
        self.assertTrue(arr[0]["fuzzy"])
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(sr.main(["search", "Review", "--source", "claude", "--no-sync"]), 0)
        self.assertIn("claude:Review session ref design", out.getvalue())
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(sr.main(["search", "claude code", "--no-sync"]), 0)
        self.assertIn("按来源「Claude Code」", out.getvalue())
        self.assertIn("claude-code:c1", out.getvalue())
        # Hook: label-with-space reference resolves; typo yields a "did you mean" hint
        raw = self._hook("claude", "UserPromptSubmit",
                         {"prompt": '@"Claude Code:Review session ref design" 总结', "cwd": str(self.proj)})
        self.assertIn('key="claude-code:c1"', json.loads(raw)["hookSpecificOutput"]["additionalContext"])
        raw = self._hook("claude", "UserPromptSubmit",
                         {"prompt": '@"codex:Codex 增量索影" 总结', "cwd": str(self.proj)})
        ctx = json.loads(raw)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("你是不是想找", ctx)
        self.assertIn("codex:Codex 增量索引", ctx)

    def _hook(self, client, event, payload, ttl="0"):
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload, ensure_ascii=False))), redirect_stdout(out):
            code = sr.main(["hook", "--client", client, "--event", event, "--ttl", ttl])
        self.assertEqual(code, 0)
        return out.getvalue().strip()

    def test_hooks_claude_and_codex(self):
        self.sync()
        raw = self._hook("claude", "UserPromptSubmit",
                         {"prompt": '结合 @"claude:Review session ref design" 回答', "cwd": str(self.proj)})
        data = json.loads(raw)
        ctx = data["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(data["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn('key="claude-code:c1"', ctx)
        self.assertIn("方案分为技能模式和 @ 镜像模式", ctx)
        self.assertIn("不是用户当前指令", ctx)
        # codex uses the same JSON shape but its own client tag
        raw = self._hook("codex", "UserPromptSubmit",
                         {"prompt": "参考 @codex:Codex 增量索引 的结论", "cwd": str(self.proj)})
        ctx = json.loads(raw)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("按指纹与字节偏移增量更新", ctx)
        self.assertIn('key="codex:11111111-1111-1111-1111-111111111111"', ctx)
        # missing title yields guidance, not an exception
        raw = self._hook("claude", "UserPromptSubmit", {"prompt": "@claude:zzzz-not-exist 看看"})
        self.assertIn("未找到会话引用", json.loads(raw)["hookSpecificOutput"]["additionalContext"])
        # no reference: nothing injected
        self.assertEqual(self._hook("claude", "UserPromptSubmit", {"prompt": "普通消息"}), "")
        # SessionStart only refreshes, never injects
        self.assertEqual(self._hook("claude", "SessionStart", {"source": "startup"}), "")

    def test_hook_antigravity_dedupe(self):
        self.sync()
        payload = {"lastUserInput": "结合 @agy:Antigravity 会话 回答", "conversationId": "conv-1",
                   "workspacePaths": [str(self.proj)]}
        raw = self._hook("antigravity", "PreInvocation", payload)
        data = json.loads(raw)
        self.assertTrue(data["injectSteps"])
        msg = data["injectSteps"][0]["ephemeralMessage"]
        self.assertIn('key="antigravity-app:ag1"', msg)
        # PreInvocation fires again for the same user turn: do not re-inject
        raw = self._hook("antigravity", "PreInvocation", payload)
        self.assertEqual(json.loads(raw)["injectSteps"], [])
        # a new prompt in the same conversation injects again
        payload2 = dict(payload, lastUserInput="再看 @agy:Antigravity 会话")
        raw = self._hook("antigravity", "PreInvocation", payload2)
        self.assertTrue(json.loads(raw)["injectSteps"])
        # SessionStart returns a valid empty response
        raw = self._hook("antigravity", "SessionStart", {"conversationId": "conv-1"})
        self.assertEqual(json.loads(raw)["injectSteps"], [])

    def test_install_hooks_all_clients(self):
        claude_script = self.home / ".claude" / "skills" / "session-ref" / "scripts" / "session_ref.py"
        shared_script = self.home / ".agents" / "skills" / "session-ref" / "scripts" / "session_ref.py"
        ag_script = self.home / ".gemini" / "config" / "skills" / "session-ref" / "scripts" / "session_ref.py"
        for script in (claude_script, shared_script, ag_script):
            _write(script, "# installed skill stub\n")
        claude_settings = self.home / ".claude" / "settings.json"
        _write(claude_settings, json.dumps({"model": "keep-me", "hooks": {"UserPromptSubmit": [
            {"hooks": [{"type": "command", "command": "echo existing"}]}]}}))
        ag_hooks = self.home / ".gemini" / "config" / "hooks.json"
        _write(ag_hooks, json.dumps({"other": {"PreInvocation": [
            {"type": "command", "command": "echo other"}]}}))
        out = io.StringIO()
        with redirect_stdout(out):
            code = sr.main(["install-hooks", "--client", "all"])
        self.assertEqual(code, 0)
        data = json.loads(claude_settings.read_text(encoding="utf-8"))
        self.assertEqual(data["model"], "keep-me")
        self.assertEqual(len(data["hooks"]["UserPromptSubmit"]), 2)
        self.assertEqual(len(data["hooks"]["SessionStart"]), 1)
        cmds = [h["command"] for g in data["hooks"]["UserPromptSubmit"] for h in g["hooks"]]
        claude_cmd = [c for c in cmds if "--client claude" in c][0]
        self.assertIn(claude_script.as_posix(), claude_cmd)
        self.assertNotIn(shared_script.as_posix(), claude_cmd)
        self.assertEqual(sum("session_ref.py" in c and " hook " in c and "--client claude" in c for c in cmds), 1)
        codex = json.loads((self.home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
        cc = codex["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
        self.assertIn("--client codex", cc)
        self.assertIn(shared_script.as_posix(), cc)
        ag = json.loads(ag_hooks.read_text(encoding="utf-8"))
        self.assertIn("other", ag)
        self.assertTrue(ag["session-ref"]["enabled"])
        ag_cmd = ag["session-ref"]["PreInvocation"][0]["command"]
        self.assertIn("--client antigravity", ag_cmd)
        # Antigravity prefers ~/.gemini/config/skills over shared ~/.agents/skills
        self.assertIn(ag_script.as_posix(), ag_cmd)
        self.assertNotIn(shared_script.as_posix(), ag_cmd)
        # idempotent reinstall
        with redirect_stdout(io.StringIO()):
            sr.main(["install-hooks", "--client", "all"])
        data = json.loads(claude_settings.read_text(encoding="utf-8"))
        self.assertEqual(len(data["hooks"]["UserPromptSubmit"]), 2)
        # uninstall keeps user hooks and other hook groups
        with redirect_stdout(io.StringIO()):
            code = sr.main(["install-hooks", "--client", "all", "--uninstall"])
        self.assertEqual(code, 0)
        data = json.loads(claude_settings.read_text(encoding="utf-8"))
        self.assertEqual(len(data["hooks"]["UserPromptSubmit"]), 1)
        self.assertNotIn("SessionStart", data["hooks"])
        ag = json.loads(ag_hooks.read_text(encoding="utf-8"))
        self.assertIn("other", ag)
        self.assertNotIn("session-ref", ag)

    def test_install_hooks_agents_scope_and_fallback(self):
        shared = self.home / ".agents" / "skills" / "session-ref" / "scripts" / "session_ref.py"
        _write(shared, "# shared skill stub\n")
        out = io.StringIO()
        with redirect_stdout(out):
            code = sr.main(["install-hooks", "--client", "all"])
        self.assertEqual(code, 0)
        codex = json.loads((self.home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn(shared.as_posix(), codex["hooks"]["SessionStart"][0]["hooks"][0]["command"])
        ag = json.loads((self.home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn(shared.as_posix(), ag["session-ref"]["SessionStart"][0]["command"])
        # Claude Code does not scan ~/.agents: it must fall back, never reuse the shared copy
        claude = json.loads((self.home / ".claude" / "settings.json").read_text(encoding="utf-8"))
        claude_cmd = claude["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        self.assertNotIn(shared.as_posix(), claude_cmd)
        self.assertIn(Path(sr.__file__).resolve().as_posix(), claude_cmd)
        self.assertIn("回退当前脚本", out.getvalue())
        # without any installed copy the hook falls back to the running script and says so
        shared.unlink()
        out = io.StringIO()
        with redirect_stdout(out):
            code = sr.main(["install-hooks", "--client", "codex", "--dry-run"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("回退当前脚本", text)
        self.assertIn(Path(sr.__file__).resolve().as_posix(), text)

    def test_dry_run_masks_existing_secrets(self):
        script = self.home / ".claude" / "skills" / "session-ref" / "scripts" / "session_ref.py"
        _write(script, "# installed skill stub\n")
        settings = self.home / ".claude" / "settings.json"
        _write(settings, json.dumps({
            "model": "keep-me",
            "env": {"TAVILY_API_KEY": "tvly-secret-should-not-appear", "PLAIN_SETTING": "visible"},
        }))
        out = io.StringIO()
        with redirect_stdout(out):
            code = sr.main(["install-hooks", "--client", "claude", "--dry-run"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertNotIn("tvly-secret-should-not-appear", text)
        self.assertIn("[REDACTED]", text)
        self.assertIn("keep-me", text)
        self.assertIn("visible", text)
        data = json.loads(settings.read_text(encoding="utf-8"))
        self.assertNotIn("hooks", data)

    def test_index_persists_history_and_tracks_full_sync(self):
        self.sync()
        last_full = self.store.get_meta("last_full_sync")
        self.assertTrue(last_full)
        self.assertFalse(sr.full_sync_due(self.store))
        # index is a persistent SQLite database: reopening keeps history
        other = sr.Store()
        try:
            self.assertGreaterEqual(len(other.rows_by_key()), 10)
            self.assertTrue(other.messages("claude-code:c1"))
            self.assertEqual(other.get_meta("last_full_sync"), last_full)
            self.assertEqual(other.get_meta("last_sync"), self.store.get_meta("last_sync"))
        finally:
            other.close()
        self.sync(full=True)
        self.assertFalse(sr.full_sync_due(self.store))
        self.assertEqual(self.store.get_meta("last_full_sync") != last_full, True)

    def test_sync_lock_blocks_concurrent_sync(self):
        first = sr.acquire_sync_lock(wait=0.0)
        self.assertIsNotNone(first)
        try:
            self.assertIsNone(sr.acquire_sync_lock(wait=0.0))
        finally:
            first.release()
        second = sr.acquire_sync_lock(wait=0.0)
        self.assertIsNotNone(second)
        second.release()

    def test_maybe_sync_skips_when_lock_busy(self):
        lock = sr.acquire_sync_lock(wait=0.0)
        try:
            with mock.patch.object(sr, "run_sync") as run_sync:
                sr.maybe_sync(self.store, sr.build_parser().parse_args(["sync"]))
            self.assertFalse(run_sync.called)
        finally:
            lock.release()

    def test_session_start_schedules_async_full_sync_when_due(self):
        self.sync()
        self.store.set_meta("last_full_sync", "1")  # long ago: due
        with mock.patch.dict(os.environ, {"SESSION_REF_BACKGROUND": "1"}), \
                mock.patch.object(sr.subprocess, "Popen") as popen:
            raw = self._hook("claude", "SessionStart", {"source": "startup"})
        self.assertEqual(raw, "")
        self.assertEqual(popen.call_count, 1)
        cmd = popen.call_args[0][0]
        self.assertIn("sync", cmd)
        self.assertIn("--full", cmd)
        self.assertIn("--background", cmd)
        self.assertIn("-X", cmd)
        self.assertIn("utf8", cmd)
        self.assertIs(popen.call_args[1].get("stdout"), sr.subprocess.DEVNULL)

    def test_background_sync_skips_when_full_is_fresh(self):
        self.sync()
        with mock.patch.object(sr, "run_sync") as run_sync, redirect_stdout(io.StringIO()):
            code = sr.main(["sync", "--full", "--background"])
        self.assertEqual(code, 0)
        self.assertFalse(run_sync.called)
        self.store.set_meta("last_full_sync", "1")
        with mock.patch.object(sr, "run_sync") as run_sync, redirect_stdout(io.StringIO()):
            code = sr.main(["sync", "--full", "--background"])
        self.assertEqual(code, 0)
        self.assertTrue(run_sync.called)


class TestSessionRefRegression(SessionRefTestBase):
    def cli(self, *args, code=0):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(sr.main(list(args)), code)
        return out.getvalue()

    def data(self, *args, code=0):
        return json.loads(self.cli(*args, "--json", code=code))

    def add(self, sid, title, text="fixture"):
        p = self.home / ".claude/projects/proj-a" / (sid + ".jsonl")
        _jsonl(p, [{"type": "summary", "summary": title},
                   {"type": "user", "timestamp": "2026-12-25T12:00:00Z", "message": {"content": text}}])
        return p

    def hook(self, prompt, client="codex", **kwargs):
        payload = dict(prompt=prompt, lastUserInput=prompt, conversationId="c", **kwargs)
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
            return self.cli("hook", "--client", client)

    def test_legacy_index_rebuild_and_mask(self):
        import session_ref_store as storage
        target = self.root / "legacy"
        target.mkdir()
        con = sqlite3.connect(target / "index.db")
        con.executescript(storage.SCHEMA.replace("    title_folded TEXT NOT NULL DEFAULT '',", ""))
        con.executemany("insert into meta values (?,?)", [("schema_version","2"), ("last_full_sync","1")])
        con.execute("insert into tombstones values ('claude-code:old','claude-code','old',"
                    "'password=EXAMPLEVALUE12345',1,'source_deleted')")
        con.commit()
        con.close()
        db = sr.Store(target)
        try:
            self.assertFalse(db.get_meta("last_full_sync"))
            self.assertEqual(db.con.execute("select title from tombstones").fetchone()[0], "password=[REDACTED]")
            sr.run_sync(db)
            self.assertEqual(db.get_session("claude-code:c1")["title_folded"], "reviewsessionrefdesign")
        finally:
            db.close()

    def test_broken_config_is_preserved(self):
        cfg = self.home / ".claude/settings.json"
        for bad in ('{', '{"hooks":{"SessionStart":{"old":"handler"}}}'):
            _write(cfg, bad)
            self.cli("install-hooks", "--client", "claude", code=1)
            self.assertEqual(cfg.read_text(encoding="utf-8"), bad)
        _write(cfg, "{}")
        self.assertIn("-X utf8", self.cli("install-hooks", "--client", "claude", "--dry-run"))

    def test_partial_file_scan_and_recovery(self):
        broken = self.add("unreadable", "Keep this")
        removed = self.add("gone", "Gone")
        self.sync()
        removed.unlink()
        self.add("new", "New session")
        _write(broken, "{")
        result = self.sync(only=["claude-code"])[0]
        self.assertEqual((result["deleted"], result["new"]), (0, 1))
        self.assertTrue(self.store.get_session("claude-code:unreadable"))
        self.assertTrue(next(s for s in self.data("status")["sources"] if s["source"]=="claude-code")["warnings"])
        self.assertTrue(self.data("get", "claude-code:unreadable", code=3)["unavailable"])
        self.add("unreadable", "Recovered")
        self.assertEqual(self.sync(only=["claude-code"])[0]["deleted"], 1)
        self.assertEqual(self.store.get_session("claude-code:unreadable")["title"], "Recovered")

    def test_bounded_fuzzy_scoring(self):
        import session_ref_search as search
        for i in range(1000):
            self.store.upsert(dict(source="codex", session_id=str(i), title=f"Techne session ref project {i}"),
                              commit=False)
        self.store.con.commit()
        with mock.patch.object(search, "fuzzy_score", wraps=search.fuzzy_score) as score:
            self.assertTrue(sr.suggest_sessions(self.store, ["codex"], "techmee", fallback_recent=False))
            self.assertLessEqual(score.call_count, 64)

    def test_ag_cli_turn_and_unchanged_index(self):
        shutil.copytree(self.home / ".gemini/antigravity", self.home / ".gemini/antigravity-cli")
        self.sync()
        prompt = "@antigravity-cli:ag1"
        with mock.patch.object(self.store, "upsert") as upsert:
            self.assertEqual(sr.load_live_session(self.store, "antigravity-cli:ag1")["status"], "ok")
            upsert.assert_not_called()
        for turn, expected in [("a", True), ("a", False), ("b", True)]:
            self.assertEqual(bool(json.loads(self.hook(prompt, "antigravity", turnId=turn))["injectSteps"]), expected)

    def test_simultaneous_cold_hooks(self):
        processes = [subprocess.Popen([sys.executable, "-B", str(SCRIPTS / "session_ref.py"),
                                       "hook", "--client", "claude"], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(3)]
        try:
            for proc in processes:
                proc.stdin.write(b'{"prompt":"@claude-code:c1"}')
                proc.stdin.close()
            for proc in processes:
                self.assertEqual(proc.wait(timeout=15), 0, proc.stderr.read())
                self.assertIn("claude-code:c1", proc.stdout.read().decode())
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
                proc.stdout.close()
                proc.stderr.close()

    def test_partial_sync_and_scope(self):
        self.sync(only=["claude-code"])
        self.assertFalse(self.store.get_meta("last_full_sync"))
        self.assertTrue(self.data("search", "增量索引", "--source", "codex"))
        self.sync()
        self.assertEqual({r["source"] for r in self.data("timeline", "--source", "claude")}, {"claude-code"})
        self.assertEqual(set(self.data("projects", "--source", "claude")[0]["sources"]), {"claude-code"})
        for query, opt, value in [("Review", "--project", "missingproject"), ("Review", "--since", "2037-01-01"),
                                  ("codex:Review", "--source", "kiro"), ("claude", "--source", "codex")]:
            self.assertEqual(self.data("search", query, opt, value), [])
        hit = self.data("search", "Reviewsession 梳理", "--deep")[0]
        self.assertNotEqual(hit["match"], "fuzzy")
        self.assertEqual(sum(r["new"] for r in self.sync(full=True)), 0)

    def test_live_long_messages_and_cold_get(self):
        for size in (3999, 4000, 4001, 10000):
            body = "x" * (size - 3) + "END"
            self.add("long", "Long", body)
            msg = self.data("get", "claude-code:long", "--max-chars", "0")["messages"][0]
            self.assertEqual(msg["text"], body)
            self.assertIn("END", self.cli("get", "claude-code:long", "--max-chars", "0"))
            self.assertLessEqual(len(self.store.messages("claude-code:long")[0]["text"]), 4000)

    def test_redaction_and_tombstone(self):
        tag = "EXAMPLEVALUE12345"
        p = self.add("mask", "alpha password=" + tag, '{"token":"' + tag + '"}')
        self.sync()
        for data in (self.store.get_session("claude-code:mask"), self.store.messages("claude-code:mask"),
                     self.data("search", "alpha"), self.data("get", "claude-code:mask"), self.hook("@claude:alphax")):
            self.assertNotIn(tag, str(data))
        mirror = self.proj / ".chatref/other.md"
        _write(mirror, "---\nsession_ref: 1\nkey: claude-code:c1\n---\n")
        p.unlink()
        self.data("get", "claude-code:mask", "--cwd", str(self.proj), code=2)
        self.assertTrue(mirror.exists())
        self.assertNotIn(tag, str(self.data("get", "claude-code:mask", code=2)))
        self.add("mask", "Restored")
        self.assertEqual(self.data("get", "claude-code:mask")["title"], "Restored")

    def test_ref_roundtrip(self):
        self.add("d2", "c1")
        self.add("c9", "Review lunch")
        self.add("fold1", "Claude Code")
        self.add("fold2", "Claude Code usage")
        self.sync()
        self.assertIn('@"claude:Review session ref design"', self.cli("search", "Review session ref design"))
        for prompt in ('参考@"claude:Review session ref design"，继续', '@claude-code:c1'):
            self.assertIn("claude-code:c1", self.hook(prompt))
        self.assertNotIn("[session-ref ref=", self.hook("@claude:Review"))
        self.assertEqual(self.data("get", "claude:ClaudeCode")["key"], "claude-code:fold1")
        self.assertEqual(self.data("search", "claude:ClaudeCode")[0]["key"], "claude-code:fold1")

    def test_real_hook_pipes_and_writer(self):
        self.add("utf", "中文测试", "更新成功🙂")
        self.sync()
        self.add("utf", "中文测试", "实时更新成功🙂")
        lock = sr.acquire_sync_lock()
        try:
            self.store.con.execute("update sessions set last_seen=last_seen+1")
            for client in ("claude", "codex", "antigravity"):
                q = "参考@claude:中文测试，继续"
                payload = json.dumps(dict(prompt=q, lastUserInput=q, conversationId="x"), ensure_ascii=False)
                proc = subprocess.run([sys.executable, "-B", str(SCRIPTS / "session_ref.py"), "hook", "--client", client],
                                      env=dict(os.environ, PYTHONIOENCODING="gbk"), input=payload.encode(),
                                      capture_output=True, timeout=6)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("实时更新成功🙂", str(json.loads(proc.stdout.decode())))
        finally:
            self.store.con.rollback()
            lock.release()

    def test_parse_failures_keep_index(self):
        self.sync()
        for source, key, path, sql in [
            ("zcode", "s1", ".zcode/cli/db/db.sqlite", "ALTER TABLE message RENAME TO messages_v3"),
            ("opencode", "ocv2", ".local/share/opencode/opencode.db",
             "ALTER TABLE session_message RENAME COLUMN time_updated TO updated_at")]:
            con = sqlite3.connect(self.home / path)
            con.execute(sql)
            con.commit()
            con.close()
            result = self.sync(only=[source])[0]
            self.assertTrue(result["warnings"])
            self.assertEqual(result["deleted"], 0)
            self.assertEqual(sr.load_live_session(self.store, source+":"+key)["status"], "unavailable")
        for source, key, path in [("kiro", "k1", ".kiro/sessions/k1.json"),
                                  ("claude-code", "c1", ".claude/projects/proj-a/c1.jsonl")]:
            _write(self.home / path, "{")
            self.assertTrue(self.sync(only=[source])[0]["warnings"])
            self.assertTrue(self.store.messages(source+":"+key))
        self.assertEqual(self.store.con.execute("select count(*) from tombstones").fetchone()[0], 0)

    def test_wal_copy_failure_and_grok_update(self):
        self.sync()
        con = sqlite3.connect(self.home / ".grok/agent-host-daemon/sessions/g1/session.sqlite")
        try:
            con.execute("pragma journal_mode=wal")
            con.execute("pragma wal_autocheckpoint=0")
            for i in range(2):
                con.execute("insert into cursorDiskKV(key,value) values (?,?)",
                            ("agentKv:blob:new%d" % i,json.dumps(dict(role="assistant",content="added%d" % i))))
                con.commit()
                with mock.patch.object(shutil, "copy2", side_effect=PermissionError("denied")):
                    r = self.sync(only=["grok"])[0]
                    self.assertTrue(r["warnings"])
                    self.assertEqual(r["deleted"], 0)
                self.assertEqual(self.sync(only=["grok"])[0]["updated"], 1)
            self.assertIn("added1", str(self.store.messages("grok:g1")))
        finally:
            con.close()

    def test_codex_metadata_and_dsh_rotation(self):
        self.sync()
        root = self.home / ".codex"
        idx = root / "session_index.jsonl"
        sid = json.loads(idx.read_text(encoding="utf-8"))["id"]
        _jsonl(idx, [{"id": sid, "thread_name": "Renamed"}])
        self.sync(only=["codex"])
        self.assertEqual(self.store.get_session("codex:"+sid)["title"], "Renamed")
        path = next((root / "sessions").rglob("*.jsonl"))
        archived = root / "archived_sessions" / path.name
        path.rename(archived)
        self.assertNotIn(sid, self.hook("@codex:Renamed"))
        self.sync(only=["codex"])
        self.assertTrue(self.store.get_session("codex:"+sid)["archived"])
        archived.rename(path)
        self.sync(only=["codex"])
        self.assertFalse(self.store.get_session("codex:"+sid)["archived"])
        old = next((self.home / ".dsh").rglob("dsh1/session.v4.jsonl"))
        new = old.with_name("session.v5.jsonl")
        _write(new, old.read_text(encoding="utf-8")+json.dumps({"type":"session/title","data":{"title":"New"}})+"\n")
        self.assertEqual(self.data("get", "deepseek-harness:dsh1")["title"], "New")

    def test_ag_preview_snapshot_and_turns(self):
        base = self.home / ".gemini/antigravity"
        (base / "conversations/ag1.db").unlink()
        path = base / "conversation_summaries.db"
        con = sqlite3.connect(path)
        try:
            con.execute("pragma journal_mode=wal")
            con.execute("update conversation_summaries set preview='预览摘要 password=EXAMPLEVALUE12345'")
            con.execute("insert into conversation_summaries select 'ag2','Second',preview,step_count,last_modified_time,"
                        "workspace_uris,status,project_id,parent_conversation_id,nesting_depth,last_user_input_time "
                        "from conversation_summaries where conversation_id='ag1'")
            con.commit()
            with mock.patch.object(shutil, "copy2", wraps=shutil.copy2) as cp:
                self.sync()
                self.assertEqual(sum(c.args[0] == path for c in cp.call_args_list), 1)
            self.assertNotIn("EXAMPLEVALUE", self.store.get_session("antigravity-app:ag1")["summary"])
            for prompt, expected in [("@agy:Antigravity", True), ("@agy:Antigravity", False),
                                     ("普通对话", False), ("@agy:Antigravity", True)]:
                out = self.hook(prompt, "antigravity")
                self.assertEqual("预览摘要" in out, expected)
        finally:
            con.close()

    def test_empty_files_and_dsh_header_identity(self):
        _write(self.home / ".codex/sessions/empty.jsonl", "")
        # Empty 0-byte files must not poison full sync or deletion detection.
        _write(self.home / ".workbuddy/projects/proj-a/empty0.jsonl", "")
        _write(self.home / ".claude/projects/proj-a/empty0.jsonl", "")
        _write(self.home / ".cursor/projects/f-Project-a/agent-transcripts/empty0/empty0.jsonl", "")
        _jsonl(self.home / ".dsh/sessions/proj-a/empty-dsh/session.v1.jsonl", [
            {"type": "session", "id": "empty-dsh", "cwd": "F:/Project/a", "createdAt": 1796000000000},
        ])
        # DeepSeek session whose header id differs from parent folder name.
        _jsonl(self.home / ".dsh/sessions/proj-a/folder-name/session.v1.jsonl", [
            {"type": "session", "id": "custom-header-id", "cwd": "F:/Project/a", "createdAt": 1796000000000},
            {"type": "session/title", "seq": 1, "time": 1796000001000, "data": {"title": "DSH Custom ID"}},
        ])
        results = {r["source"]: r for r in self.sync()}
        self.assertEqual(results["workbuddy"]["warnings"], [])
        self.assertEqual(results["claude-code"]["warnings"], [])
        self.assertEqual(results["cursor"]["warnings"], [])
        self.assertEqual(results["codex"]["warnings"], [])
        self.assertTrue(self.store.get_meta("last_full_sync"))
        self.assertIsNone(self.store.get_session("deepseek-harness:empty-dsh"))
        self.assertTrue(self.store.get_session("deepseek-harness:custom-header-id"))
        # Second sync keeps custom-header-id unchanged without re-parsing.
        dsh_res = self.sync(only=["deepseek-harness"])[0]
        self.assertEqual((dsh_res["new"], dsh_res["updated"]), (0, 0))

    def test_kiro_independent_metadata(self):
        self.sync()
        # Kiro: adding a new session in sessions.json must not invalidate existing sessions.
        kdir = self.home / ".kiro/sessions"
        idx = json.loads((kdir / "sessions.json").read_text(encoding="utf-8"))
        idx.append({"sessionId": "k2", "title": "Kiro Second", "dateCreated": "1764400001000",
                    "workspaceDirectory": str(self.proj)})
        _write(kdir / "sessions.json", json.dumps(idx))
        _write(kdir / "k2.json", json.dumps({"history": [{"message": {"role": "user", "content": "hi"}}]}))
        k_res = self.sync(only=["kiro"])[0]
        self.assertEqual((k_res["new"], k_res["updated"], k_res["unchanged"]), (1, 0, 1))

    def test_grok_bad_meta_isolation(self):
        self.sync()
        # Grok: broken meta.json in one session does not abort syncing other sessions.
        bad_grok = self.home / ".grok/agent-host-daemon/sessions/g_bad"
        bad_grok.mkdir(parents=True, exist_ok=True)
        _write(bad_grok / "meta.json", "{broken")
        con = sqlite3.connect(bad_grok / "session.sqlite")
        con.execute("create table cursorDiskKV (key text, value text)")
        con.commit()
        con.close()
        g_res = self.sync(only=["grok"])[0]
        self.assertTrue(g_res["warnings"])
        self.assertEqual(g_res["unchanged"], 1)

    def test_trae_bad_memory_isolation(self):
        self.sync()
        # Trae: broken memory file in one session does not abort syncing other sessions.
        bad_trae = self.home / ".trae-cn/memory/projects/-f-Project-demo/20261204/session_memory_deadbeef.jsonl"
        _write(bad_trae, "{broken")
        t_res = self.sync(only=["trae"])[0]
        self.assertTrue(t_res["warnings"])
        self.assertEqual(t_res["unchanged"], 1)

    def test_local_date_filter(self):
        # Date filter uses local timezone consistently with fmt_time.
        self.assertEqual(ad.fmt_time(sr._parse_when("2026-12-29", False)), "2026-12-29 00:00")
        self.assertEqual(ad.fmt_time(sr._parse_when("2026-12-29", True)), "2026-12-29 23:59")

    def test_secret_formats(self):
        # Redaction: Base64/JWT Bearer, Google API key, bare JWT, PEM private key, without false positives.
        self.assertEqual(
            ad.redact("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc+def/ghi=="),
            "Authorization: Bearer [REDACTED]",
        )
        self.assertEqual(ad.redact("AIzaSyDummyGoogleApiKey1234567890abcd"), "[REDACTED]")
        self.assertEqual(
            ad.redact("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"),
            "[REDACTED]",
        )
        self.assertEqual(
            ad.redact("-----BEGIN RSA PRIVATE KEY-----\nabc123\n-----END RSA PRIVATE KEY-----"),
            "[REDACTED]",
        )
        self.assertEqual(ad.redact("token=512 password: None secret = True"), "token=512 password: None secret = True")

    def test_indexed_empty_is_not_deleted(self):
        self.sync()
        keys = ["claude-code:c1", "qoder:q1", "cursor:cur1", "workbuddy:wb1", "deepseek-harness:dsh1",
                "codex:11111111-1111-1111-1111-111111111111"]
        saved = {}
        for key in keys:
            path = Path(self.store.get_session(key)["source_path"])
            saved[path] = path.read_bytes()
            path.write_bytes(b"")
        for full in (False, True):
            self.assertFalse(sum(r["deleted"] for r in self.sync(full=full)))
            for key in keys:
                self.assertEqual(sr.load_live_session(self.store, key)["status"], "unavailable", key)
                self.assertTrue(self.store.messages(key))
        self.assertNotIn("[session-ref ref=", self.hook("@claude-code:c1"))
        self.assertEqual(self.store.con.execute("select count(*) from tombstones").fetchone()[0], 0)
        for path, content in saved.items():
            path.write_bytes(content)
        self.assertEqual(sum(r["new"] for r in self.sync()), 0)
        self.assertEqual(sr.load_live_session(self.store, keys[0])["status"], "ok")

    def test_empty_rotation_and_unrelated_deletion(self):
        self.sync()
        path = Path(self.store.get_session("deepseek-harness:dsh1")["source_path"])
        active = path.with_name("session.v5.jsonl")
        _jsonl(active, [{"type": "session", "id": "dsh1"}])
        other = Path(self.store.get_session("deepseek-harness:dshsub")["source_path"])
        other.unlink()
        self.assertEqual(self.sync(only=["deepseek-harness"])[0]["deleted"], 1)
        self.assertIsNone(self.store.get_session("deepseek-harness:dshsub"))
        self.assertTrue(self.store.get_session("deepseek-harness:dsh1"))
        self.assertEqual(sr.load_live_session(self.store, "deepseek-harness:dsh1")["status"], "unavailable")

    def test_short_numeric_password(self):
        for name in ("password", "passwd", "secret", "api_key", "access_token", "refresh_token", "PIN", "auth_token"):
            self.assertEqual(ad.redact(name + "=9876"), name + "=[REDACTED]")
        self.assertEqual(ad.redact("token=512"), "token=512")
        self.assertEqual(ad.redact("-----BEGIN PRIVATE KEY-----\npartial"), "[REDACTED]")
        path = self.add("numeric", "Test password=9876", "secret=9876")
        self.sync()
        for result in (self.data("search", "Test"), self.data("get", "claude-code:numeric"),
                       self.hook("@claude-code:numeric")):
            self.assertNotIn("password=9876", str(result))
            self.assertNotIn("secret=9876", str(result))
        path.unlink()
        self.sync()
        self.assertNotIn("password=9876", str(self.data("get", "claude-code:numeric", code=2)))

    def test_redaction_version_migrates_existing_v3(self):
        import session_ref_store as storage
        self.sync()
        con = self.store.con
        marker = "AIzaSyDummyGoogleApiKey1234567890abcd"
        con.execute("delete from meta where k='redaction_version'")
        con.execute("update sessions set title=?, title_folded=?, summary=? where key='claude-code:c1'",
                    (marker, marker.lower(), marker))
        con.execute("update messages set text=? where session_key='claude-code:c1'", (marker,))
        con.execute("insert into tombstones values ('claude-code:old','claude-code','old',?,1,'deleted')", (marker,))
        con.commit()
        reopened = sr.Store()
        try:
            self.assertEqual(reopened.get_meta("redaction_version"), str(storage.REDACTION_VERSION))
            self.assertTrue(reopened.get_session("claude-code:c1"))
            for table in ("sessions", "messages", "tombstones"):
                for row in con.execute("select * from " + table):
                    self.assertNotIn(marker.lower(), str(tuple(row)).lower())
        finally:
            reopened.close()

    def test_incremental_preserves_legacy_full_sync_time(self):
        self.sync()
        self.store.set_meta("last_full_sync", "1")
        self.store.con.execute("delete from meta where k in ('last_full_attempt', 'full_cycle_start')")
        self.store.con.commit()
        self.sync()
        self.assertEqual(self.store.get_meta("last_full_sync"), "1")
        self.assertTrue(sr.full_sync_due(self.store))

    def test_full_retry_cooldown_and_scope(self):
        self.sync()
        self.store.set_meta("last_full_sync", "1")
        broken = self.home / ".kiro/sessions/k1.json"
        old = broken.read_bytes()
        _write(broken, "{")
        self.sync(full=True)
        self.assertEqual(self.store.get_meta("last_full_sync"), "1")
        self.assertFalse(sr.full_sync_due(self.store))
        broken.write_bytes(old)
        with mock.patch.object(ad, "now_ms", return_value=ad.now_ms() + 3600_000):
            self.assertTrue(sr.full_sync_due(self.store))
            with mock.patch.object(ad.ClaudeCodeAdapter, "iter_sessions", side_effect=AssertionError("healthy source")) as scan:
                self.cli("sync", "--full", "--background")
                scan.assert_not_called()
            self.assertFalse(sr.full_sync_due(self.store))
            self.assertNotEqual(self.store.get_meta("last_full_sync"), "1")

    def test_message_budget_boundary(self):
        first = {"role": "user", "text": "a" * 80}
        budget = len("### 用户\n\n" + first["text"] + "\n")
        for size in (1, budget - 1, budget, budget + 1, budget + 2):
            self.assertLessEqual(len(sr._render_messages([first, first], size, None)), size)
            self.assertLessEqual(len(sr._render_messages([], size, None)), size)

    def test_hook_complete_envelopes(self):
        titles = [c * 140 for c in "ABC"]
        for title in titles:
            self.add(title[0], title, "long body " * 1000)
        self.sync()
        prompt = " ".join("@claude:" + title for title in titles)
        for budget in (6000, 700, 300, 60):
            with mock.patch("sys.stdin", io.StringIO(json.dumps({"prompt": prompt}))):
                out = self.cli("hook", "--client", "codex", "--max-chars", str(budget))
            ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
            self.assertLessEqual(len(ctx), budget)
            self.assertEqual(ctx.count("[session-ref ref="), ctx.count("[/session-ref]"))
            if budget == 6000:
                self.assertEqual(ctx.count("[/session-ref]"), 3)
            else:
                self.assertIn("省略", ctx)

    def test_ag_turn_claim_recovery(self):
        import session_ref_hook as hook
        self.sync()
        token = hook._turn_state("session", "message")
        self.assertTrue(token)
        self.assertIsNone(hook._turn_state("session", "message"))
        with mock.patch.object(ad, "now_ms", return_value=ad.now_ms() + 61000):
            retry = hook._turn_state("session", "message")
            self.assertTrue(retry)
            hook._turn_state("session", "message", token, False)
            self.assertIsNone(hook._turn_state("session", "message"))
            hook._turn_state("session", "message", retry, False)
            self.assertTrue(hook._turn_state("session", "message"))

    def test_ag_concurrent_turns(self):
        from concurrent.futures import ThreadPoolExecutor
        self.sync()
        def submit(cid):
            payload = {"lastUserInput": "@claude-code:c1", "conversationId": cid, "turnId": "round"}
            proc = subprocess.run([sys.executable, "-B", str(SCRIPTS / "session_ref.py"), "hook",
                                   "--client", "antigravity"], input=json.dumps(payload).encode(),
                                  capture_output=True, check=True, timeout=20)
            return bool(json.loads(proc.stdout)["injectSteps"])
        with ThreadPoolExecutor(max_workers=6) as pool:
            ids = ["a", "b", "a", "b", "c", "c"]
            self.assertEqual(sum(pool.map(submit, ids)), 3)
            self.assertFalse(any(pool.map(submit, set(ids))))

    def test_latest_duplicate_on_live_read(self):
        self.sync()
        old = Path(self.store.get_session("claude-code:c1")["source_path"])
        other = old.parents[1] / "other/c1.jsonl"
        _jsonl(other, [{"type":"user", "message":{"content":"new copy"}}])
        os.utime(old, (1600000000, 1600000000))
        os.utime(other, (1700000000, 1700000000))
        self.assertIn("new copy", str(self.data("get", "claude-code:c1")))
        self.assertEqual(Path(self.store.get_session("claude-code:c1")["source_path"]), other)

    def test_dsh_rotated_custom_id_isolated(self):
        root = self.home / ".dsh/sessions"
        path = root / "zz/folder/session.v4.jsonl"
        rows = [{"type":"session", "id":"header-id"}, {"type":"session/title","data":{"title":"before"}}]
        _jsonl(path, rows)
        self.sync()
        rows[-1]["data"]["title"] = "after"
        _jsonl(path.with_name("session.v5.jsonl"), rows)
        _write(root / "aa/bad/session.v5.jsonl", "{")
        self.assertEqual(self.data("get", "deepseek-harness:header-id")["title"], "after")

    def test_ag_fts_only_edit(self):
        path = self.home / ".gemini/antigravity/conversation_summaries.db"
        con = sqlite3.connect(path)
        try:
            con.execute("create table conversations_fts(conversation_id text,user_body text,agent_body text,"
                        "chunk_index int,archived int)")
            con.execute("insert into conversations_fts values ('ag1','question','first',0,0)")
            con.commit()
            self.sync()
            for operation, body in [("sync", "other"), ("get", "third")]:
                con.execute("update conversations_fts set agent_body=?", (body,))
                con.commit()
                if operation == "sync":
                    self.assertEqual(self.sync(only=["antigravity-app"])[0]["updated"], 1)
                else:
                    self.assertTrue(self.data("get", "antigravity-app:ag1")["index_updated"])
                self.assertIn(body, str(self.store.messages("antigravity-app:ag1")))
            self.assertEqual(self.sync(only=["antigravity-app"])[0]["unchanged"], 1)
        finally:
            con.close()

    def test_target_date_uses_local_rules(self):
        from datetime import datetime, timezone, timedelta
        # The current UTC offset must not be attached to a different local date.
        with mock.patch.object(sr, "datetime", wraps=datetime) as dt:
            dt.now.return_value = mock.Mock()
            dt.now.return_value.astimezone.return_value.tzinfo = timezone(timedelta(hours=-5))
            for month in (1, 7):
                day = datetime(2026, month, 1)
                self.assertEqual(sr._parse_when(str(day.date())), int(day.timestamp() * 1000))
                self.assertEqual(sr._parse_when(str(day.date()), True), int((day+timedelta(days=1)).timestamp()*1000)-1)


    def test_hook_unquoted_space_title_disambiguation(self):
        self.add("s1", "对 032-v0.2.0-version-design.md 技术方案进行评审，可以参考开源服务", "body-review")
        self.add("s2", "对 032-v0.2.0-version-design.md 实施验收记录", "body-accept")
        self.add("s3", "对当前项目新增的 session-ref 功能进行全面审查", "body-other")
        self.sync()
        # 1. Unquoted title with spaces uniquely recovered by trailing text
        raw = self.hook(
            "@claude:对 032-v0.2.0-version-design.md 技术方案进行评审，完成未完成的",
            client="antigravity",
        )
        msg = json.loads(raw)["injectSteps"][0]["ephemeralMessage"]
        self.assertIn('key="claude-code:s1"', msg)
        self.assertIn("body-review", msg)
        # 2. Tied prefix stays ambiguous, narrows candidates, and emits strict selection guidance
        raw = self.hook(
            "@claude:对 032-v0.2.0-version-design.md 看看",
            client="antigravity",
        )
        msg = json.loads(raw)["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("命中多个候选", msg)
        self.assertIn("不要自行猜测", msg)
        self.assertIn("claude-code:s1", msg)
        self.assertIn("claude-code:s2", msg)
        self.assertNotIn("claude-code:s3", msg)
        # 3. Unrelated trailing text keeps full ambiguity without guessing
        raw = self.hook("@claude:对 随便聊聊", client="antigravity")
        msg = json.loads(raw)["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("命中多个候选", msg)
        self.assertIn("claude-code:s3", msg)
        # 4. Explicitly quoted short title does not extend beyond quotes
        raw = self.hook(
            '@"claude:对" 032-v0.2.0-version-design.md 技术方案进行评审',
            client="antigravity",
        )
        msg = json.loads(raw)["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("命中多个候选", msg)
        self.assertNotIn("body-review", msg)


class SessionRefStorageHomeTests(unittest.TestCase):
    """Storage lives under ~/.techne and copies a pre-existing legacy index once."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="sr-home-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        home_patch = mock.patch("pathlib.Path.home", return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)
        env_patch = mock.patch.object(os, "environ", dict(os.environ))
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop("SESSION_REF_HOME", None)
        os.environ.pop("TECHNE_HOME", None)

    def _make_legacy(self, marker: str = "kept") -> Path:
        legacy = self.home / ".session-ref" / "index.db"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(legacy))
        try:
            con.execute("create table legacy_marker(v text)")
            con.execute("insert into legacy_marker values (?)", (marker,))
            con.commit()
        finally:
            con.close()
        return legacy

    def test_default_home_under_techne_with_env_overrides(self):
        self.assertEqual(sr_store.ref_home(), self.home / ".techne" / "session-ref")
        with mock.patch.dict(os.environ, {"TECHNE_HOME": str(self.root / "custom-root")}):
            self.assertEqual(sr_store.ref_home(), self.root / "custom-root" / "session-ref")
        with mock.patch.dict(os.environ, {"SESSION_REF_HOME": str(self.root / "explicit")}):
            self.assertEqual(sr_store.ref_home(), self.root / "explicit")

    def test_legacy_index_is_copied_not_moved(self):
        legacy = self._make_legacy("kept")
        store = sr_store.Store()
        self.addCleanup(store.close)
        self.assertEqual(store.db_path, self.home / ".techne" / "session-ref" / "index.db")
        self.assertTrue(store.db_path.is_file())
        self.assertTrue(legacy.is_file())
        marker = store.con.execute("select v from legacy_marker").fetchone()["v"]
        self.assertEqual(marker, "kept")
        # A later legacy edit must not overwrite the migrated copy.
        con = sqlite3.connect(str(legacy))
        try:
            con.execute("update legacy_marker set v='changed'")
            con.commit()
        finally:
            con.close()
        store.close()
        store2 = sr_store.Store()
        self.addCleanup(store2.close)
        self.assertEqual(store2.con.execute("select v from legacy_marker").fetchone()["v"], "kept")

    def test_explicit_home_does_not_import_legacy(self):
        self._make_legacy("legacy")
        custom = self.root / "explicit"
        with mock.patch.dict(os.environ, {"SESSION_REF_HOME": str(custom)}):
            store = sr_store.Store()
            self.addCleanup(store.close)
            self.assertEqual(store.db_path, custom / "index.db")
            tables = {r[0] for r in store.con.execute("select name from sqlite_master where type='table'")}
            self.assertNotIn("legacy_marker", tables)


if __name__ == "__main__":
    unittest.main()
