import io
import json
import os
import sqlite3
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


def _write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _jsonl(path: Path, rows):
    _write(path, "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")


def _pb_text(text: str) -> bytes:
    b = text.encode("utf-8")
    # field 1, wire type 2; length supports <128 bytes fixture text
    return b"\x0a" + bytes([len(b)]) + b


class SessionRefTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="session-ref-test-")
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
        })
        self.env_patch.start()
        for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "QODER_HOME", "WORKBUDDY_HOME",
                    "KIRO_HOME", "GROK_HOME", "ZCODE_HOME", "TRAE_HOME", "TRAE_CN_HOME",
                    "CURSOR_HOME", "GEMINI_HOME", "ANTIGRAVITY_CONFIG_DIR"):
            os.environ.pop(key, None)
        self.store = sr.Store()
        self._build_fixtures()

    def tearDown(self):
        self.store.close()
        self.env_patch.stop()
        self._tmp.cleanup()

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
        # Trae memory digest
        slug = "-" + str(self.proj).replace(":", "").replace("\\", "-").replace("/", "-").lstrip("-")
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
        self.assertIn("@claude:Review session ref design", out.getvalue())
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
                    "zcode", "trae", "cursor", "antigravity-app"):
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


if __name__ == "__main__":
    unittest.main()
