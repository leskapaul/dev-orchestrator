"""The loop with the deterministic helpers: failed-test lists, reruns of flaky tests, autofix,
precomputed checks for the reviewer, final checks, usage, the idle watchdog, lighter models
and session resume."""
import datetime as dt
import json
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_orchestrate import Base, OK_BUILD, CLEAN, FAKE, finding, o  # noqa: E402

PY = sys.executable
BUG = {"report": {"summary": "bug", "findings": [finding("off by one")]}}
FIXED = {"report": {"summary": "fixed", "questions": []}, "write": {"app.py": "print(2)\n"}}

# fails the first time it runs, passes after: a flaky pytest-style suite
FLAKY = """import pathlib, sys
n = pathlib.Path('.fake/runs'); k = int(n.read_text()) if n.exists() else 0
n.write_text(str(k + 1))
print('collected 2 items')
if k == 0:
    print('FAILED tests/test_a.py::test_x - AssertionError: timing'); sys.exit(1)
print('2 passed')
"""


def calls(text):
    return text.split("=====CALL ")[1:]


class LoopBase(Base):
    def cfg(self, **extra):
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg.update(extra)
        self.config(cfg)

    def script(self, name, text):
        (self.root / name).write_text(text)


class TestFailedTests(LoopBase):
    def test_fix_pass_gets_the_failed_tests(self):
        self.script("t.py", "import sys,os\nprint('collected 1 item')\n"
                    "ok = open('app.py').read() == 'print(2)\\n'\n"
                    "print('1 passed' if ok else 'FAILED tests/test_app.py::test_value - assert 1 == 2')\n"
                    "sys.exit(0 if ok else 1)\n")
        self.cfg(verify_cmd=f"{PY} t.py", rerun_failed_cmd=False)
        self.plan("A", [OK_BUILD, FIXED])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        verify1 = (self.root / "orchestrator/local/out/verify-r01.txt").read_text()
        self.assertIn("FAILED TESTS (1, from the verify output", verify1)
        fix_prompt = calls(self.prompts("A"))[1]
        self.assertIn("FAILED TESTS last round", fix_prompt)
        self.assertIn("test_value (tests/test_app.py)", fix_prompt)
        self.assertIn("assert 1 == 2", fix_prompt)


