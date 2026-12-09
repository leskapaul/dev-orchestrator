"""@paul/code-standards integration: detection, init, verify, deny rules, prompts."""
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_orchestrate import Base, OK_BUILD, CLEAN, finding, o  # noqa: E402

PKG = "@paul/code-standards"
SPEC = o.DEFAULT_CONFIG["code_standards_spec"]


def write(root, files):
    for name, content in files.items():
        p = Path(root) / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content if isinstance(content, str) else json.dumps(content))


ADOPTED_PKG = {"name": "x", "devDependencies": {PKG: SPEC, "typescript": "~5.9.0"},
               "scripts": {"standards": "standards check"}}


class TestInspect(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def state(self, files):
        write(self.root, files)
        return o.inspect_code_standards(self.root)

    def test_adopted_by_dependency(self):
        self.assertEqual(self.state({"package.json": ADOPTED_PKG})[0], "adopted")

    def test_adopted_by_baseline_and_script(self):
        st = self.state({"package.json": {"scripts": {"standards": "x"}}, ".standards/baseline.json": "{}"})
        self.assertEqual(st[0], "adopted")

    def test_baseline_without_script_is_not_adopted(self):
        st = self.state({"package.json": {"name": "x"}, ".standards/baseline.json": "{}"})
        self.assertEqual(st[0], "adoptable")

    def test_adoptable(self):
        st = self.state({"package.json": {"devDependencies": {"typescript": "^5.4.2"}}, "src/a.ts": ""})
        self.assertEqual(st[0], "adoptable")

    def test_greenfield(self):
        (self.root / ".git").mkdir()
        st = self.state({"README.md": "", "LICENSE": "", "DESIGN.md": "", ".gitignore": "",
                         "orchestrator/SPEC.md": "", ".claude/settings.local.json": "{}"})
        self.assertEqual(st[0], "greenfield")

    def test_non_js_manifest(self):
        st = self.state({"pyproject.toml": "", "README.md": ""})
        self.assertEqual(st, ("non_js", ["no package.json; found pyproject.toml"]))

    def test_non_js_source(self):
        st = self.state({"orchestrate.py": "", "tests/test_x.py": ""})
        self.assertEqual(st[0], "non_js")
        self.assertIn(".py", st[1][0])

    def test_dev_orchestrator_itself_is_non_js(self):
        self.assertEqual(o.inspect_code_standards(HERE.parent)[0], "non_js")

    def assertConflict(self, files, expect):
        state, reasons = self.state(files)
        self.assertEqual(state, "conflict")
        self.assertTrue(any(expect in r for r in reasons), reasons)
        return reasons

    def test_conflicting_config_files(self):
        for name in ["eslint.config.mjs", ".eslintrc", ".eslintrc.json", ".prettierrc",
                     ".prettierrc.yaml", "prettier.config.js", "biome.json", "biome.jsonc",
                     ".jscpd.json", ".dependency-cruiser.cjs", "knip.json", "knip.config.ts"]:
            with self.subTest(name=name):
                self.tearDown(); self.setUp()
                self.assertConflict({"package.json": {"name": "x"}, name: "{}"}, name)

    def test_all_conflicts_listed(self):
        reasons = self.assertConflict({"package.json": {"eslintConfig": {}, "prettier": {}},
                                       "biome.json": "{}", "knip.json": "{}"}, "biome.json")
        self.assertEqual(len(reasons), 4, reasons)

    def test_inline_package_json_keys(self):
        self.assertConflict({"package.json": {"eslintConfig": {}}}, '"eslintConfig"')
        self.tearDown(); self.setUp()
        self.assertConflict({"package.json": {"prettier": "x"}}, '"prettier"')

    def test_typescript_range(self):
        for declared, bad in [("~4.9.5", True), ("^7.0.0", True), ("6.1.0", True), ("^6.0.0", True),
                              (">=5", True), ("^5.4.2", False), ("~6.0.3", False), ("5.0.0", False),
                              (">=5.0.0 <6.1.0", False), ("latest", False)]:
            with self.subTest(declared=declared):
                self.tearDown(); self.setUp()
                state, reasons = self.state({"package.json": {"devDependencies": {"typescript": declared}}})
                self.assertEqual(state == "conflict", bad, reasons)

    def test_installed_typescript_wins_over_declared(self):
        st = self.state({"package.json": {"devDependencies": {"typescript": "^6.0.0"}},
                         "node_modules/typescript/package.json": {"version": "6.0.2"}})
        self.assertEqual(st[0], "adoptable")
        self.tearDown(); self.setUp()
        st = self.state({"package.json": {"devDependencies": {"typescript": "^5"}},
                         "package-lock.json": {"packages": {"node_modules/typescript": {"version": "4.9.5"}}}})
        self.assertEqual(st[0], "conflict")
        self.assertIn("4.9.5", st[1][0])


def proj_at(root, cfg=None):
    write(root, {"orchestrator/config.json": cfg or {}})
    return o.Project(root)


class TestDenyRules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def deny(self, proj):
        o.ensure_claude_settings(proj)
        return json.loads((self.root / ".claude" / "settings.local.json").read_text())["permissions"]["deny"]

    def test_active_when_adopted(self):
        write(self.root, {"package.json": ADOPTED_PKG})
        deny = self.deny(proj_at(self.root))
        for rule in o.STANDARDS_DENY:
            self.assertIn(rule, deny)
        self.assertIn("Edit(./.standards/**)", deny)
        self.assertIn("Bash(*standards baseline*)", deny)
        self.assertIn("Bash(sudo:*)", deny)
        # tightening the baseline and formatting stay allowed
        self.assertFalse(any("--update" in r or "check" in r or "format" in r for r in deny), deny)

    def test_inactive_when_greenfield(self):
        deny = self.deny(proj_at(self.root))
        self.assertFalse(set(o.STANDARDS_DENY) & set(deny))

    def test_protect_false_disables_and_removes_rules(self):
        write(self.root, {"package.json": ADOPTED_PKG})
        self.assertIn("Edit(./knip.json)", self.deny(proj_at(self.root)))
        deny = self.deny(proj_at(self.root, {"protect_standards": False}))
        self.assertFalse(set(o.STANDARDS_DENY) & set(deny))
        self.assertIn("Bash(sudo:*)", deny)

    def test_protect_true_applies_even_when_not_adopted(self):
        deny = self.deny(proj_at(self.root, {"protect_standards": True}))
        self.assertIn("Edit(./eslint.config.*)", deny)


class TestPromptsAndVerify(Base):
    def adopt(self, gate_cmd=None):
        write(self.root, {"package.json": ADOPTED_PKG})
        if gate_cmd:
            self.patch = mock.patch.object(o, "standards_cmd", lambda proj: gate_cmd)
            self.patch.start()
            self.addCleanup(self.patch.stop)

    def block(self, role, kind=None):
        return o.standards_block(o.Project(self.root), role, kind)

    def test_blocks_by_state(self):
        # Base's project is greenfield apart from the fake agents' dot-folder
        self.assertIn("if you scaffold a new JS/TS project", self.block("builder", "implement"))
        self.assertIn(SPEC, self.block("builder", "implement"))
        self.assertEqual(self.block("builder", "fix"), "")
        self.assertEqual(self.block("reviewer"), "")
        self.adopt()
        self.assertIn("is enforced as part of verification", self.block("builder", "implement"))
        self.assertIn("approvals", self.block("builder", "fix"))
        self.assertIn("standards check --update", self.block("builder", "fix"))
        self.assertIn("runs the gate itself", self.block("builder", "fix"))
        self.assertIn("just once", self.block("builder", "fix"))
        self.assertIn('severity "high"', self.block("reviewer"))

    def test_blocks_empty_when_off_conflict_or_non_js(self):
        self.config({"code_standards": False})
        self.assertEqual(self.block("builder", "implement"), "")
        self.config({})
        write(self.root, {"package.json": {"name": "x"}, "biome.json": "{}"})
        self.assertEqual(self.block("builder", "implement"), "")
        self.assertEqual(self.block("reviewer"), "")
        (self.root / "package.json").unlink()
        write(self.root, {"go.mod": "module x"})
        self.assertEqual(self.block("builder", "implement"), "")

    def test_prompts_carry_blocks_and_never_agents_md(self):
        self.adopt("true")
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        self.run_it()
        self.assertIn("CODE STANDARDS:", self.prompts("A"))
        self.assertIn("CODE STANDARDS CHECK:", self.prompts("B"))
        self.assertIn("`true`", self.prompts("B"))  # gate is on the reviewer's allow list
        for agent in "AB":
            self.assertNotIn("AGENTS.md", self.prompts(agent))
        for f in (o.PROMPTS).glob("*.md"):
            self.assertNotIn("AGENTS.md", f.read_text())
        self.assertNotIn("{{", self.prompts("A") + self.prompts("B"))

    def verify(self, verify_cmd):
        self.config({"verify_cmd": verify_cmd})
        p = o.Project(self.root)
        p.out.mkdir(parents=True, exist_ok=True)
        ok, path = o.run_verify(p)
        return ok, path.read_text()

    TESTS_PASS = "python3 -c \"print('Ran 2 tests in 0.1s'); print('OK')\""

    def test_gate_appended_after_passing_tests(self):
        self.adopt("echo gate-ran")
        ok, out = self.verify(self.TESTS_PASS)
        self.assertTrue(ok)
        self.assertIn("$ echo gate-ran\nexit=0", out)

    def test_gate_failure_fails_verify(self):
        self.adopt("echo bad-code; exit 1")
        ok, out = self.verify(self.TESTS_PASS)
        self.assertFalse(ok)
        self.assertIn("gate failed", out)

    def test_gate_skipped_when_tests_fail(self):
        self.adopt("echo gate-ran")
        ok, out = self.verify("exit 3")
        self.assertFalse(ok)
        self.assertNotIn("gate-ran", out)

    def test_gate_not_duplicated(self):
        self.adopt("echo gate-ran")
        ok, out = self.verify(self.TESTS_PASS + " && echo npm run standards")
        self.assertTrue(ok)
        self.assertNotIn("gate-ran", out)

    def test_gate_output_does_not_affect_zero_test_check(self):
        self.adopt("echo 'Ran 0 tests in 0s'")
        ok, out = self.verify(self.TESTS_PASS)
        self.assertTrue(ok)
        self.adopt("echo 'Ran 5 tests in 0s'")
        ok, out = self.verify("python3 -c \"print('Ran 0 tests in 0s')\"")
        self.assertFalse(ok)
        self.assertIn("ran zero tests", out)

    def test_no_gate_when_not_adopted(self):
        with mock.patch.object(o, "standards_cmd", lambda proj: "echo gate-ran"):
            ok, out = self.verify(self.TESTS_PASS)
        self.assertTrue(ok)
        self.assertNotIn("gate-ran", out)

    def test_npm_script_preferred(self):
        write(self.root, {"package.json": ADOPTED_PKG})
        self.assertEqual(o.standards_cmd(o.Project(self.root)), "npm run standards")
        write(self.root, {"package.json": {"devDependencies": {PKG: SPEC}}})
        self.assertEqual(o.standards_cmd(o.Project(self.root)), "npx --no-install standards check")


class TestConvergedMessage(Base):
    def test_waiting_on_open_questions(self):
        self.plan("A", [OK_BUILD])
        self.plan("B", [{"report": {"summary": "s", "findings": [
            finding("colour", ambiguous=True, q="Which colour?"),
            finding("size", ambiguous=True, q="Which size?")]}}])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertIn("done: converged in round 1, waiting on Q1, Q2", self.outbox())

    def test_nothing_open(self):
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        self.run_it()
        self.assertIn("converged in round 1: review found nothing actionable", self.outbox())


class TestInitAndStart(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "proj"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def init(self, steps_ok=(True, True), **flags):
        def fake_step(cmd, root):
            self.calls.append(cmd)
            ok = steps_ok[len(self.calls) - 1]
            if cmd[0] == "npm":  # what npm install does to the manifest and lock
                pkg = json.loads((root / "package.json").read_text())
                pkg.setdefault("devDependencies", {})[PKG] = SPEC
                (root / "package.json").write_text(json.dumps(pkg))
                (root / "package-lock.json").write_text("{}")
            return ok, "exit 0" if ok else "exit 1"
        args = type("A", (), {"project": str(self.root), **flags})
        out = io.StringIO()
        with mock.patch.object(o, "run_npm_step", fake_step), redirect_stdout(out):
            o.cmd_init(args)
        return out.getvalue()

    def test_adoptable_installs_and_inits(self):
        write(self.root, {"package.json": {"name": "x"}})
        out = self.init()
        self.assertEqual([c[:2] for c in self.calls], [["npm", "install"], ["npx", "--no-install"]])
        self.assertEqual(self.calls[0][-1], SPEC)
        self.assertEqual(self.calls[1][-2:], ["--package-spec", SPEC])
        self.assertIn("npm run format", out)

    def test_failed_install_restores_package_files(self):
        write(self.root, {"package.json": {"name": "x"}})
        before = (self.root / "package.json").read_text()
        out = self.init(steps_ok=(False,))
        self.assertEqual((self.root / "package.json").read_text(), before)
        self.assertFalse((self.root / "package-lock.json").exists())
        self.assertIn("NOT adopted", out)
        self.assertEqual(len(self.calls), 1)

    def test_failed_standards_init_restores_package_files(self):
        write(self.root, {"package.json": {"name": "x"}, "package-lock.json": '{"old": 1}'})
        self.init(steps_ok=(True, False))
        self.assertNotIn(PKG, (self.root / "package.json").read_text())
        self.assertEqual((self.root / "package-lock.json").read_text(), '{"old": 1}')

    def test_no_standards_flag(self):
        write(self.root, {"package.json": {"name": "x"}})
        out = self.init(no_standards=True)
        self.assertEqual(self.calls, [])
        self.assertIn("--no-standards", out)

    def test_config_false_skips(self):
        write(self.root, {"package.json": {"name": "x"},
                          "orchestrator/config.json": {"code_standards": False}})
        self.init()
        self.assertEqual(self.calls, [])

    def test_conflict_changes_nothing(self):
        write(self.root, {"package.json": {"name": "x"}, ".eslintrc.json": "{}"})
        out = self.init()
        self.assertEqual(self.calls, [])
        self.assertIn(".eslintrc.json", out)
        self.assertIn('"code_standards": false', out)

    def test_greenfield_and_adopted_messages(self):
        self.assertIn("if the builder scaffolds", self.init())
        write(self.root, {"package.json": ADOPTED_PKG})
        self.assertIn("already configured", self.init())
        self.assertEqual(self.calls, [])

    def test_run_requires_standards_when_true(self):
        write(self.root, {"package.json": {"name": "x"}, "biome.json": "{}",
                          "orchestrator/config.json": {"code_standards": True}})
        with self.assertRaises(SystemExit) as e:
            o.check_standards_at_start(o.Project(self.root))
        self.assertIn("biome.json", str(e.exception.code))

    def test_run_logs_conflict_when_auto(self):
        write(self.root, {"package.json": {"name": "x"}, "knip.json": "{}"})
        p = o.Project(self.root)
        o.check_standards_at_start(p)
        self.assertIn("knip.json", json.dumps(p.state["history"]))

    def test_run_allows_greenfield_when_true(self):
        write(self.root, {"orchestrator/config.json": {"code_standards": True}})
        o.check_standards_at_start(o.Project(self.root))  # no exit


if __name__ == "__main__":
    unittest.main()
