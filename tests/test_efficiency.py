"""Token efficiency: change context for the reviewer, skipping reviews of failed verifies,
fix_cmd, and fallback chains."""
import json
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_orchestrate import Base, OK_BUILD, CLEAN, FAKE, finding, o  # noqa: E402

BUG = {"report": {"summary": "bug", "findings": [finding("off by one")]}}
FIXED = {"report": {"summary": "fixed", "questions": []}, "write": {"app.py": "print(2)\n"}}


def calls(text):
    return text.split("=====CALL ")[1:]


class TestReviewContext(Base):
    def test_first_review_gets_base_commit_stat_and_diff(self):
        build = {**OK_BUILD, "write": {**OK_BUILD["write"], "orchestrator/STATUS.md": "all done\n"}}
        self.plan("A", [build])
        self.plan("B", [CLEAN])
        st = self.run_it()
        prompt = calls(self.prompts("B"))[0]
        self.assertIn(f"the run started from commit {st['base_commit'][:12]}", prompt)
        self.assertIn("app.py", prompt)
        self.assertIn("+print(1)", prompt)
        self.assertNotIn("all done", prompt)          # orchestrator/ files are left out
        self.assertNotIn("FOLLOW-UP", prompt)
        self.assertEqual(st["last_review"]["round"], 1)

    def test_follow_up_review_is_scoped_to_the_fix(self):
        self.plan("A", [OK_BUILD, FIXED])
        self.plan("B", [BUG, CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        second = calls(self.prompts("B"))[1]
        self.assertIn("FOLLOW-UP REVIEW: round 1 was reviewed", second)
        self.assertIn("- off by one:", second)
        self.assertIn("-print(1)\n+print(2)", second)  # the fix's own diff
        self.assertIn("whether each finding above is resolved", second)
        self.assertIn("What the builder reported since then", second)
        self.assertIn("round 2 fix: fixed", second)

    def test_long_diff_is_left_out(self):
        self.config({**json.loads((self.root / "orchestrator" / "config.json").read_text()),
                     "review_diff_max_lines": 1})
        self.plan("A", [{**OK_BUILD, "write": {"app.py": "a\nb\nc\n"}}])
        self.plan("B", [CLEAN])
        self.run_it()
        prompt = self.prompts("B")
        self.assertIn("too long to include", prompt)
        self.assertNotIn("<<<DIFF", prompt)

    def test_base_commit_recovered_for_older_runs(self):
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        st = self.run_it()
        p = o.Project(self.root)
        recorded = p.state.pop("base_commit")
        self.assertEqual(o.base_commit(p), recorded)
        self.assertTrue(st["base_commit"])


class TestReviewContextEdges(Base):
    def test_diff_text_is_not_substituted(self):
        self.plan("A", [{**OK_BUILD, "write": {"tpl.txt": "x {{directive}} y {{terminal}} z\n"}}])
        self.plan("B", [CLEAN])
        self.run_it()
        self.assertIn("+x {{directive}} y {{terminal}} z", self.prompts("B"))

    def test_human_decisions_reach_the_reviewer(self):
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        self.run_it()
        p = o.Project(self.root)
        o.add_questions(p, ["Which colour?"], "review")
        qs = o.load_questions(p)
        qs[0].update(status="answered", answer="Ultramarine")
        o.write_questions(p, qs)
        block = o.changes_block(p)
        self.assertIn("Which colour?", block)
        self.assertIn("ANSWER: Ultramarine", block)

    def test_reset_archives_the_previous_run_and_its_questions(self):
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        self.run_it()
        p = o.Project(self.root)
        o.add_questions(p, ["Old question?"], "review")
        qs = o.load_questions(p)
        qs[0].update(status="applied", answer="old answer")
        o.write_questions(p, qs)
        self.commit_all()
        local = self.root / "orchestrator" / "local"
        self.assertTrue((local / "out" / "review-r01.json").exists())
        (self.root / ".fake" / "A.n").unlink()
        (self.root / ".fake" / "B.n").unlink()
        self.plan("A", [{**OK_BUILD, "write": {"app.py": "print(5)\n"}}])
        o.cmd_run(type("A", (), {"project": str(self.root), "reset": True}))
        archived = list((local / "previous").glob("*/out/review-r01.json"))
        self.assertEqual(len(archived), 1)
        st = json.loads((local / "state.json").read_text())
        self.assertEqual((st["status"], st["first_qid"]), ("done", 2))
        new_review = calls(self.prompts("B"))[-1]
        self.assertNotIn("Old question?", new_review)
        self.assertNotIn("old answer", o.changes_block(o.Project(self.root)))

    def test_base_commit_recovery_uses_the_current_run(self):
        (self.root / "old.txt").write_text("old run\n")
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True)
        subprocess.run(["git", "commit", "-qm", "orchestrator: round 1 implement"], cwd=self.root, check=True)
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        st = self.run_it()
        p = o.Project(self.root)
        p.state.pop("base_commit")
        self.assertEqual(o.base_commit(p), st["base_commit"])

    def test_subfolder_project_commits_and_shows_relative_paths(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name) / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            subprocess.run(["git", "config", k, v], cwd=repo, check=True)
        (repo / "other.txt").write_text("outside the project\n")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
        self.root = repo / "platform"
        o.cmd_init(type("A", (), {"project": str(self.root)}))
        (self.root / ".fake").mkdir()
        with open(repo / ".git" / "info" / "exclude", "a") as f:
            f.write("/platform/.fake/\n")  # the fake agents' bookkeeping is not project work
        self.config({})
        (repo / "other.txt").write_text("changed outside\n")  # must not be swept into commits
        subprocess.run(["git", "commit", "-qam", "outside"], cwd=repo, check=True)
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        log = subprocess.run(["git", "log", "--oneline"], cwd=repo, capture_output=True, text=True).stdout
        self.assertIn("round 1 implement", log)
        prompt = self.prompts("B")
        self.assertIn("\napp.py | 1 +", prompt)
        self.assertNotIn("platform/app.py", prompt)


class TestSkipReviewOnFailedVerify(Base):
    def setUp(self):
        super().setUp()
        self.config({**json.loads((self.root / "orchestrator" / "config.json").read_text()),
                     "verify_cmd": "test -f fixed.txt", "fail_on_zero_tests": False})

    def test_failed_verify_goes_straight_to_fix(self):
        self.plan("A", [OK_BUILD, {**OK_BUILD, "write": {"fixed.txt": "x"}}])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual((st["status"], st["round"]), ("done", 2))
        self.assertEqual(len(calls(self.prompts("B"))), 1)  # reviewed once, after it went green
        self.assertIn("skipping the review", json.dumps(st["history"]))
        self.assertIn("so there was no review", calls(self.prompts("A"))[1])

    def test_capped_when_still_failing(self):
        self.config({**json.loads((self.root / "orchestrator" / "config.json").read_text()),
                     "max_rounds": 2})
        self.plan("A", [OK_BUILD, {**OK_BUILD, "write": {"app.py": "print(2)\n"}}])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "capped")
        self.assertEqual(self.prompts("B"), "")
        self.assertIn("verification still failing", json.dumps(st["history"]))

    def test_stalled_when_fix_changes_nothing(self):
        self.plan("A", [OK_BUILD])  # the fix pass rewrites the same file: no change
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual((st["status"], st["round"]), ("stalled", 2))
        self.assertIn("last fix pass changed nothing", json.dumps(st["history"]))

    def test_fix_after_skip_points_at_latest_review(self):
        self.config({**json.loads((self.root / "orchestrator" / "config.json").read_text()),
                     "verify_cmd": "test ! -f broken.txt", "max_rounds": 5})
        self.plan("A", [OK_BUILD,
                        {**FIXED, "write": {"app.py": "print(2)\n", "broken.txt": "x"}},
                        {**FIXED, "write": {"app.py": "print(3)\n"}}])
        (self.root / "cleanup.sh").write_text("")
        self.plan("B", [BUG, CLEAN])
        # round 3's fix must also remove broken.txt for verify to pass; the fake can't delete,
        # so check the prompt and stop there
        self.config({**json.loads((self.root / "orchestrator" / "config.json").read_text()),
                     "max_rounds": 3})
        self.run_it()
        third = calls(self.prompts("A"))[2]
        self.assertIn("The latest review is `orchestrator/local/out/review-r01.json` from round 1", third)

    def test_option_restores_review(self):
        self.config({**json.loads((self.root / "orchestrator" / "config.json").read_text()),
                     "review_when_verify_fails": True})
        self.plan("A", [OK_BUILD, {**OK_BUILD, "write": {"fixed.txt": "x"}}])
        self.plan("B", [CLEAN, CLEAN])
        self.run_it()
        self.assertEqual(len(calls(self.prompts("B"))), 2)