class TestTokenTrims(LoopBase):
    def test_fix_after_a_passing_verify_is_told_not_to_read_it(self):
        self.cfg(verify_cmd="true", fail_on_zero_tests=False)
        self.plan("A", [OK_BUILD, FIXED])
        self.plan("B", [BUG, CLEAN])
        self.assertEqual(self.run_it()["status"], "done")
        fix = calls(self.prompts("A"))[1]
        self.assertIn("verification PASSED last round, so there is nothing in its output to fix", fix)
        review = calls(self.prompts("B"))[0]
        self.assertIn("verification passed; `orchestrator/local/out/verify-r01.txt` has its output", review)

    def test_fix_after_a_failing_verify_points_at_it(self):
        self.cfg(verify_cmd="test -f passed.flag", fail_on_zero_tests=False, rerun_failed_cmd=False)
        self.plan("A", [OK_BUILD, {**OK_BUILD, "write": {"passed.flag": "1"}}])
        self.plan("B", [CLEAN])
        self.assertEqual(self.run_it()["status"], "done")
        fix = calls(self.prompts("A"))[1]
        self.assertIn("`orchestrator/local/out/verify-r01.txt`: output of the project's verification "
                      "command from the previous round. It FAILED", fix)

    def test_verify_output_is_condensed_and_the_raw_kept(self):
        noise = "".join(f"{{\n  severity: 'NOTICE',\n  message: 'relation x{i} exists, skipping'\n}}\n"
                        for i in range(200))
        self.script("t.py", f"print({noise!r}, end=''); print('\\x1b[32m✓ 3 passed\\x1b[0m')")
        self.cfg(verify_cmd=f"{PY} t.py", fail_on_zero_tests=False)
        p = o.Project(self.root)
        p.out.mkdir(parents=True, exist_ok=True)
        ok, path = o.run_verify(p)
        self.assertTrue(ok)
        text = path.read_text()
        self.assertIn("199 more similar block(s) of 4 lines omitted", text)
        self.assertIn("✓ 3 passed", text)
        self.assertNotIn("\x1b[", text)
        self.assertIn("condensed: 796 repeated line(s) of log noise", text)
        self.assertNotIn("-raw.txt", text)  # agents aren't pointed at the raw copy
        self.assertFalse((p.out / "verify-r01-full.txt").exists())
        self.assertIn("relation x199", (p.logs / "verify-r01-raw.txt").read_text())

    def test_small_savings_keep_no_raw_copy(self):
        self.script("t.py", "print('a\\na\\na\\na'); print('3 passed')")
        self.cfg(verify_cmd=f"{PY} t.py", fail_on_zero_tests=False)
        p = o.Project(self.root)
        p.out.mkdir(parents=True, exist_ok=True)
        o.run_verify(p)
        self.assertFalse((p.logs / "verify-r01-raw.txt").exists())

    def test_failed_verify_collapses_passed_tests(self):
        names = [a + b for a in ("auth", "billing", "cart", "dispatch", "email", "feed", "gps", "home")
                 for b in ("Api", "Ui", "Db", "Jobs", "Rules")]
        lines = [f" ✓ src/{n}.test.ts (3 tests) 4ms" for n in names]
        body = "\n".join(lines[:20] + [" × src/bad.test.ts > adds up", "   AssertionError: 1 != 2"]
                         + lines[20:] + [" Tests  1 failed | 120 passed"])
        self.script("t.py", f"import sys; print({body!r}); sys.exit(1)")
        self.cfg(verify_cmd=f"{PY} t.py", rerun_failed_cmd=False)
        p = o.Project(self.root)
        p.out.mkdir(parents=True, exist_ok=True)
        ok, path = o.run_verify(p)
        self.assertFalse(ok)
        text = path.read_text()
        self.assertEqual(text.count("20 passed-test line(s) omitted"), 2)
        self.assertIn("× src/bad.test.ts > adds up\n   AssertionError: 1 != 2", text)
        self.assertIn("Tests  1 failed | 120 passed", text)
        self.assertNotIn("cartDb.test.ts", text)

    def test_passing_verify_keeps_its_test_list(self):
        body = "\n".join(f" ✓ src/{n}.test.ts (3 tests)" for n in ("auth", "cart", "feed", "gps", "home"))
        self.script("t.py", f"print({body!r}); print('Tests 30 passed')")
        self.cfg(verify_cmd=f"{PY} t.py", fail_on_zero_tests=False)
        p = o.Project(self.root)
        p.out.mkdir(parents=True, exist_ok=True)
        o.run_verify(p)
        self.assertIn("gps.test.ts", (p.out / "verify-r01.txt").read_text())

    def test_prompts_carry_the_test_layer_rule(self):
        self.plan("A", [OK_BUILD, FIXED])
        self.plan("B", [BUG, CLEAN])
        self.run_it()
        implement, fix = calls(self.prompts("A"))
        for prompt in (implement, fix):
            self.assertIn("TEST LAYERS: for each requirement, write the cheapest test", prompt)
            self.assertIn("one-line justification", prompt)
        self.assertIn("3. TEST LAYERS:", implement)
        self.assertIn("Read the documents it tells you to read", implement)
        self.assertIn("follow the TEST LAYERS and STRUCTURE rules above", fix)
        self.assertIn("new end-to-end/browser tests that a unit or integration test could replace",
                      calls(self.prompts("B"))[0])
        self.assertIn('never "high" on their own', calls(self.prompts("B"))[0])
        self.assertIn("test layer that proves it",
                      (o.TEMPLATES / "SPEC.md").read_text())

    def test_prompts_carry_the_structure_rule(self):
        implement, fix = o.render("implement.md"), o.render("fix.md", answers="{{structure}}")
        for prompt in (implement, fix):
            self.assertIn("STRUCTURE: when you create, split or extract a file", prompt)
        self.assertIn("4. STRUCTURE:", implement)
        self.assertNotIn("{{structure}}", implement)
        self.assertIn("{{structure}}", fix)  # an answer quoting a placeholder stays as written
        self.assertIn("follow the TEST LAYERS and STRUCTURE rules above", fix)
        review = o.render("review.md")
        self.assertIn("without one clear responsibility", review)
        self.assertIn("the same knowledge in more than one place", review)
        self.assertIn("Cohesion and duplication findings", review)
        self.assertIn("File size and structure", (o.TEMPLATES / "SPEC.md").read_text())

