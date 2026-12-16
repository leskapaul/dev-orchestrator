"""checks.py: runner detection, failed-test parsing, reruns and coverage (no agents)."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import checks  # noqa: E402

PLAYWRIGHT_OUT = """
  ✓  71 [sitter-mobile] › e2e/sitter.spec.ts:33:3 › Sitter works (14.1s)
  ✘  87 [accessibility-mobile] › e2e/accessibility.spec.ts:400:3 › /admin has no axe violations (24.4s)

  1) [accessibility-mobile] › e2e/accessibility.spec.ts:400:3 › /admin has no axe violations ─────

    Error: expect(locator).toBeVisible() failed

  1 failed
  89 passed (4.3m)
"""

VITEST_OUT = """
 FAIL  src/infrastructure/auth/apiSecurity.test.ts > API Security > demo/reset keeps the demo tenant
AssertionError: expected 403 to be 200 // Object.is equality
 ❯ src/infrastructure/auth/apiSecurity.test.ts:812:27

 Test Files  1 failed | 61 passed (62)
      Tests  1 failed | 333 passed (334)
"""

PYTEST_OUT = """
FAILED tests/test_api.py::test_login - AssertionError: assert 401 == 200
FAILED tests/test_api.py::test_logout
========================= 2 failed, 10 passed in 1.2s =========================
"""

GO_OUT = """
--- FAIL: TestParse (0.00s)
    parse_test.go:42: got 1, want 2
FAIL\texample.com/pkg\t0.01s
"""

JEST_OUT = """
 FAIL  src/a.test.js
  ● Maths › adds numbers

    expect(received).toBe(expected)
