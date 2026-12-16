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
        self.assertIn("printed nothing for 0.01 min", json.dumps(st["history"]))
        self.assertIn("printed nothing for 0.01 minutes", calls(self.prompts("A"))[1])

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


if __name__ == "__main__":
    unittest.main()