class TestCondense(unittest.TestCase):
    def test_passed_line_formats(self):
        from checks import collapse_passing
        text = "\n".join([" ✓ a.test.ts (2 tests)", "PASS src/b.test.js", "--- PASS: TestC (0.00s)",
                          "ok  \texample.com/pkg\t0.1s", "tests/t.py::test_d PASSED",
                          "FAIL src/e.test.js", "  ✓ one", "  ✓ two"])
        out, removed = collapse_passing(text)
        self.assertEqual(removed, 5)
        self.assertEqual(out, "[orchestrator] ... 5 passed-test line(s) omitted\nFAIL src/e.test.js"
                              "\n  ✓ one\n  ✓ two")

    def test_collapses_similar_lines_but_never_failures(self):
        from checks import condense_output
        lines = [f"ok {i} item" for i in range(10)]
        text, removed = condense_output("\n".join(["start"] + lines + ["end"]))
        self.assertEqual(removed, 9)
        self.assertIn("ok 0 item\n[orchestrator] ... 9 more similar line(s) omitted\nend", text)
        fails = "\n".join(f"FAIL test {i}" for i in range(10))
        self.assertEqual(condense_output(fails), (fails, 0))
        self.assertEqual(condense_output("a\nb\nc"), ("a\nb\nc", 0))
        # exact repeats of an error line collapse; the count says how many
        text, removed = condense_output("\n".join(["Error: ECONNREFUSED"] * 5 + ["done"]))
        self.assertEqual(text, "Error: ECONNREFUSED\n[orchestrator] ... 4 more similar line(s) "
                               "omitted\ndone")

    def test_long_repeats_are_fast(self):
        import time
        from checks import condense_output
        big = "\n".join(["Error: ECONNREFUSED 127.0.0.1:5432"] * 50000
                        + [f"warn {i} 'x{i}'" for i in range(50000)])
        t0 = time.monotonic()
        text, removed = condense_output(big)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertEqual(removed, 99998)

    def test_no_verify_command_is_not_called_a_pass(self):
        p = type("P", (), {"state": {"verify_passed": None}, "rel": staticmethod(str)})()
        path = Path(__file__)
        self.assertIn("no verify command ran", o.verify_input(p, path))
        self.assertIn("no verification command ran", o.review_verify_line(p, path))
        p.state["verify_passed"] = True
        self.assertIn("PASSED", o.verify_input(p, path))


class TestFlakyRerun(LoopBase):
    def test_flaky_test_passes_on_rerun_without_a_fix_pass(self):
        self.script("flaky.py", FLAKY)
        self.cfg(verify_cmd=f"{PY} flaky.py", rerun_failed_cmd=f"{PY} -c \"print('1 passed')\"")
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertEqual(st["round"], 1)                       # no fix pass
        self.assertEqual(len(calls(self.prompts("A"))), 1)
        self.assertEqual(st["flaky"], {"tests/test_a.py > test_x": 1})
        verify = (self.root / "orchestrator/local/out/verify-r01.txt").read_text()
        self.assertTrue(verify.startswith("[orchestrator] RESULT: PASS"))
        # the rerun alone isn't enough here (the command isn't a plain && chain whose last
        # step ran the failures), so the whole verify ran again, and passed
        self.assertTrue((self.root / "orchestrator/local/out/verify-r01-first-attempt.txt").exists())
        self.assertIn("Flaky tests", self.prompts("B"))
        self.assertIn("Flaky tests this run", self.outbox())

    def test_real_failure_is_not_treated_as_flaky(self):
        self.script("bad.py", "import sys\nprint('collected 1 item')\n"
                    "print('FAILED tests/test_a.py::test_x - boom')\nsys.exit(1)\n")
        self.cfg(verify_cmd=f"{PY} bad.py", rerun_failed_cmd=f"{PY} -c \"import sys; print('1 failed'); sys.exit(1)\"",
                 max_rounds=1)
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "capped")
        self.assertFalse(st.get("flaky"))
        self.assertIn("failed again when rerun", json.dumps(st["history"]))

    def test_rerun_of_the_last_step_is_enough(self):
        self.script("flaky.py", FLAKY)
        self.script("ok.py", "print('collected 1 item')\n")
        # a plain && chain whose last step runs pytest (the word marks the runner): the
        # failures came from that step, so earlier steps had passed and no full rerun is needed
        self.cfg(verify_cmd=f"{PY} ok.py && {PY} flaky.py pytest",
                 rerun_failed_cmd=f"{PY} -c \"print('1 passed')\"")
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertEqual(st["flaky"], {"tests/test_a.py > test_x": 1})
        self.assertFalse((self.root / "orchestrator/local/out/verify-r01-first-attempt.txt").exists())
        self.assertEqual((self.root / ".fake" / "runs").read_text(), "1")  # verify ran once


class TestAutofix(LoopBase):
    def test_autofix_then_verify_again(self):
        self.script("check.py", "import sys\nprint('Ran 1 test')\n"
                    "sys.exit(0 if open('fmt.txt').read() == 'ok' else 1)\n")
        self.cfg(verify_cmd=f"{PY} check.py",
                 autofix_cmd=f"{PY} -c \"open('fmt.txt','w').write('ok')\"")
        self.plan("A", [{**OK_BUILD, "write": {"app.py": "print(1)\n", "fmt.txt": "bad"}}])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertEqual(st["round"], 1)
        log = subprocess.run(["git", "log", "--oneline"], cwd=self.root, capture_output=True, text=True).stdout
        self.assertIn("round 1 autofix", log)

    def test_autofix_that_changes_nothing(self):
        self.script("check.py", "import sys\nprint('Ran 1 test')\nsys.exit(1)\n")
        self.cfg(verify_cmd=f"{PY} check.py", autofix_cmd="true", max_rounds=1)
        self.plan("A", [OK_BUILD])
        st = self.run_it()
        self.assertEqual(st["status"], "capped")
        self.assertIn("changed nothing", json.dumps(st["history"]))


