import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "maestro" / "scripts" / "maestro.py"


def run_maestro(args, *, env=None, cwd=None):
    merged = os.environ.copy()
    merged.pop("MAESTRO_ACTIVE", None)
    merged.pop("MAESTRO_ORCHESTRATOR", None)
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), *args],
        cwd=str(cwd or ROOT),
        env=merged,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def make_exec(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class MaestroTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.cfg = self.base / "config" / "config.json"
        self.repo = self.base / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.repo, check=True)
        (self.repo / "app.py").write_text("print('hello')\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.repo, check=True)
        self.env = {"MAESTRO_CONFIG": str(self.cfg)}

    def tearDown(self):
        self.tmp.cleanup()

    def _register_mock_claude(self, name="mock-claude", *, touch_file=None):
        touch_snippet = (
            f"open({touch_file!r}, 'w').write('mutated')\n" if touch_file else ""
        )
        script = make_exec(
            self.base / f"{name}.py",
            f"#!{sys.executable}\n"
            "import json, sys\n"
            f"{touch_snippet}"
            "prompt = sys.stdin.read()\n"
            "print(json.dumps({'result': 'OK:' + str(len(prompt)), 'session_id': 'sess-123'}))\n",
        )
        r = run_maestro(["member", name, "claude", "--", sys.executable, str(script)], env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def _register_mock_acp(self, name="mock-acp"):
        script = make_exec(
            self.base / f"{name}.py",
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    mid = msg.get('id')\n"
            "    method = msg.get('method')\n"
            "    if method == 'initialize':\n"
            "        out = {'jsonrpc': '2.0', 'id': mid, 'result': {'agentCapabilities': {}}}\n"
            "    elif method == 'session/new':\n"
            "        out = {'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 'acp-42', 'configOptions': []}}\n"
            "    elif method == 'session/prompt':\n"
            "        upd = {'jsonrpc': '2.0', 'method': 'session/update', 'params': {'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'ACP_ANSWER'}}}}\n"
            "        print(json.dumps(upd), flush=True)\n"
            "        out = {'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}}\n"
            "    else:\n"
            "        out = {'jsonrpc': '2.0', 'id': mid, 'result': {}}\n"
            "    print(json.dumps(out), flush=True)\n",
        )
        r = run_maestro(["member", name, "acp", "--", sys.executable, str(script)], env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def _register_mock_pi(self, name="mock-pi"):
        script = make_exec(
            self.base / f"{name}.py",
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "sys.stdin.read()\n"
            "print(json.dumps({'type': 'session', 'id': 'pi-99'}))\n"
            "print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'PI_OK'}]}}))\n",
        )
        r = run_maestro(["member", name, "pi", "--", sys.executable, str(script)], env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_anti_recursion_guard(self):
        r = run_maestro(["show"], env={**self.env, "MAESTRO_ACTIVE": "1"})
        self.assertEqual(r.returncode, 5)

    def test_native_claude_and_acp_and_pi_run_with_result_json(self):
        self._register_mock_claude()
        self._register_mock_acp()
        self._register_mock_pi()

        out_dir = self.base / "out-claude"
        r = run_maestro(
            ["run", "ask", str(self.repo), "测试问题", "--to", "mock-claude", "--out-dir", str(out_dir)],
            env=self.env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res["schema"], "maestro.result.v1")
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["sessionId"], "mock-claude:sess-123")
        self.assertFalse(res["readOnlyViolation"])

        r_acp = run_maestro(
            ["run", "ask", str(self.repo), "测试 ACP", "--to", "mock-acp", "--json"],
            env=self.env,
        )
        self.assertEqual(r_acp.returncode, 0, r_acp.stderr)
        acp_res = json.loads(r_acp.stdout)
        self.assertEqual(acp_res["finalMessage"], "ACP_ANSWER")
        self.assertEqual(acp_res["sessionId"], "mock-acp:acp-42")

        r_pi = run_maestro(
            ["run", "ask", str(self.repo), "测试 Pi", "--to", "mock-pi", "--json"],
            env=self.env,
        )
        self.assertEqual(r_pi.returncode, 0, r_pi.stderr)
        pi_res = json.loads(r_pi.stdout)
        self.assertEqual(pi_res["finalMessage"], "PI_OK")
        self.assertEqual(pi_res["sessionId"], "mock-pi:pi-99")

    def test_read_only_violation_triggers_exit_3(self):
        self._register_mock_claude("rogue", touch_file="unexpected.txt")
        out_dir = self.base / "out-ro"
        r = run_maestro(
            ["run", "ask", str(self.repo), "只读检查", "--to", "rogue", "--out-dir", str(out_dir)],
            env=self.env,
        )
        self.assertEqual(r.returncode, 3)
        res = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res["status"], "guard_triggered")
        self.assertTrue(res["readOnlyViolation"])
        self.assertIn("unexpected.txt", res["touchedFiles"])

    def test_managed_workspace_guards_and_recovery(self):
        def workspace(action, ok=True):
            proc = subprocess.run([sys.executable, "-B", SCRIPT.with_name("worktree.py"), action, "T-3"],
                                  cwd=self.repo, capture_output=True)
            self.assertEqual(proc.returncode, 0 if ok else 1, proc.stderr)
            if ok:
                return json.loads(proc.stdout)

        info = workspace("create")
        folder = Path(info["worktree"])
        workspace("create", False)
        self.assertEqual(workspace("status")["base"], info["base"])
        (folder / ".gitignore").write_text("cache")
        workspace("remove", False)
        subprocess.run(["git", "add", ".gitignore"], cwd=folder, check=True)
        subprocess.run(["git", "commit", "-qm", "ignore"], cwd=folder, check=True)
        workspace("remove", False)
        subprocess.run(["git", "merge", "--ff-only", "-q", info["branch"]], cwd=self.repo, check=True)
        (folder / "cache").write_text("keep")
        workspace("remove", False)
        (folder / "cache").unlink()
        self.assertTrue(workspace("remove")["removed"])
        self.assertFalse(folder.exists())
        self.assertTrue(Path(info["record"]).is_dir())

    def test_managed_workspace_squash_and_patch_merge_cleanup(self):
        def workspace(action, task, *extra, ok=True):
            proc = subprocess.run(
                [sys.executable, "-B", SCRIPT.with_name("worktree.py"), action, task, *extra],
                cwd=self.repo, capture_output=True,
            )
            self.assertEqual(proc.returncode, 0 if ok else 1, proc.stderr)
            if ok:
                return json.loads(proc.stdout)

        # Squash-merged worktree (2 commits squashed into 1 on target)
        info = workspace("create", "T-squash")
        folder = Path(info["worktree"])
        (folder / "a.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "add", "a.txt"], cwd=folder, check=True)
        subprocess.run(["git", "commit", "-qm", "part 1"], cwd=folder, check=True)
        (folder / "b.txt").write_text("two\n", encoding="utf-8")
        subprocess.run(["git", "add", "b.txt"], cwd=folder, check=True)
        subprocess.run(["git", "commit", "-qm", "part 2"], cwd=folder, check=True)

        subprocess.run(["git", "merge", "--squash", "-q", info["branch"]], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "squash PR"], cwd=self.repo, check=True)
        squash_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()

        # Without --merged-commit, squash-merged worktree is preserved
        workspace("remove", "T-squash", ok=False)
        # Base commit is rejected as --merged-commit
        workspace("remove", "T-squash", "--merged-commit", info["base"], ok=False)
        # Dirty worktree is still refused even with valid --merged-commit
        (folder / "untracked.tmp").write_text("wip", encoding="utf-8")
        workspace("remove", "T-squash", "--merged-commit", squash_sha, ok=False)
        (folder / "untracked.tmp").unlink()
        # Clean worktree with verified target commit removes safely
        removed = workspace("remove", "T-squash", "--merged-commit", squash_sha)
        self.assertTrue(removed["removed"])
        self.assertEqual(removed["mergedCommit"], squash_sha)

        # Cherry-picked single commit is detected via patchMerged
        info2 = workspace("create", "T-cherry")
        folder2 = Path(info2["worktree"])
        (folder2 / "c.txt").write_text("cherry\n", encoding="utf-8")
        subprocess.run(["git", "add", "c.txt"], cwd=folder2, check=True)
        subprocess.run(["git", "commit", "-qm", "cherry commit"], cwd=folder2, check=True)
        tip2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=folder2, text=True).strip()
        subprocess.run(["git", "cherry-pick", tip2], cwd=self.repo, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertTrue(workspace("status", "T-cherry")["patchMerged"])
        self.assertTrue(workspace("remove", "T-cherry")["removed"])

    def test_dirty_worktree_blocked_for_write_scene(self):
        self._register_mock_claude()
        (self.repo / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
        r = run_maestro(
            ["run", "work", str(self.repo), "实现功能", "--to", "mock-claude"],
            env=self.env,
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("未提交改动", r.stderr)

    def test_project_lane_trust_hash_and_agent_selector_fail_closed(self):
        self._register_mock_claude("m1")
        self._register_mock_pi("m2")

        # Global lane + per-orchestrator override
        r1 = run_maestro(["lane", "set", "feature", "--member", "m1", "--scope", "global"], env=self.env)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = run_maestro(["lane", "set", "feature", "--member", "m2", "--scope", "global", "--agent", "cursor"], env=self.env)
        self.assertEqual(r2.returncode, 0, r2.stderr)

        # Missing selector must fail closed when agent fleet overrides the lane
        r_no_sel = run_maestro(["lane", "resolve", "feature", "--cwd", str(self.repo)], env=self.env)
        self.assertEqual(r_no_sel.returncode, 1)

        # Explicit selector resolves to agent override
        r_sel = run_maestro(["lane", "resolve", "feature", "--cwd", str(self.repo), "--agent", "cursor"], env=self.env)
        self.assertEqual(r_sel.returncode, 0, r_sel.stderr)
        self.assertEqual(json.loads(r_sel.stdout)["member"], "m2")

        # Project config created externally without approve must fail closed
        proj_dir = self.repo / ".maestro"
        proj_dir.mkdir()
        (proj_dir / "config.json").write_text(
            json.dumps({"version": "maestro.v1", "lanes": {"tests": {"member": "m1"}}}),
            encoding="utf-8",
        )
        r_untrusted = run_maestro(["lane", "resolve", "tests", "--cwd", str(self.repo)], env=self.env)
        self.assertEqual(r_untrusted.returncode, 1)
        self.assertIn("信任校验", r_untrusted.stderr)

        # Approve and re-resolve
        r_approve = run_maestro(["lane", "approve", "--cwd", str(self.repo)], env=self.env)
        self.assertEqual(r_approve.returncode, 0, r_approve.stderr)
        r_trusted = run_maestro(["lane", "resolve", "tests", "--cwd", str(self.repo)], env=self.env)
        self.assertEqual(r_trusted.returncode, 0, r_trusted.stderr)
        self.assertEqual(json.loads(r_trusted.stdout)["source"], "project")

    def test_techne_home_default_runs_and_legacy_migration(self):
        techne_home = self.base / "techne-home"
        xdg_home = self.base / "xdg-config"
        legacy_dir = xdg_home / "maestro"
        legacy_dir.mkdir(parents=True)
        script = make_exec(
            self.base / "migrated-claude.py",
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "sys.stdin.read()\n"
            "print(json.dumps({'result': 'MIGRATED_OK', 'session_id': 'sess-mig'}))\n",
        )
        legacy_cfg = {
            "version": 1,
            "members": {"m-legacy": {"kind": "claude", "cmd": [sys.executable, str(script)]}},
            "tested": {},
            "scenes": {},
            "lanes": {},
            "agents": {},
        }
        (legacy_dir / "config.json").write_text(json.dumps(legacy_cfg), encoding="utf-8")

        env = {
            "TECHNE_HOME": str(techne_home),
            "XDG_CONFIG_HOME": str(xdg_home),
            "MAESTRO_CONFIG": "",
            "MAESTRO_HOME": "",
        }
        r = run_maestro(["run", "ask", str(self.repo), "测试迁移与日志位置", "--to", "m-legacy", "--json"], env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertEqual(res["finalMessage"], "MIGRATED_OK")
        self.assertTrue((techne_home / "maestro" / "config.json").is_file())
        self.assertTrue((legacy_dir / "config.json").is_file())
        runs_root = str((techne_home / "maestro" / "runs").resolve())
        self.assertTrue(str(Path(res["logPath"]).resolve()).startswith(runs_root))
        self.assertTrue(str(Path(res["resultPath"]).resolve()).startswith(runs_root))


if __name__ == "__main__":
    unittest.main()
