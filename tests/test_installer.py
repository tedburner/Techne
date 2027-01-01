"""Integration tests use disposable client directories and no network."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]


class Installer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home 空格"
        self.home.mkdir()
        self.env = os.environ.copy()
        for key in ("GEMINI_HOME", "ANTIGRAVITY_CONFIG_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME",
                    "SESSION_REF_HOME_DIR", "PYTHONHOME", "PYTHONPATH"):
            self.env.pop(key, None)
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home), PYTHONUTF8="1",
                        PYTHONDONTWRITEBYTECODE="1")
        self.codex = self.home / ".codex"
        self.skill = self.home / ".agents/skills/session-ref"
        self.hooks = self.codex / "hooks.json"
        self.manifest = self.home / ".techne/manifest.json"
        self.command = [sys.executable, "-B", str(ROOT / "scripts/installer.py")]

    def cli(self, *args, code=0, apply=False):
        cmd = self.command + list(args) + ["--json"]
        if apply:
            cmd.append("--yes")
        result = subprocess.run(cmd, env=self.env, cwd=self.home, stdin=subprocess.DEVNULL,
                                capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        return json.loads(result.stdout)

    def test_autopilot_and_companions_across_clients(self):
        names = ["autopilot", "shipyard", "maestro", "git-commit"]
        args = ["--harness", "claude", "codex", "antigravity", "--skills", *names]
        self.cli(*args, apply=True)
        for folder in (self.home / ".claude/skills", self.home / ".agents/skills",
                       self.home / ".gemini/config/skills"):
            for name in names:
                self.assertTrue((folder / name / "SKILL.md").is_file())
            for rel in ("agents/openai.yaml", "references/checkpoints.md", "scripts/checkpoint.py"):
                self.assertEqual((folder / "autopilot" / rel).read_bytes(),
                                 (ROOT / "skills/autopilot" / rel).read_bytes())
        self.cli("--uninstall", "--harness", "codex", "--skills", *names, apply=True)
        self.assertTrue((self.home / ".gemini/config/skills/autopilot/SKILL.md").is_file())
        self.cli("--uninstall", apply=True)
        self.assertFalse((self.home / ".gemini/config/skills/autopilot").exists())

    def test_read_only_and_confirmation(self):
        self.cli("--detect")
        self.cli("--status")
        self.cli("--harness", "codex", "--skills", "session-ref", "--hooks", "--dry-run")
        self.cli("--harness", "codex", "--skills", "session-ref", code=2)
        self.cli("--harness", "codex", "--skills", "../rules", apply=True, code=2)
        self.cli("--harness", "codex", "--hooks", "claude", apply=True, code=2)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_detect_lists_components_in_text_and_json(self):
        expected = self.cli("--detect")
        proc = subprocess.run([*self.command, "--detect"], env=self.env, cwd=self.home,
                              capture_output=True, encoding="utf-8", check=True, timeout=30)
        for name in expected["skills"] + expected["rules"]:
            self.assertIn(name, proc.stdout)

    def test_release_argument_errors_are_json(self):
        self.command = [sys.executable, "-B", str(ROOT / "scripts/install_release.py")]
        for args in ([], ["--version", "bad", "--sha256", "0" * 64],
                     ["--version", "1.0.0", "--sha256", "bad"]):
            self.assertIn("error", self.cli(*args, code=2))

    def test_interactive_all_targets(self):
        for folder in (self.home / ".claude", self.home / ".gemini/config", self.codex):
            folder.mkdir(parents=True)
        code = """
import sys
from unittest.mock import patch
import installer
with patch.object(sys.stdin, "isatty", return_value=True):
    sys.exit(installer.main())