class TestReviewerChecks(LoopBase):
    def test_precomputed_checks_reach_the_reviewer(self):
        lcov = "SF:app.py\nDA:1,1\nDA:2,0\nend_of_record\n"
        self.script("v.py", "import os\nos.makedirs('coverage', exist_ok=True)\n"
                    f"open('coverage/lcov.info','w').write({lcov!r})\nprint('Ran 1 test')\n")
        (self.root / "config").mkdir()
        (self.root / "config" / "rules.yml").write_text("a: 1\n")
        self.cfg(verify_cmd=f"{PY} v.py", protected_paths=["config/*.yml"],
                 review_checks=[{"name": "traceability", "cmd": "echo REQ-1 has no test"}],
                 review_auto_checks=False)
        self.plan("A", [{**OK_BUILD, "write": {"app.py": "a = 1\nb = 2\n",
                                               "config/rules.yml": "a: 2\n"}}])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        p = self.prompts("B")
        self.assertIn("PRECOMPUTED CHECKS", p)
        self.assertIn("### Protected config", p)
        self.assertIn("-a: 1\n+a: 2", p)
        self.assertIn("app.py: +2 net lines (now 2)", p)
        self.assertIn("2 changed line(s) are measured", p)
        self.assertIn("app.py: lines 2", p)
        self.assertIn("### traceability (exit 0)\nREQ-1 has no test", p)

    def test_no_coverage_report_is_said_once(self):
        self.cfg(verify_cmd=f"{PY} -c \"print('Ran 1 test')\"", review_auto_checks=False)
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        self.run_it()
        self.assertIn("No coverage report was written during verify", self.prompts("B"))


class TestFinish(LoopBase):
    def test_final_checks_and_usage_in_done_email(self):
        self.cfg(final_checks=[{"name": "mutation", "cmd": "echo 87% killed"}])
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        box = self.outbox()
        self.assertIn("### mutation (exit 0)\n87% killed", box)
        self.assertIn("Usage this run (per agent):", box)
        self.assertEqual([u["label"] for u in st["usage"]], ["implement", "review"])

    def test_json_output_is_unwrapped_and_counted(self):
        result = {"type": "result", "is_error": False, "session_id": "S1", "total_cost_usd": 0.5,
                  "num_turns": 3, "result": "all done",
                  "usage": {"input_tokens": 10, "cache_read_input_tokens": 990, "output_tokens": 50}}
        self.plan("A", [{**OK_BUILD, "say": json.dumps(result)}])
        self.plan("B", [CLEAN])
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["agents"]["A"]["usage_cmd"] = [PY, "-c", "print('Five Hour Limit Remaining\\t80%')"]
        self.config(cfg)
        st = self.run_it()
        u = st["usage"][0]
        self.assertEqual(u["tokens"], {"in": 1000, "cached": 990, "out": 50})
        self.assertEqual(u["quota"], {"Five Hour Limit Remaining": [80, 80]})
        self.assertEqual(st["sessions"], {"A": "S1"})
        log = next((self.root / "orchestrator/local/logs").glob("r01-implement-A-*.log")).read_text()
        self.assertIn("--- RESULT (from the JSON output) ---\nall done", log)