"""


class TestTextParsing(unittest.TestCase):
    def test_playwright(self):
        got = checks.parse_text(PLAYWRIGHT_OUT)
        self.assertEqual(len(got), 1)  # both of its lists name the same test
        f = got[0]
        self.assertEqual((f["runner"], f["file"], f["line"], f["project"]),
                         ("playwright", "e2e/accessibility.spec.ts", 400, "accessibility-mobile"))
        self.assertIn("toBeVisible", f["message"])

    def test_vitest(self):
        (f,) = checks.parse_text(VITEST_OUT)
        self.assertEqual(f["runner"], "vitest")
        self.assertEqual(f["file"], "src/infrastructure/auth/apiSecurity.test.ts")
        self.assertIn("expected 403 to be 200", f["message"])

    def test_pytest_go_jest(self):
        py = checks.parse_text(PYTEST_OUT)
        self.assertEqual([f["test"] for f in py], ["test_login", "test_logout"])
        self.assertIn("401 == 200", py[0]["message"])
        (g,) = checks.parse_text(GO_OUT)
        self.assertEqual(g["test"], "TestParse")
        (j,) = checks.parse_text(JEST_OUT)
        self.assertEqual(j["test"], "Maths › adds numbers")

    def test_nothing_failed(self):
        self.assertEqual(checks.parse_text("all good\n 3 passed"), [])

    def test_failure_list_is_short(self):
        fails = [checks.failure("pytest", f"t{i}", "a.py", None, "boom") for i in range(30)]
        text = checks.failure_list(fails, limit=5)
        self.assertEqual(text.count("\n- t"), 4)
        self.assertIn("and 25 more", text)


class TestReports(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_junit(self):
        (self.root / "junit.xml").write_text(
            '<testsuites><testsuite name="s"><testcase classname="Suite" name="ok"/>'
            '<testcase classname="Suite" name="bad" file="a.test.ts" line="7">'
            '<failure message="expected 1 to be 2">stack</failure></testcase></testsuite></testsuites>')
        (f,) = checks.parse_report(self.root / "junit.xml", self.root)
        self.assertEqual((f["test"], f["file"], f["line"], f["message"]),
                         ("Suite > bad", "a.test.ts", 7, "expected 1 to be 2"))

    def test_jest_vitest_json(self):
        data = {"numTotalTests": 2, "numFailedTests": 1, "testResults": [
            {"name": str(self.root / "src/a.test.ts"), "status": "failed", "assertionResults": [
                {"status": "passed", "fullName": "fine"},
                {"status": "failed", "fullName": "suite broken", "location": {"line": 9},
                 "failureMessages": ["\x1b[31mAssertionError: nope\x1b[39m\n    at x"]}]}]}
        (self.root / "vitest-results.json").write_text(json.dumps(data))
        (f,) = checks.parse_report(self.root / "vitest-results.json", self.root)
        self.assertEqual((f["file"], f["line"], f["message"]),
                         ("src/a.test.ts", 9, "AssertionError: nope\nat x"))

    def test_playwright_json(self):
        data = {"config": {}, "suites": [{"file": "e2e/a.spec.ts", "specs": [], "suites": [{
            "specs": [{"title": "works", "file": "e2e/a.spec.ts", "line": 12, "tests": [
                {"status": "unexpected", "projectName": "mobile",
                 "results": [{"errors": [{"message": "Error: timeout"}]}]},
                {"status": "expected", "projectName": "desktop", "results": []}]}]}]}]}
        (self.root / "results.json").write_text(json.dumps(data))
        (f,) = checks.parse_report(self.root / "results.json", self.root)
        self.assertEqual((f["test"], f["file"], f["line"], f["project"], f["message"]),
                         ("works", "e2e/a.spec.ts", 12, "mobile", "Error: timeout"))

    def test_only_fresh_reports_and_not_dependencies(self):
        old = self.root / "junit.xml"
        old.write_text("<testsuite/>")
        os.utime(old, (1000, 1000))
        (self.root / "node_modules" / "x").mkdir(parents=True)
        (self.root / "node_modules" / "x" / "junit.xml").write_text("<testsuite/>")
        (self.root / "test-results").mkdir()
        (self.root / "test-results" / "junit.xml").write_text("<testsuite/>")
        found = checks.find_reports(self.root, since=2000)
        self.assertEqual([p.relative_to(self.root).as_posix() for p in found],
                         ["test-results/junit.xml"])

    def test_reports_preferred_over_text(self):
        (self.root / "junit.xml").write_text(
            '<testsuite><testcase name="from report"><failure message="m"/></testcase></testsuite>')
        found, source = checks.collect_failures(self.root, PYTEST_OUT, since=0)
        self.assertEqual([f["test"] for f in found], ["from report"])
        self.assertIn("junit.xml", source)
        found, source = checks.collect_failures(self.root, PYTEST_OUT, since=0, globs=False)
        self.assertEqual(source, "verify output")


class TestRunnersAndReruns(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "package.json").write_text(json.dumps({"scripts": {
            "test": "vitest run", "test:e2e": "playwright test", "all": "npm test && npm run test:e2e"}}))

    def tearDown(self):
        self.tmp.cleanup()

    def test_runners_through_npm_scripts(self):
        cmd = "npx tsc --noEmit && npm test && npm run test:e2e"
        self.assertEqual(checks.runners_in(checks.expand_scripts(cmd, self.root)), ["playwright", "vitest"])
        self.assertEqual(checks.last_step_runners(cmd, self.root), {"playwright"})
        self.assertEqual(checks.runners_in(checks.expand_scripts("npm run all", self.root)),
                         ["playwright", "vitest"])

    def test_complex_commands_are_not_split(self):
        self.assertIsNone(checks.split_and("npm test || true"))
        self.assertIsNone(checks.split_and("sh -c 'a && b'"))
        self.assertEqual(checks.split_and("a && b"), ["a", "b"])

    def test_rerun_commands(self):
        pw = checks.parse_text(PLAYWRIGHT_OUT)
        self.assertEqual(checks.rerun_commands(pw, self.root),
                         ["npx playwright test e2e/accessibility.spec.ts:400 --project=accessibility-mobile"])
        vt = checks.parse_text(VITEST_OUT)
        self.assertEqual(checks.rerun_commands(vt, self.root),
                         ["npx vitest run src/infrastructure/auth/apiSecurity.test.ts"])
        py = checks.parse_text(PYTEST_OUT)
        self.assertEqual(checks.rerun_commands(py, self.root),
                         ["python3 -m pytest tests/test_api.py::test_login tests/test_api.py::test_logout"])
        self.assertIsNone(checks.rerun_commands(checks.parse_text(GO_OUT), self.root))

    def test_pass_and_fail_counts(self):
        self.assertEqual(checks.passed_count("  3 passed (12.0s)"), 3)
        self.assertEqual(checks.passed_count("      Tests  1 failed | 333 passed (334)"), 333)
        self.assertEqual(checks.passed_count("Tests:       2 failed, 5 passed, 7 total"), 5)
        self.assertEqual(checks.passed_count("===== 4 passed in 0.1s ====="), 4)
        self.assertEqual(checks.failed_count(PLAYWRIGHT_OUT), 1)
        self.assertEqual(checks.passed_count("nothing"), 0)


class TestCoverage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def test_lcov(self):
        p = self.write("coverage/lcov.info", "TN:\nSF:src/a.ts\nDA:1,1\nDA:2,0\nDA:3,4\nend_of_record\n")
        self.assertEqual(checks.parse_coverage(p, self.root), {"src/a.ts": ({1, 2, 3}, {1, 3})})

    def test_lcov_absolute_paths(self):
        p = self.write("coverage/lcov.info", f"SF:{self.root}/src/a.ts\nDA:5,0\n")
        self.assertEqual(checks.parse_coverage(p, self.root), {"src/a.ts": ({5}, set())})

    def test_istanbul(self):
        p = self.write("coverage/coverage-final.json", json.dumps({str(self.root / "src/a.ts"): {
            "path": str(self.root / "src/a.ts"),
            "statementMap": {"0": {"start": {"line": 1}}, "1": {"start": {"line": 4}}},
            "s": {"0": 3, "1": 0}}}))
        self.assertEqual(checks.parse_coverage(p, self.root), {"src/a.ts": ({1, 4}, {1})})

    def test_cobertura_coveragepy_go(self):
        p = self.write("coverage.xml", f'<coverage><sources><source>{self.root}</source></sources>'
                       '<packages><package><classes><class filename="app.py"><lines>'
                       '<line number="1" hits="1"/><line number="2" hits="0"/>'
                       '</lines></class></classes></package></packages></coverage>')
        self.write("app.py", "x\n")
        self.assertEqual(checks.parse_coverage(p, self.root), {"app.py": ({1, 2}, {1})})
        p = self.write("coverage.json", json.dumps({"meta": {}, "files": {
            "app.py": {"executed_lines": [1], "missing_lines": [2, 3]}}}))
        self.assertEqual(checks.parse_coverage(p, self.root), {"app.py": ({1, 2, 3}, {1})})
        p = self.write("cover.out", "mode: set\nexample.com/m/pkg/a.go:3.1,4.2 1 1\nexample.com/m/pkg/a.go:6.1,6.9 1 0\n")
        self.assertEqual(checks.parse_coverage(p, self.root),
                         {"example.com/m/pkg/a.go": ({3, 4, 6}, {3, 4})})

    def test_changed_lines_and_summary(self):
        diff = ("diff --git a/src/a.ts b/src/a.ts\n--- a/src/a.ts\n+++ b/src/a.ts\n"
                "@@ -1,0 +2,3 @@\n+x\n+y\n+z\n@@ -9 +12 @@\n-a\n+b\n"
                "--- /dev/null\n+++ b/src/new.ts\n@@ -0,0 +1,2 @@\n+n\n+m\n"
                "--- a/src/a.test.ts\n+++ b/src/a.test.ts\n@@ -1 +1 @@\n-t\n+t\n")
        changed = checks.changed_lines(diff)
        self.assertEqual(changed["src/a.ts"], {2, 3, 4, 12})
        self.assertEqual(changed["src/new.ts"], {1, 2})
        cov = {"src/a.ts": ({2, 3, 4, 12, 20}, {2, 12})}
        text = checks.coverage_summary(cov, changed)
        self.assertIn("4 changed line(s) are measured", text)
        self.assertIn("2 of them were not run", text)
        self.assertIn("src/a.ts: lines 3-4", text)
        self.assertIn("src/new.ts", text)          # changed but not in the report
        self.assertNotIn("a.test.ts", text)        # test files are not coverage targets

    def test_go_paths_match_by_suffix(self):
        cov = {"example.com/m/pkg/a.go": ({3, 4}, {3})}
        text = checks.coverage_summary(cov, {"pkg/a.go": {3, 4}})
        self.assertIn("pkg/a.go: lines 4", text)

    def test_find_coverage_skips_dependencies_and_stale(self):
        self.write("node_modules/x/coverage/lcov.info", "SF:a\n")
        stale = self.write("coverage/lcov.info", "SF:a\n")
        os.utime(stale, (1000, 1000))
        self.assertEqual(checks.find_coverage(self.root, since=2000), [])
        self.assertEqual(checks.find_coverage(self.root, since=0), [stale])


if __name__ == "__main__":
    unittest.main()
