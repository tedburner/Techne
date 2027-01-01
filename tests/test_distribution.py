from pathlib import Path
import os
import runpy
import shutil
import subprocess
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
build_metadata = runpy.run_path(str(ROOT / "scripts/build_metadata.py"))
package_skills = runpy.run_path(str(ROOT / "scripts/package_skills.py"))


class Distribution(unittest.TestCase):
    def test_generated_metadata_is_in_sync(self):
        self.assertEqual(build_metadata["sync_metadata"](ROOT, check=True), [])

    def test_allowlist_packaging_excludes_scratch_and_includes_skills(self):
        files, unmatched = package_skills["collect_package_files"](ROOT)
        self.assertEqual(unmatched, [])
        self.assertEqual(package_skills["verify_package_coverage"](ROOT, files, unmatched), [])
        rels = {p.relative_to(ROOT).as_posix() for p in files}
        self.assertIn("plugin.json", rels)
        self.assertIn("skills/RESOLVER.md", rels)
        self.assertIn("rules/anti-patterns.md", rels)
        self.assertIn("rules/skill-routing.md", rels)
        self.assertNotIn("rules/my-skills-routing.md", rels)
        for name in ("skills/s3-upload/config.json", "skills/s3-upload/.venv/bin/python",
                     "skills/example/.env", "skills/example/__pycache__/test.pyc"):
            self.assertTrue(package_skills["is_excluded"](name))
        self.assertFalse(any(r.endswith(".zip") or r.endswith(".miora") or ".DS_Store" in r for r in rels))

        with tempfile.TemporaryDirectory() as tmp:
            out_zip = Path(tmp) / "bundle.zip"
            package_skills["build_zip"](ROOT, files, out_zip)
            with zipfile.ZipFile(out_zip) as zf:
                names = set(zf.namelist())
                self.assertIn("VERSION", names)
                self.assertIn("skills/maestro/scenes/challenge.md", names)

    def test_setup_rule_script_idempotent_across_targets(self):
        script = ROOT / "scripts/setup-rule.sh"
        with tempfile.TemporaryDirectory() as tmp:
            bash = shutil.which("bash") or "bash"
            env = {"HOME": tmp, "TMPDIR": Path(tmp).as_posix(), "PATH": "/usr/bin:/bin:/usr/local/bin"}
            if os.name == "nt":
                # System32/bash.exe launches WSL and cannot use Windows script paths.
                git_bash = Path(shutil.which("git")).parents[1] / "bin" / "bash.exe"
                if git_bash.is_file():
                    bash = str(git_bash)
                env["SystemRoot"] = os.environ["SystemRoot"]
            for target in ("claude-code", "antigravity", "codex"):
                for _ in range(2):
                    proc = subprocess.run(
                        [bash, str(script), "anti-patterns", target],
                        env=env,
                        capture_output=True,
                        encoding="utf-8", errors="replace",
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((Path(tmp) / ".claude/rules/anti-patterns.md").is_file())
            self.assertTrue((Path(tmp) / ".gemini/config/rules/anti-patterns.md").is_file())
            codex_agents = (Path(tmp) / ".codex/AGENTS.md").read_text(encoding="utf-8")
            self.assertEqual(codex_agents.count("<!-- my-skills:rule:anti-patterns:start -->"), 1)
            self.assertEqual(codex_agents.count("<!-- my-skills:rule:anti-patterns:end -->"), 1)

            # Recreate the 09620fa standalone rule and the extra newline added by setup-rule.sh.
            source = (ROOT / "rules/skill-routing.md").read_text(encoding="utf-8")
            legacy = (ROOT / "tests/fixtures/routing-09620fa.txt").read_text(encoding="utf-8")
            agents = Path(tmp) / ".codex/AGENTS.md"
            agents.write_bytes((codex_agents + "<!-- my-skills:rule:my-skills-routing:start -->\n"
                                + legacy + "\n<!-- my-skills:rule:my-skills-routing:end -->\ntail\n").encode())
            old = Path(tmp) / ".claude/rules/my-skills-routing.md"
            old.write_bytes(b"edited")
            cmd = [bash, str(script), "my-skills-routing", "claude-code"]
            self.assertNotEqual(subprocess.run(cmd, env=env, capture_output=True).returncode, 0)
            self.assertEqual(old.read_bytes(), b"edited")
            old.write_bytes(legacy.replace("\n", "\r\n").encode())
            for args in (cmd, [bash, str(script), "skill-routing", "codex"]):
                proc = subprocess.run(args, env=env, capture_output=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(old.exists())
            self.assertEqual(old.with_name("skill-routing.md").read_text(encoding="utf-8"), source)
            updated = agents.read_text(encoding="utf-8")
            self.assertNotIn("my-skills-routing", updated)
            self.assertIn(source, updated)
            self.assertTrue(updated.startswith(codex_agents))
            self.assertTrue(updated.endswith("<!-- my-skills:rule:skill-routing:end -->\ntail\n"))
            left = "<!-- my-skills:rule:anti-patterns:start -->"
            right = "<!-- my-skills:rule:anti-patterns:end -->"
            cmd = [bash, str(script), "anti-patterns", "codex"]
            for markers in ([left], [right], [right, left], [left, left, right], [left, right, left, right]):
                raw = "\r\n".join(["before", *markers, "keep my rules", ""]).encode()
                agents.write_bytes(raw)
                self.assertNotEqual(subprocess.run(cmd, env=env, capture_output=True).returncode, 0)
                self.assertEqual(agents.read_bytes(), raw)
            agents.write_bytes("\r\n".join(["before", left, "old", right, "tail", ""]).encode())
            subprocess.run(cmd, env=env, capture_output=True, check=True)
            first = agents.read_bytes()
            self.assertTrue(first.endswith((right + "\r\ntail\r\n").encode()))
            subprocess.run(cmd, env=env, capture_output=True, check=True)
            self.assertEqual(agents.read_bytes(), first)