class TestUnwrap(unittest.TestCase):
    def test_claude_error_becomes_text(self):
        text, meta = o.unwrap_output(json.dumps({"type": "result", "is_error": True,
                                                 "result": "You've hit your 5-hour limit · resets 5:40pm"}))
        self.assertIn("5-hour limit", text)
        self.assertTrue(meta["is_error"])

    def test_agy_json(self):
        text, meta = o.unwrap_output('{"conversation_id":"c1","status":"SUCCESS","response":"OK\\n",'
                                     '"usage":{"input_tokens":5,"output_tokens":2,"thinking_tokens":1}}')
        self.assertEqual((text.strip(), meta["session"], meta["tokens"]["out"]), ("OK", "c1", 3))

    def test_plain_text_untouched(self):
        self.assertEqual(o.unwrap_output("hello\n{\"summary\": 1}"), ("hello\n{\"summary\": 1}", {}))

    def test_unwraps_agy_stream_json(self):
        ev = lambda e, **kw: json.dumps({"event": e, **kw})
        step = lambda i, **kw: ev("step_update", step_update={"conversation_id": "c9",
                                                             "step_index": i, **kw})
        out = "\n".join([
            ev("init", conversation_id="c9", init={"cwd": "/x"}),
            step(1, state="DONE", step_type="agent_response",
                 usage={"input_tokens": 100, "output_tokens": 5, "cache_read_tokens": 50}),
            step(2, state="ACTIVE", step_type="tool", tool_name="read_file"),
            step(3, state="ACTIVE", step_type="agent_response", text_delta="All "),
            ev("result", result={"conversation_id": "c9", "status": "SUCCESS",
                                 "response": "All done\n", "num_turns": 2,
                                 "usage": {"input_tokens": 300, "output_tokens": 20,
                                           "thinking_tokens": 4, "cache_read_tokens": 700}})])
        text, meta = o.unwrap_output(out + "\n")
        self.assertEqual(text, "All done\n")
        self.assertEqual(meta["session"], "c9")
        self.assertFalse(meta["is_error"])
        self.assertEqual(meta["tokens"], {"in": 1000, "cached": 700, "out": 24})

        # stopped before the result: what it said so far, stderr lines kept for classifying
        cut = "\n".join(out.splitlines()[:4]) + "\nerror: interrupted\n\n[orchestrator] IDLE: x\n"
        text, meta = o.unwrap_output(cut)
        self.assertFalse(meta["is_error"])  # no result event: the exit code decides
        self.assertEqual(meta["session"], "c9")
        self.assertEqual(meta["tokens"], {"in": 150, "cached": 50, "out": 5})
        self.assertIn("error: interrupted", text)
        self.assertIn(o.IDLE_MARK, text)
        self.assertTrue(text.startswith("All "))  # its words first; stderr after, at the tail
        self.assertIn("error: interrupted", meta["diagnostics"])

        # a limit message on stderr survives unwrapping, so it is still classified as a limit
        failed = "\n".join([ev("init", conversation_id="c9"),
                            "error: Individual quota reached. Resets in 1h2m3s.",
                            ev("result", result={"conversation_id": "c9", "status": "ERROR",
                                                 "response": ""})])
        text, meta = o.unwrap_output(failed)
        self.assertTrue(meta["is_error"])
        self.assertIn("Resets in 1h2m3s", text)

        # an error result with partial text keeps its error details
        partial = ev("result", result={"conversation_id": "c9", "status": "ERROR",
                                       "response": "half", "error": "quota exhausted"})
        text, meta = o.unwrap_output(partial)
        self.assertIn("quota exhausted", text)
        self.assertTrue(text.startswith("half"))  # error details after it, at the tail
        self.assertIn("quota exhausted", meta["diagnostics"])
        self.assertNotIn("half", meta["diagnostics"])

        # progress events of a new kind don't leak into the text; error events do
        noisy = "\n".join([ev("heartbeat", heartbeat={"n": 1}),
                           ev("error", error={"message": "rate limit hit"}),
                           ev("result", result={"conversation_id": "c9", "status": "SUCCESS",
                                                "response": "fine"})])
        text, _ = o.unwrap_output(noisy)
        self.assertNotIn("heartbeat", text)
        self.assertIn("rate limit hit", text)

        # a plain report line that happens to have an "event" key isn't a stream
        plain = 'report\n{"event": "launch", "summary": "x"}'
        self.assertEqual(o.unwrap_output(plain), (plain, {}))


class TestResetTimes(unittest.TestCase):
    def test_durations(self):
        base = dt.datetime(2026, 12, 11, 12, 28, tzinfo=dt.timezone.utc)
        t0 = base.timestamp()
        got = o.limit_reset_time("error: Individual quota reached. Please upgrade your subscription "
                                 "to increase your limits. Resets in 2h14m15s. (response may be truncated)", base)
        self.assertEqual(got, t0 + 2 * 3600 + 14 * 60 + 15 + 60)
        self.assertEqual(o.limit_reset_time("Resets in 59m25s.", base), t0 + 59 * 60 + 25 + 60)
        self.assertEqual(o.limit_reset_time("try again in 3 hours 5 minutes", base), t0 + 185 * 60 + 60)
        self.assertIsNone(o.limit_reset_time("resets in a while", base))


