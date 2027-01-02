import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "skills/autopilot/scripts/checkpoint.py"
SNAPSHOT_SCRIPT = Path(__file__).resolve().parents[1] / "skills/autopilot/scripts/snapshot.py"
WORKTREE_SCRIPT = Path(__file__).resolve().parents[1] / "skills/maestro/scripts/worktree.py"


class Autopilot(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"
        self.root.mkdir()
        self.techne_home = Path(tmp.name) / "techne"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.pop("AUTOPILOT_HOME", None)
        self.env.update(
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            TECHNE_HOME=str(self.techne_home),
        )
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("commit", "--allow-empty", "-m", "base")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, env=self.env, stderr=subprocess.PIPE)

    def call(self, *args, ok=True, name="demo"):
        p = subprocess.run([sys.executable, "-B", "-X", "utf8", SCRIPT, name, *args],
                           cwd=self.root, env=self.env, capture_output=True)
        self.assertEqual(p.returncode, 0 if ok else 1, p.stderr)
        if ok:
            return json.loads(p.stdout)
        self.assertNotIn(b"Traceback", p.stderr)

    def test_recovery_and_budget(self):
        self.call("init", "--goal", "通过测试", "--limit", "2")
        self.call("init", "--goal", "reset", "--limit", "10", ok=False)
        self.call("begin", "--task", "T-1", "--revision", "1")
        self.call("begin", "--task", "T-1", "--revision", "2", ok=False)
        self.call("finish", "--revision", "2", "--outcome", "paused", "--evidence", "interrupted")
        self.call("resume", "--revision", "3", "--review", "verified")
        active = self.call("begin", "--task", "T-1", "--revision", "4")
        self.assertNotIn("evidence", active)
        state = self.call("finish", "--revision", "5", "--outcome", "progress", "--evidence", "partial")
        self.assertEqual((state["round"], state["status"]), (2, "limit"))
        self.call("resume", "--revision", "6", "--review", "retry", ok=False)
        self.assertEqual(self.git("status", "--porcelain"), b"")

    def test_stale_state_and_stalls(self):
        self.call("init", "--goal", "fix", "--limit", "5")
        self.git("checkout", "-b", "other")
        self.assertTrue(self.call("status")["baselineChanged"])
        self.call("begin", "--revision", "1", "--task", "fix", ok=False)
        self.call("resume", "--revision", "1", "--review", "checked branch")
        self.call("begin", "--revision", "1", "--task", "fix", ok=False)
        for revision in (2, 4):
            self.call("begin", "--revision", str(revision), "--task", "fix")
            self.call("finish", "--revision", str(revision + 1), "--outcome", "stalled", "--evidence", "same failure")
        self.assertEqual(self.call("status")["status"], "stuck")
        self.call("begin", "--revision", "6", "--task", "fix", ok=False)

    def test_done_and_bad_inputs(self):
        self.call("status", name="../bad", ok=False)
        self.call("init", "--goal", "fix", "--limit", "0", ok=False)
        self.call("init", "--goal", "fix", "--limit", "1")
        self.call("begin", "--revision", "1", "--task", "test")
        self.call("finish", "--revision", "2", "--outcome", "done", "--evidence", "", ok=False)
        state = self.call("finish", "--revision", "2", "--outcome", "done", "--evidence", "1 passed")
        self.assertEqual(state["status"], "done")
        self.call("resume", "--revision", "3", "--review", "retry", ok=False)

    def test_stuck_resume_and_dirty_status(self):
        self.call("init", "--goal", "fix bug", "--limit", "5")
        self.assertFalse(self.call("status")["dirty"])
        (self.root / "wip.txt").write_text("pending", encoding="utf-8")
        self.assertTrue(self.call("status")["dirty"])
        (self.root / "wip.txt").unlink()

        for revision in (1, 3):
            self.call("begin", "--revision", str(revision), "--task", "try")
            self.call("finish", "--revision", str(revision + 1), "--outcome", "stalled", "--evidence", "no change")
        self.assertEqual(self.call("status")["status"], "stuck")
        resumed = self.call("resume", "--revision", "5", "--review", "new hypothesis from user")
        self.assertEqual((resumed["status"], resumed["stalled"]), ("ready", 0))
        self.call("begin", "--revision", "6", "--task", "new approach")
        done = self.call("finish", "--revision", "7", "--outcome", "progress", "--evidence", "fixed")
        self.assertEqual(done["status"], "ready")

    def test_per_task_limits_and_isolated_stalls(self):
        self.call("init", "--goal", "shipyard list", "--limit", "6", "--task-limit", "2")
        # Task T-1 stalls twice -> only T-1 becomes stuck; run stays ready for T-2
        for rev in (1, 3):
            self.call("begin", "--revision", str(rev), "--task-id", "T-1", "--task", "work on T-1")
            self.call("finish", "--revision", str(rev + 1), "--outcome", "stalled", "--evidence", "fail")
        st = self.call("status")
        self.assertEqual(st["status"], "ready")
        self.assertEqual(st["tasks"]["T-1"]["status"], "stuck")
        self.call("begin", "--revision", "5", "--task-id", "T-1", "--task", "retry T-1", ok=False)
        # Task T-1 also hit taskLimit=2, so resume for T-1 is rejected
        self.call("resume", "--revision", "5", "--task-id", "T-1", "--review", "unblock", ok=False)

        # Independent Task T-2 can still proceed
        self.call("begin", "--revision", "5", "--task-id", "T-2", "--task", "work on T-2")
        s2 = self.call("finish", "--revision", "6", "--outcome", "progress", "--evidence", "T-2 ok")
        self.assertEqual(s2["tasks"]["T-2"]["rounds"], 1)
        self.assertEqual(s2["tasks"]["T-2"]["status"], "ready")

    def test_unified_read_only_snapshot(self):
        # Create an autopilot run with a stuck task
        self.call("init", "--goal", "unified", "--limit", "5", "--task-limit", "3")
        for rev in (1, 3):
            self.call("begin", "--revision", str(rev), "--task-id", "T-1", "--task", "step")
            self.call("finish", "--revision", str(rev + 1), "--outcome", "stalled", "--evidence", "err")

        # Create a maestro worktree
        wt_proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", WORKTREE_SCRIPT, "create", "T-9"],
            cwd=self.root, env=self.env, capture_output=True, check=True,
        )
        wt_info = json.loads(wt_proc.stdout)
        self.addCleanup(lambda: subprocess.run(
            ["git", "worktree", "remove", "--force", wt_info["worktree"]],
            cwd=self.root, env=self.env, capture_output=True,
        ))

        # Create a minimal shipyard project
        ship_dir = self.root / "docs" / "shipyard" / "demo"
        ship_dir.mkdir(parents=True)
        (ship_dir / "design.md").write_text(
            "| 当前阶段 | 实施 |\n| 项目状态 | 进行中 |\n| 设计进度 | 有效设计点已解决 1 / 1 |\n\n"
            '<a id="design-1"></a>\n\n### [x] 1. 核心\n',
            encoding="utf-8",
        )
        (ship_dir / "tasks.md").write_text(
            "| 项目阶段与状态 | 见 [设计](design.md) |\n| 清单状态 | 已确认 |\n"
            "| 确认依据与日期 | 2026-12-30 用户确认 |\n| 验收进度 | 有效任务完成 0 / 1（其中本地交付 0 / 1） |\n\n"
            '<a id="task-t-1"></a>\n\n### [ ] T-1 实现\n\n- 回链：[设计](design.md#design-1)\n\n'
            "**依赖**\n\n- 无\n\n**验收条件**\n\n单测通过\n",
            encoding="utf-8",
        )

        snap_proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", SNAPSHOT_SCRIPT, "--root", str(self.root), "--run", "demo"],
            cwd=self.root, env=self.env, capture_output=True, check=True,
        )
        snap = json.loads(snap_proc.stdout)
        self.assertTrue(snap["git"]["dirty"])
        self.assertEqual(len(snap["autopilot"]), 1)
        self.assertEqual(snap["autopilot"][0]["stuckTasks"], ["T-1"])
        self.assertEqual(len(snap["maestro"]), 1)
        self.assertEqual(snap["maestro"][0]["task"], "T-9")
        self.assertTrue(snap["maestro"][0]["exists"])
        self.assertEqual(snap["shipyard"]["projects"][0]["ready"], ["T-1"])
        self.assertTrue(any("stuck tasks" in w for w in snap["warnings"]))

        # Missing explicit --shipyard returns unavailable cleanly
        missing_proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", SNAPSHOT_SCRIPT, "--root", str(self.root),
             "--shipyard", str(self.root / "no-such-dir")],
            cwd=self.root, env=self.env, capture_output=True, check=True,
        )
        missing = json.loads(missing_proc.stdout)
        self.assertFalse(missing["shipyard"]["available"])

    def test_techne_home_storage_and_legacy_fallback(self):
        self.call("init", "--goal", "stored in techne", "--limit", "3", name="newrun")
        ap_root = self.techne_home / "autopilot"
        self.assertTrue(ap_root.is_dir())
        stored = list(ap_root.glob("*/newrun/00000001.json"))
        self.assertEqual(len(stored), 1)
        self.assertFalse((self.root / ".git" / "techne-autopilot" / "newrun").exists())

        # Legacy checkpoint under .git/techne-autopilot remains readable by status and snapshot
        head = self.git("rev-parse", "HEAD").decode("utf-8").strip()
        legacy_dir = self.root / ".git" / "techne-autopilot" / "legacyrun"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "00000001.json").write_text(
            json.dumps({
                "revision": 1, "goal": "legacy goal", "limit": 2, "round": 0,
                "stalled": 0, "status": "ready", "head": head, "branch": "main",
            }),
            encoding="utf-8",
        )
        st = self.call("status", name="legacyrun")
        self.assertEqual(st["goal"], "legacy goal")
        snap_proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", SNAPSHOT_SCRIPT, "--root", str(self.root)],
            cwd=self.root, env=self.env, capture_output=True, check=True,
        )
        run_names = {r["run"] for r in json.loads(snap_proc.stdout)["autopilot"]}
        self.assertEqual(run_names, {"newrun", "legacyrun"})