class TestAgentChoice(Base):
    def test_fix_cmd_used_for_fix_passes_only(self):
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["agents"]["A"]["fix_cmd"] = FAKE + ["A", "{prompt}", "light"]
        self.config(cfg)
        self.plan("A", [OK_BUILD, FIXED])
        self.plan("B", [BUG, CLEAN])
        self.run_it()
        modes = [c.split("=====", 1)[0] for c in calls(self.prompts("A"))]
        self.assertEqual(modes, ["0 MODE=rw", "1 MODE=light"])

    def test_fallback_chain_order(self):
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["agents"]["C"] = {"cmd": FAKE + ["C", "{prompt}"]}
        cfg["fallbacks"] = {"A": ["C", "B"]}
        cfg["limit_retry_minutes"] = 10
        self.config(cfg)
        self.plan("A", [{"say": "You've hit your usage limit", "exit": 1}])
        self.plan("C", [OK_BUILD])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertIn("BUILDER", self.prompts("C"))
        self.assertNotIn("BUILDER", self.prompts("B"))
        self.assertIn("Meanwhile C takes over as builder", self.outbox())

    def test_failing_stand_in_is_dropped_for_the_next(self):
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["agents"]["C"] = {"cmd": FAKE + ["C", "{prompt}"]}
        cfg["agents"]["D"] = {"cmd": FAKE + ["D", "{prompt}"]}
        cfg["fallbacks"] = {"A": ["C", "D"]}
        cfg["limit_retry_minutes"] = 10
        self.config(cfg)
        self.plan("A", [{"say": "You've hit your usage limit", "exit": 1}])
        self.plan("C", [{"say": "unknown model", "exit": 2}])
        self.plan("D", [OK_BUILD])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertIn("stand-in C failed implement repeatedly", json.dumps(st["history"]))
        self.assertIn("BUILDER", self.prompts("D"))

    def test_empty_fallback_list_means_none_and_no_busy_loop(self):
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["fallbacks"] = {"A": []}
        cfg["limit_retry_minutes"] = 0.01  # 0.6s
        self.config(cfg)
        self.commit_all()
        p = o.Project(self.root)
        p.state["limited_until"] = {"B": 1.0}  # long expired: must not be slept on
        p.save()
        self.plan("A", [{"say": "You've hit your usage limit", "exit": 1}, OK_BUILD])
        self.plan("B", [CLEAN])
        import time as _t
        t0 = _t.time()
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertNotIn("BUILDER", self.prompts("B"))  # B never stood in
        self.assertGreater(_t.time() - t0, 0.5)         # it waited for A's reset

    def test_fix_cmd_escalates_on_repeated_finding(self):
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["agents"]["A"]["fix_cmd"] = FAKE + ["A", "{prompt}", "light"]
        cfg["max_rounds"] = 3
        self.config(cfg)
        self.plan("A", [OK_BUILD, FIXED, {**FIXED, "write": {"app.py": "print(3)\n"}}])
        # round 2 repeats "off by one" (with something new, so it isn't a stall)
        self.plan("B", [BUG, {"report": {"summary": "s", "findings": [finding("Off by one!"),
                                                                       finding("typo")]}}, CLEAN])
        self.run_it()
        modes = [c.split("=====", 1)[0] for c in calls(self.prompts("A"))]
        self.assertEqual(modes, ["0 MODE=rw", "1 MODE=light", "2 MODE=rw"])

    def test_default_chains_use_agy_claude_first(self):
        from unittest import mock
        mock.patch.object(o.shutil, "which", lambda c: "/bin/" + c).start()
        self.addCleanup(mock.patch.stopall)
        p = type("P", (), {"cfg": o.DEFAULT_CONFIG, "state": {"limited_until": {"claude": 9e18}}})
        self.assertEqual(o.pick_agent(p, "builder"), "agy-claude")
        p.state["limited_until"] = {"agy": 9e18}
        self.assertEqual(o.pick_agent(p, "reviewer"), "agy-claude")
        p.state["limited_until"] = {"agy": 9e18, "agy-claude": 9e18}
        self.assertEqual(o.pick_agent(p, "reviewer"), "claude")
        agy_claude = o.DEFAULT_CONFIG["agents"]["agy-claude"]
        self.assertIn("--model", agy_claude["cmd"])
        self.assertIn("plan", agy_claude["review_cmd"])
        mock.patch.object(o.shutil, "which", lambda c: None if c == "agy" else "/bin/" + c).start()
        p.state["limited_until"] = {"claude": 9e18}
        self.assertIsNone(o.pick_agent(p, "builder"))  # agy not installed: no stand-in


if __name__ == "__main__":
    unittest.main()