class TestWatchdog(LoopBase):
    def test_silent_agent_is_stopped_and_retried_with_a_note(self):
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["agents"]["A"]["progress_output"] = True
        cfg.update(agent_idle_minutes=0.01, agent_poll_seconds=0.1)
        self.config(cfg)
        self.plan("A", [{"sleep": 30}, OK_BUILD])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertIn("no activity for 0.01 min", json.dumps(st["history"]))
        self.assertIn("no activity (no steps or tool calls) for 0.01 minutes",
                      calls(self.prompts("A"))[1])
        first = sorted((self.root / "orchestrator" / "local" / "logs").glob("r01-implement-A-*"))[0]
        self.assertRegex(first.read_text(), r"\[orchestrator\] IDLE: no output for \d+ min "
                         r"\(\d+ min into the call\); last: working\.\.\.")

    def test_agent_printing_tool_calls_is_not_stopped(self):
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["agents"]["A"]["progress_output"] = True
        cfg.update(agent_idle_minutes=0.02, agent_poll_seconds=0.1)  # 1.2 s
        self.config(cfg)
        self.plan("A", [{**OK_BUILD, "ticks": [0.2, 15]}])  # 3 s in all, never quiet 1.2 s
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertEqual(len(calls(self.prompts("A"))), 1)

    def test_last_activity_names_the_last_step(self):
        log = self.root / "x.log"
        log.write_text("$ agy\n\n--- PROMPT ---\nhi\n\n--- OUTPUT ---\n")
        self.assertEqual(o.last_activity(log), "nothing since it started")
        with open(log, "a") as f:
            f.write(json.dumps({"event": "step_update", "step_update": {
                "step_index": 7, "state": "ACTIVE", "step_type": "tool",
                "tool_name": "run_command"}}) + "\n")
        self.assertEqual(o.last_activity(log), "step 7: run_command (active)")

    def test_quiet_agents_are_not_watched(self):
        self.cfg(agent_idle_minutes=0.01, agent_poll_seconds=0.1)
        self.plan("A", [{**OK_BUILD, "sleep": 1.5}])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertEqual(len(calls(self.prompts("A"))), 1)


class TestLighterPasses(LoopBase):
    def test_follow_up_review_uses_the_lighter_command(self):
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["agents"]["B"]["followup_review_cmd"] = FAKE + ["B", "{prompt}", "light"]
        self.config(cfg)
        self.plan("A", [OK_BUILD, FIXED])
        self.plan("B", [BUG, CLEAN])
        self.run_it()
        modes = [c.split("=====", 1)[0] for c in calls(self.prompts("B"))]
        self.assertEqual(modes, ["0 MODE=ro", "1 MODE=light"])

    def test_two_failed_verifies_in_a_row_use_the_full_model(self):
        p = o.Project(self.root)
        p.state["last_review"] = {"round": 1, "commit": "x"}
        self.assertTrue(o.light_fix_ok(p))
        p.state["verify_fail_streak"] = 2
        self.assertFalse(o.light_fix_ok(p))

    def test_fix_pass_resumes_the_builder_session(self):
        result = {"type": "result", "is_error": False, "session_id": "S1", "result": "done"}
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["agents"]["A"]["resume_args"] = ["resume-{session}"]
        cfg["resume_builder_session"] = True
        self.config(cfg)
        self.plan("A", [{**OK_BUILD, "say": json.dumps(result)}, {**FIXED, "say": json.dumps(result)}])
        self.plan("B", [BUG, CLEAN])
        self.run_it()
        modes = [c.split("=====", 1)[0] for c in calls(self.prompts("A"))]
        self.assertEqual(modes, ["0 MODE=rw", "1 MODE=resume-S1"])


class TestDoctor(LoopBase):
    def test_doctor_describes_the_project(self):
        self.cfg(verify_cmd="npm test", rerun_failed_cmd="auto")
        (self.root / "package.json").write_text(json.dumps({"scripts": {"test": "vitest run"}}))
        text = o.doctor_text(o.Project(self.root))
        self.assertIn("test runners seen in verify: vitest", text)
        self.assertIn("rerun of failed tests (up to 5): automatic for vitest", text)
        self.assertIn("coverage of changed lines: no coverage report found", text)

    def test_doctor_warns_when_agy_lacks_stream_json(self):
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["agents"]["A"].update(progress_output=True, cmd=["agy", "-p", "{prompt}"])
        self.config(cfg)
        self.assertIn("lacks --output-format stream-json", o.doctor_text(o.Project(self.root)))
        cfg["agents"]["A"]["cmd"] = ["agy", "--output-format", "stream-json", "-p", "{prompt}"]
        self.config(cfg)
        self.assertNotIn("stream-json", o.doctor_text(o.Project(self.root)))

    def test_quota_lines_say_points_used(self):
        p = o.Project(self.root)
        p.state["usage"] = [{"t": 1, "round": 1, "agent": "agy", "role": "builder",
                             "label": "implement", "secs": 60, "exit": 0, "kind": None,
                             "quota": {"Gemini Models Five Hour Limit Remaining": [60, 19]}}]
        text = o.usage_summary(p)
        self.assertIn("quota used: Gemini Models Five Hour Limit: 41 percentage points", text)