"""
        for confirmation in ("n", "y"):
            proc = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT / "scripts",
                                  input=f"all\nall\nall\n2\n{confirmation}\n", env=self.env,
                                  capture_output=True, encoding="utf-8", timeout=40)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(self.manifest.exists(), confirmation == "y")
        status = self.cli("--status")
        count = len(list((ROOT / "skills").glob("*/SKILL.md")))
        rules = len(list((ROOT / "rules").glob("*.md")))
        self.assertEqual(len(status["actions"]), 3 * (count + rules) + 1)
        self.assertEqual({a["action"] for a in status["actions"]}, {"installed"})
        self.assertTrue(self.hooks.exists())
        self.cli("--uninstall", apply=True)
        self.assertFalse(self.cli("--status")["actions"])

    def test_multi_client_selective_hooks_roundtrip(self):
        args = ["--harness", "codex", "claude-code", "--skills", "session-ref", "--hooks", "codex"]
        self.cli(*args, apply=True)
        self.assertTrue((self.home / ".claude/skills/session-ref/SKILL.md").is_file())
        self.assertTrue((self.skill / "scripts/session_ref_sources/claude.py").is_file())
        self.assertFalse((self.home / ".claude/settings.json").exists())
        self.assertFalse((self.home / ".gemini").exists())
        self.assertIn(self.skill.as_posix(), self.hooks.read_text(encoding="utf-8"))
        original = self.manifest.read_bytes()
        self.cli(*args, apply=True)
        self.assertEqual(self.manifest.read_bytes(), original)
        self.cli("--update", apply=True)
        self.cli("--uninstall", "--harness", "codex", apply=True)
        self.assertFalse(self.skill.exists())
        self.assertTrue((self.home / ".claude/skills/session-ref/SKILL.md").exists())
        self.assertFalse(self.hooks.exists() and "session_ref.py" in self.hooks.read_text(encoding="utf-8"))
        self.cli("--uninstall", apply=True)
        self.cli("--uninstall", apply=True)

    def test_shared_skill_dependency(self):
        self.cli("--harness", "codex", "--skills", "session-ref", apply=True)
        self.cli("--harness", "antigravity", "--hooks", apply=True)
        config = self.home / ".gemini/config/hooks.json"
        self.assertIn(self.skill.as_posix(), config.read_text(encoding="utf-8"))
        before = config.read_bytes()
        result = self.cli("--uninstall", "--harness", "antigravity", "--skills", "session-ref", apply=True)
        self.assertEqual(result["actions"], [])
        self.assertEqual(config.read_bytes(), before)
        self.cli("--harness", "antigravity", "--skills", "session-ref", apply=True)
        result = self.cli("--uninstall", "--harness", "antigravity", "--skills", "session-ref", apply=True)
        self.assertEqual([a["item"] for a in result["actions"]], ["antigravity/skill/session-ref"])
        self.assertEqual(config.read_bytes(), before)
        self.cli("--uninstall", "--harness", "codex", apply=True, code=1)
        self.assertTrue(self.skill.exists())
        self.cli("--uninstall", "--harness", "antigravity", "--hooks", apply=True)
        self.cli("--uninstall", "--harness", "codex", apply=True)
        self.assertFalse(self.skill.exists())

    def test_conflicts_and_user_changes(self):
        self.skill.mkdir(parents=True)
        user = self.skill / "SKILL.md"
        user.write_bytes(b"user")
        args = ["--harness", "claude", "codex", "--skills", "session-ref"]
        self.cli(*args, apply=True, code=1)
        self.assertFalse((self.home / ".claude").exists())
        self.assertEqual(user.read_bytes(), b"user")
        user.unlink()
        self.skill.rmdir()
        self.cli(*args, apply=True)
        user.write_bytes(b"customized")
        self.assertIn("modified", str(self.cli("--status")))
        for mode in ("--update", "--uninstall"):
            self.cli(mode, apply=True, code=1)
            self.assertEqual(user.read_bytes(), b"customized")
        shutil.copyfile(ROOT / "skills/session-ref/SKILL.md", user)
        extra = self.skill / "notes.txt"
        extra.write_bytes(b"my notes")
        self.cli("--uninstall", apply=True)
        self.assertEqual(extra.read_bytes(), b"my notes")

    def test_rules_and_config_coexist(self):
        self.codex.mkdir()
        agents = self.codex / "AGENTS.md"
        agents.write_bytes(b"my text\r\n")
        self.hooks.write_text('{"secret":"hidden","hooks":{"Other":[1]}}', encoding="utf-8")
        args = ["--harness", "codex", "antigravity", "claude", "--skills", "session-ref",
                "--rules", "--hooks"]
        for _ in range(2):
            self.assertNotIn("hidden", str(self.cli(*args, apply=True)))
        self.assertNotIn("hidden", self.manifest.read_text(encoding="utf-8"))
        self.assertEqual(agents.read_bytes().count(b"my-skills:rule:anti-patterns:start"), 1)
        self.assertTrue((self.home / ".gemini/config/rules/anti-patterns.md").exists())
        self.assertTrue((self.home / ".claude/rules/anti-patterns.md").exists())
        with agents.open("ab") as f:
            f.write(b"other text\n")
        self.cli("--uninstall", apply=True)
        self.assertEqual(agents.read_bytes(), b"my text\r\nother text\n")
        self.assertEqual(json.loads(self.hooks.read_bytes()), {"secret":"hidden", "hooks":{"Other":[1]}})

    def test_rule_roundtrip_preserves_missing_final_newline(self):
        self.codex.mkdir()
        agents = self.codex / "AGENTS.md"
        original = b"project\r\nnotes"
        agents.write_bytes(original)
        self.cli("--harness", "codex", "--rules", apply=True)
        self.cli("--harness", "codex", "--rules", "--uninstall", apply=True)
        self.assertEqual(agents.read_bytes(), original)

    def legacy_routing(self):
        """Seed a pre-rename manifest, including a Codex block between user text."""
        items = {}
        for client, directory in (("claude", ".claude/rules"), ("antigravity", ".gemini/config/rules"),
                                  ("codex", ".codex")):
            folder = self.home / directory
            folder.mkdir(parents=True)
            data = b"# My Skills Routing\n"
            path = folder / "my-skills-routing.md"
            if client == "codex":
                path = folder / "AGENTS.md"
                data = (b"<!-- my-skills:rule:my-skills-routing:start -->\r\n# My Skills Routing\r\n"
                        b"<!-- my-skills:rule:my-skills-routing:end -->")
                path.write_bytes(b"before\r\n" + data + b"\r\nafter")
            else:
                path.write_bytes(data)
            items[f"{client}/rule/my-skills-routing"] = dict(
                path=str(path), version="1.0.0", hash=hashlib.sha256(data).hexdigest())
        self.manifest.parent.mkdir()
        self.manifest.write_bytes(json.dumps(dict(format=1, items=items)).encode())

    def test_routing_rename_roundtrip(self):
        self.legacy_routing()
        original = self.manifest.read_bytes()
        args = ["--update", "--rules", "skill-routing"]
        preview = self.cli(*args, "--dry-run")
        self.assertEqual([a["action"] for a in preview["actions"]], ["migrate"] * 3)
        self.assertEqual(len(self.cli("--status", "--rules", "skill-routing")["actions"]), 3)
        self.assertEqual(self.manifest.read_bytes(), original)
        self.cli("--harness", "codex", "--rules", "my-skills-routing", "skill-routing", apply=True)
        self.assertEqual(len(self.cli("--status", "--rules", "my-skills-routing")["actions"]), 3)
        result = self.cli("--update", apply=True)
        self.assertEqual([a["action"] for a in result["actions"]], ["migrate", "migrate", "keep"])
        source = (ROOT / "rules/skill-routing.md").read_bytes()
        for base in (self.home / ".claude/rules", self.home / ".gemini/config/rules"):
            self.assertFalse((base / "my-skills-routing.md").exists())
            self.assertEqual((base / "skill-routing.md").read_bytes(), source)
        agents = self.codex / "AGENTS.md"
        content = agents.read_bytes()
        self.assertTrue(content.startswith(b"before\r\n<!-- my-skills:rule:skill-routing:start -->\r\n"))
        self.assertTrue(content.endswith(b"<!-- my-skills:rule:skill-routing:end -->\r\nafter"))
        self.assertNotIn(b"my-skills-routing", content + self.manifest.read_bytes())
        self.assertEqual([a["action"] for a in self.cli(*args, apply=True)["actions"]], ["keep"] * 3)
        self.cli("--uninstall", "--rules", "my-skills-routing", apply=True)
        self.assertEqual(agents.read_bytes(), b"before\r\nafter")
        self.assertFalse(self.cli("--status")["actions"])

    def test_routing_rename_conflicts_block_entire_batch(self):
        self.legacy_routing()
        old = self.home / ".claude/rules/my-skills-routing.md"
        new = old.with_name("skill-routing.md")
        agents = self.codex / "AGENTS.md"
        original = self.manifest.read_bytes()
        for path, extra in ((new, b"unmanaged"), (old, b"custom"),
                            (agents, b"<!-- my-skills:rule:skill-routing:start -->")):
            before = path.read_bytes() if path.exists() else None
            path.write_bytes((before or b"") + extra)
            self.cli("--update", "--rules", "my-skills-routing", apply=True, code=1)
            self.assertEqual(self.manifest.read_bytes(), original)
            self.assertEqual(path.read_bytes(), (before or b"") + extra)
            self.assertTrue((self.home / ".gemini/config/rules/my-skills-routing.md").exists())
            if before is None:
                path.unlink()
            else:
                path.write_bytes(before)
        self.manifest.unlink()
        self.cli("--harness", "claude", "codex", "--rules", "skill-routing", apply=True, code=1)
        self.assertFalse(new.exists())
        self.assertFalse(self.manifest.exists())

    def test_invalid_or_modified_hooks_block_changes(self):
        self.codex.mkdir()
        self.hooks.write_bytes(b"{")
        args = ["--harness", "codex", "--skills", "session-ref", "--hooks"]
        self.cli(*args, apply=True, code=1)
        self.assertFalse(self.skill.exists())
        self.hooks.unlink()
        self.cli(*args, apply=True)
        changed = self.hooks.read_bytes().replace(b'"timeout": 30', b'"timeout": 47')
        self.hooks.write_bytes(changed)
        self.cli("--uninstall", apply=True, code=1)
        self.assertEqual(self.hooks.read_bytes(), changed)
        self.assertTrue(self.skill.exists())

    def test_detect_all_rules_only_and_custom_home(self):
        self.env.update(CLAUDE_CONFIG_DIR=str(self.home / "custom"), PATH="")
        (self.home / "custom").mkdir()
        self.cli("--harness", "all", "--rules", "anti-patterns", apply=True)
        self.assertTrue((self.home / "custom/rules/anti-patterns.md").is_file())
        self.assertFalse((self.home / "custom/skills").exists())
        self.assertFalse(self.codex.exists())
        self.assertFalse((self.home / ".gemini").exists())

    def test_usage_standalone_install_and_uninstall(self):
        args = ["--harness", "codex", "--skills", "token-usage"]
        self.cli(*args, apply=True)
        usage = self.skill.parent / "token-usage"
        self.assertFalse(self.skill.exists())
        for name in ("scripts/techne_sources.py", "web/app.js", "references/pricing.json"):
            self.assertTrue((usage / name).is_file())
        proc = subprocess.run([sys.executable, "-B", str(usage / "scripts/token_usage.py"),
                               "report", "--no-sync", "--by", "skill", "--json"],
                              cwd=self.home, capture_output=True, check=True,
                              env=dict(self.env, TOKEN_USAGE_HOME=str(self.home / "usage")))
        self.assertEqual(json.loads(proc.stdout)["skills"], [])
        self.cli("--uninstall", *args, apply=True)
        self.assertFalse(usage.exists())
        self.assertTrue((self.home / "usage/usage.db").is_file())

    def test_release_install_update_and_integrity(self):
        archive = self.home.parent / "release.zip"
        subprocess.run([sys.executable, "-B", str(ROOT / "scripts/package_skills.py"),
                        "--output", str(archive)], check=True, capture_output=True)
        version = (ROOT / "VERSION").read_text().strip()
        checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
        release = [sys.executable, "-B", str(ROOT / "scripts/install_release.py"),
                   "--archive", str(archive), "--version", version]
        self.command = release + ["--sha256", "0" * 64]
        self.cli("--harness", "codex", "--skills", "session-ref", apply=True, code=1)
        self.assertFalse(self.skill.exists())
        self.command = release + ["--sha256", checksum]
        self.cli("--harness", "codex", "--skills", "session-ref", "--hooks", apply=True)
        unpacked = self.home.parent / "new version"
        with zipfile.ZipFile(archive) as z:
            for name in ("install.sh", "install.ps1", "uninstall.sh", "uninstall.ps1",
                         "scripts/installer.py", "scripts/install_release.py"):
                self.assertIn(name, z.namelist())
            z.extractall(unpacked)
        self.command = [sys.executable, "-B", str(unpacked / "scripts/installer.py")]
        src = unpacked / "skills/session-ref"
        (src / "SKILL.md").write_bytes(b"updated")
        (src / "references/design.md").unlink()
        (src / "extra.md").write_bytes(b"new")
        (self.skill / "notes.md").write_bytes(b"mine")
        self.cli("--update", apply=True)
        self.assertEqual((self.skill / "SKILL.md").read_bytes(), b"updated")
        self.assertFalse((self.skill / "references/design.md").exists())
        self.assertEqual((self.skill / "extra.md").read_bytes(), b"new")
        self.cli("--uninstall", "--skills", "session-ref", apply=True)
        self.assertEqual((self.skill / "notes.md").read_bytes(), b"mine")
        self.assertNotIn(b"session_ref.py", self.hooks.read_bytes())

    def test_rule_markers_customized_and_legacy_hooks(self):
        args = ["--harness", "codex", "--rules", "anti-patterns"]
        self.cli(*args, apply=True)
        rule = self.codex / "AGENTS.md"
        edited = rule.read_bytes().replace(b":start -->", b":start -->\ncustom")
        rule.write_bytes(edited)
        self.cli("--uninstall", apply=True, code=1)
        self.assertEqual(rule.read_bytes(), edited)
        previous = b'{"hooks":{"SessionStart":[{"hooks":[{"command":"session_ref.py hook"}]}]}}'
        self.hooks.write_bytes(previous)
        self.cli("--harness", "codex", "--skills", "session-ref", "--hooks", apply=True, code=1)
        self.assertEqual(self.hooks.read_bytes(), previous)
        self.assertFalse(self.skill.exists())

    def test_redirected_directory_refused(self):
        other = self.home / "other"
        other.mkdir()
        self.skill.parent.mkdir(parents=True)
        try:
            self.skill.symlink_to(other, target_is_directory=True)
        except OSError:
            self.skipTest("Symlink creation unavailable")
        self.cli("--harness", "codex", "--skills", "session-ref", apply=True, code=1)
        self.assertEqual(list(other.iterdir()), [])

    def test_rollback_and_stale_preview(self):
        code = """