# fails until passed.flag exists, printing a parsable failure
GATED = ("import sys, os\nprint('collected 1 item')\nok = os.path.exists('passed.flag')\n"
         "print('1 passed' if ok else 'FAILED tests/test_app.py::test_value - assert 1 == 2')\n"
         "sys.exit(0 if ok else 1)\n")


class TestReviewBeforeVerify(LoopBase):
    def out(self, name):
        return self.root / "orchestrator/local/out" / name

    def test_finding_is_fixed_before_the_only_verify(self):
        self.cfg(verify_cmd="true", fail_on_zero_tests=False, review_before_verify=True)
        self.plan("A", [OK_BUILD, FIXED])
        self.plan("B", [BUG, CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertFalse(self.out("verify-r01.txt").exists())  # round 1: reviewed, never verified
        self.assertTrue(self.out("verify-r02.txt").exists())
        reviews = calls(self.prompts("B"))
        self.assertEqual(len(reviews), 2)  # no third review after the passing verify
        for review in reviews:
            self.assertIn("hasn't run on this code yet", review)
            self.assertIn("Don't run the tests or the verification yourself", review)
        fix = calls(self.prompts("A"))[1]
        self.assertIn("Verification output: none yet", fix)
        self.assertNotIn("FAILED TESTS last round", fix)

    def test_clean_review_then_passing_verify_is_done(self):
        self.cfg(verify_cmd="true", fail_on_zero_tests=False, review_before_verify=True)
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual((st["status"], st["round"]), ("done", 1))
        self.assertTrue(self.out("verify-r01.txt").exists())
        self.assertEqual(len(calls(self.prompts("B"))), 1)

    def test_failed_verify_after_a_clean_review(self):
        self.script("t.py", GATED)
        self.cfg(verify_cmd=f"{PY} t.py", review_before_verify=True, rerun_failed_cmd=False)
        self.plan("A", [OK_BUILD, {**OK_BUILD, "write": {"passed.flag": "1"}}])
        self.plan("B", [CLEAN, CLEAN])
        st = self.run_it()
        self.assertEqual((st["status"], st["round"]), ("done", 2))
        fix = calls(self.prompts("A"))[1]
        self.assertIn("FAILED TESTS last round", fix)  # the failures go straight back
        self.assertEqual(len(calls(self.prompts("B"))), 2)  # the fix is reviewed, then verified

    def test_stale_failures_are_not_shown_after_an_unverified_build(self):
        # round 1 fails verify; round 2's fix is reviewed (finding) before it is verified, so
        # round 3's fix must not be told round 1's failures are "last round"
        self.script("t.py", GATED)
        self.cfg(verify_cmd=f"{PY} t.py", review_before_verify=True, rerun_failed_cmd=False)
        self.plan("A", [OK_BUILD, FIXED, {**OK_BUILD, "write": {"passed.flag": "1"}}])
        self.plan("B", [CLEAN, BUG, CLEAN])
        st = self.run_it()
        self.assertEqual((st["status"], st["round"]), ("done", 3))
        fix3 = calls(self.prompts("A"))[2]
        self.assertNotIn("FAILED TESTS last round", fix3)
        self.assertIn("Verification output: none yet", fix3)

    def test_auto_uses_the_last_verify_time(self):
        self.cfg(verify_cmd="true", fail_on_zero_tests=False)
        p = o.Project(self.root)
        self.assertFalse(o.review_first(p))  # never measured: verify first
        o.save_verify_secs(p, 600)
        self.assertTrue(o.review_first(p))
        o.save_verify_secs(p, 30)
        self.assertFalse(o.review_first(p))
        o.save_verify_secs(p, 600)
        self.cfg(verify_cmd="false")  # a different command: the old time doesn't apply
        self.assertFalse(o.review_first(o.Project(self.root)))
        self.cfg(verify_cmd="true", review_before_verify=False)
        self.assertFalse(o.review_first(o.Project(self.root)))

    def test_auto_verify_command_keeps_verify_first(self):
        self.cfg(verify_cmd="auto", review_before_verify=True)
        p = o.Project(self.root)
        self.assertFalse(o.review_first(p))  # the reviewer must judge the command by its output

    def test_a_run_records_verify_time_for_the_next(self):
        self.cfg(verify_cmd="true", fail_on_zero_tests=False)
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        self.run_it()
        saved = json.loads((self.root / "orchestrator/local/verify-time.json").read_text())
        self.assertEqual(saved["cmd"], "true")

    def test_unverified_review_gets_no_stale_coverage(self):
        p = o.Project(self.root)
        p.state["unverified"] = True
        self.assertIn("not available yet", o.coverage_text(p, None))

    def test_builders_get_the_self_check(self):
        implement, fix = o.render("implement.md"), o.render("fix.md")
        for prompt in (implement, fix):
            self.assertIn("SELF-CHECK before your final checks and report", prompt)
        self.assertIn("5. SELF-CHECK", implement)
        self.assertIn("3. SELF-CHECK", fix)

    def test_fast_failure_does_not_lower_the_verify_time(self):
        self.cfg(verify_cmd="false", fail_on_zero_tests=False, rerun_failed_cmd=False)
        p = o.Project(self.root)
        p.out.mkdir(parents=True, exist_ok=True)
        o.save_verify_secs(p, 840)
        o.run_verify(p)  # fails in milliseconds
        self.assertEqual(o.last_verify_secs(p), 840)
        self.cfg(verify_cmd="true")
        p = o.Project(self.root)
        o.save_verify_secs(p, 840)
        o.run_verify(p)  # a full pass sets the real time
        self.assertLess(o.last_verify_secs(p), 60)

    def test_verify_time_survives_reset(self):
        p = o.Project(self.root)
        o.save_verify_secs(p, 700)
        p.out.mkdir(parents=True, exist_ok=True)
        o.archive_run(p)
        self.assertEqual(o.last_verify_secs(o.Project(self.root)), 700)

    def test_unreadable_verify_time_is_ignored(self):
        p = o.Project(self.root)
        p.sd.mkdir(parents=True, exist_ok=True)
        for junk in ("[1, 2]", '{"secs": "ten", "cmd": null}', "not json"):
            o.verify_time_path(p).write_text(junk)
            self.assertIsNone(o.last_verify_secs(p))

    def test_string_false_turns_it_off(self):
        self.cfg(verify_cmd="true", review_before_verify="false")
        p = o.Project(self.root)
        self.assertFalse(o.review_first(p))
        self.assertEqual(o.review_first_desc(p), "off")
        self.cfg(verify_cmd="auto", review_before_verify=True)
        self.assertTrue(o.review_first_desc(o.Project(self.root)).startswith("off ("))

    def test_reviewer_may_not_run_verify_on_unverified_code(self):
        self.cfg(verify_cmd="npm test && npm run e2e")
        p = o.Project(self.root)
        self.assertIn("npm test", o.review_allowed(p))
        p.state["unverified"] = True
        allowed = o.review_allowed(p)
        self.assertNotIn("npm test", allowed)
        self.assertNotIn("npm test && npm run e2e", allowed)

    def test_files_changed_during_verify_are_reviewed(self):
        # autofix writes a file after the clean review: that change must be reviewed too
        self.script("t.py", GATED)
        self.cfg(verify_cmd=f"{PY} t.py", review_before_verify=True, rerun_failed_cmd=False,
                 autofix_cmd="touch passed.flag")
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN, CLEAN])
        st = self.run_it()
        self.assertEqual((st["status"], st["round"]), ("done", 1))
        self.assertEqual(len(calls(self.prompts("B"))), 2)
        self.assertIn("files changed during verify", self.root.joinpath(
            "orchestrator/local/state.json").read_text())

    def test_fix_that_changes_nothing_stalls_without_another_verify(self):
        self.script("t.py", GATED)
        self.cfg(verify_cmd=f"{PY} t.py", review_before_verify=True, rerun_failed_cmd=False)
        self.plan("A", [OK_BUILD, {"report": {"summary": "nothing to do", "questions": []}}])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "stalled")
        self.assertFalse(self.out("verify-r02.txt").exists())
        self.assertEqual(len(calls(self.prompts("B"))), 1)

    def test_findings_on_the_last_round_are_capped(self):
        self.cfg(verify_cmd="true", fail_on_zero_tests=False, review_before_verify=True, max_rounds=1)
        self.plan("A", [OK_BUILD])
        self.plan("B", [BUG])
        st = self.run_it()
        self.assertEqual(st["status"], "capped")
        self.assertFalse(self.out("verify-r01.txt").exists())

    def test_fix_after_a_clean_review_is_told_not_to_read_it(self):
        self.script("t.py", GATED)
        self.cfg(verify_cmd=f"{PY} t.py", review_before_verify=True, rerun_failed_cmd=False)
        self.plan("A", [OK_BUILD, {**OK_BUILD, "write": {"passed.flag": "1"}}])
        self.plan("B", [CLEAN, CLEAN])
        self.run_it()
        self.assertIn("clean: no actionable findings, so don't read it", calls(self.prompts("A"))[1])


if __name__ == "__main__":
    unittest.main()