from pathlib import Path
from unittest.mock import patch
import install_plan as core
from harness import Harness
client = Harness("codex")
plan = core.Plan()
plan.manage(client, "skill", "session-ref", "install")
original = core.replace
def fail(path, data):
    if path == core.MANIFEST:
        raise OSError("synthetic failure")
    original(path, data)
with patch.object(core, "replace", fail):
    try:
        plan.apply()
    except OSError as exc:
        assert str(exc) == "synthetic failure"
    else:
        raise AssertionError("missing error")
assert not (client.skills / "session-ref").exists()
assert not core.MANIFEST.exists()
client.skills.mkdir(parents=True, exist_ok=True)
new = client.skills / "session-ref/SKILL.md"
new.parent.mkdir()
new.write_bytes(b"user")
try:
    plan.apply()
except ValueError:
    assert new.read_bytes() == b"user"
else:
    raise AssertionError("stale plan applied")
"""
        subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT / "scripts",
                       env=self.env, check=True, timeout=30)

    def test_codex_hook_falls_back_to_codex_home_skills_symlink(self):
        # Simulate external skill manager (e.g. magpie) symlinking session-ref into ~/.codex/skills
        external = self.home / "external-lib/session-ref/scripts"
        external.mkdir(parents=True)
        (external / "session_ref.py").write_text("# stub\n", encoding="utf-8")
        (self.codex / "skills").mkdir(parents=True)
        target_link = self.codex / "skills/session-ref"
        try:
            target_link.symlink_to(self.home / "external-lib/session-ref", target_is_directory=True)
        except OSError:
            self.skipTest("Symlink creation unavailable")

        result = self.cli("--harness", "codex", "--hooks", apply=True)
        expected_script = str((target_link / "scripts/session_ref.py").absolute())
        self.assertEqual(result["actions"][0]["script"], expected_script)
        self.assertIn((target_link / "scripts/session_ref.py").as_posix(),
                      self.hooks.read_text(encoding="utf-8"))
        status = self.cli("--status")
        self.assertEqual([a["action"] for a in status["actions"]], ["installed"])
        self.cli("--uninstall", "--harness", "codex", "--hooks", apply=True)
        self.assertTrue(target_link.is_symlink())
