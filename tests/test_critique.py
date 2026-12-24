import json, os, subprocess, sys, unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_orchestrate import Base, FAKE, o  # noqa: E402

GOOD = ("## Findings\n\n### C-01 [blocker] Wrong path\n**Problem:** x\n\n"
        "### C-02 [minor] Vague\n**Problem:** y\n\n### C-03 [major] Trap\n\n"
        "## Verdict\nReady after the fixes above. C-01 is the blocker.\n")
DENIED = {"conversation_id": "c", "status": "SUCCESS", "response": "",
          "denied_actions": [{"action": "command", "display_name": "Bash"}]}
RUN_CMD = json.dumps({"event": "step_update", "step_update": {
    "tool_name": "run_command", "state": "DONE",
    "tool_info": {"parameters": {"CommandLine": "git status && git branch"}}}})


class CritiqueBase(Base):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(o, "os_sandbox_present", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def config(self, extra):
        fake = {"env": {"FAKE_AGENT_DIR": str(self.root / ".fake")}}
        cfg = {"agents": {
            "A": {"cmd": FAKE + ["A", "{prompt}"], "review_cmd": FAKE + ["A", "{prompt}", "ro"], **fake},
            "B": {"cmd": FAKE + ["B", "{prompt}"],
                  "review_cmd": FAKE + ["B", "{prompt}", "ro", "{review_settings}"],
                  "critique_cmd": FAKE + ["B", "{prompt}", "ro", "--sandbox", "{critique_settings}"],
                  **fake}},
            "fallbacks": {}}
        cfg.update(extra)
        super().config(cfg)

    def critique(self, agent=None):
        o.cmd_critique(type("A", (), {"project": str(self.root), "agent": agent}))

    def calls(self, agent):
        p = self.root / ".fake" / f"{agent}.calls"
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    def outputs(self):
        return sorted((self.root / "orchestrator" / "local").glob("spec-critique-*.md"))


class TestCritique(CritiqueBase):
    def test_success_writes_the_critique_and_counts_findings(self):
        self.commit_all()
        self.plan("B", [{"say": GOOD}])
        with mock.patch("builtins.print") as out:
            self.critique()
        [path] = self.outputs()
        self.assertIn("spec-critique-B-", path.name)
        self.assertEqual(path.read_text(), GOOD)
        printed = "\n".join(str(c.args[0]) for c in out.call_args_list)
        self.assertIn("1 blocker, 1 major, 1 minor", printed)
        self.assertEqual(self.prompts("A"), "")  # no fallback needed
        self.assertIn("ADVERSARIAL SPEC CRITIC", self.prompts("B"))
        self.assertTrue(list((self.root / "orchestrator" / "local" / "logs").glob("critique-B-*.log")))

    def test_runs_in_the_project_and_leaves_no_backup_when_nothing_changed(self):
        self.commit_all()
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root, capture_output=True,
                              text=True).stdout
        (self.root / "orchestrator" / "SPEC.md").write_text("draft spec rev 3\n")
        self.plan("B", [{"say": GOOD, "read": ["orchestrator/SPEC.md"]}])
        self.critique()
        self.assertEqual(Path(self.calls("B")[0]["cwd"]).resolve(), self.root.resolve())
        self.assertIn("draft spec rev 3", (self.root / ".fake" / "B.reads").read_text())
        sd = self.root / "orchestrator" / "local"
        self.assertEqual(list((sd / "critique-backup").glob("*")), [])
        self.assertFalse((sd / "state.json").exists())  # no run state
        self.assertEqual(subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root,
                                        capture_output=True, text=True).stdout, head)
        self.assertIn("Read(~/.config/dev-orchestrator/**)",
                      (self.root / ".claude" / "settings.local.json").read_text())

    def test_a_change_during_the_critique_is_reported_with_a_backup(self):
        self.commit_all()
        (self.root / "orchestrator" / "SPEC.md").write_text("draft spec rev 3\n")
        (self.root / "notes.md").write_text("my notes\n")
        self.plan("B", [{"say": GOOD, "write": {"orchestrator/SPEC.md": "clobbered\n",
                                                "stray.txt": "x"}}])
        with self.assertRaises(SystemExit) as e:
            self.critique()
        msg = str(e.exception.code)
        self.assertIn("changed during the critique: orchestrator/SPEC.md, stray.txt", msg)
        self.assertEqual(len(self.outputs()), 1)  # the critique itself is still written
        [backup] = (self.root / "orchestrator" / "local" / "critique-backup").iterdir()
        self.assertEqual((backup / "orchestrator" / "SPEC.md").read_text(), "draft spec rev 3\n")
        self.assertEqual((backup / "notes.md").read_text(), "my notes\n")
        self.assertIn(f"orchestrator/local/critique-backup/{backup.name}", msg)

    def test_a_reset_branch_is_reported(self):
        self.commit_all()
        subprocess.run(["git", "commit", "-qm", "second", "--allow-empty"], cwd=self.root, check=True)
        self.plan("B", [{"say": GOOD, "write": {}}])
        real = o.critique_attempt
        def resetting(*a, **kw):
            subprocess.run(["git", "reset", "-q", "--hard", "HEAD~1"], cwd=self.root, check=True)
            return real(*a, **kw)
        with mock.patch.object(o, "critique_attempt", resetting), self.assertRaises(SystemExit) as e:
            self.critique()
        self.assertIn("HEAD (the current commit or branch)", str(e.exception.code))

    def test_old_backups_are_pruned(self):
        dest = self.root / "orchestrator" / "local" / "critique-backup"
        for i in range(7):
            (dest / f"2026010{i}-000000").mkdir(parents=True)
        (self.root / "x.txt").write_text("x")
        o.backup_uncommitted(o.Project(self.root), {"x.txt": "h"}, dest / "20261224-000000")
        o.prune_backups(dest)
        self.assertEqual(len(list(dest.iterdir())), o.BACKUPS_KEPT)
        self.assertTrue((dest / "20261224-000000" / "x.txt").exists())

    def test_sandboxed_command_allows_everything_only_with_sandbox(self):
        self.commit_all()
        self.plan("B", [{"say": GOOD}])
        self.critique()
        argv = self.calls("B")[0]["argv"]
        self.assertIn("--sandbox", argv)
        settings = json.loads(argv[-1])
        self.assertEqual(settings["permissions"]["allow"], ["command(*)"])
        self.assertTrue(settings["enableTerminalSandbox"])
        self.assertIn("runs in a sandbox", self.prompts("B"))

    def test_allow_everything_without_sandbox_flag_is_refused(self):
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["agents"]["B"]["critique_cmd"] = FAKE + ["B", "{prompt}", "ro", "{critique_settings}"]
        (self.root / "orchestrator" / "config.json").write_text(json.dumps(cfg))
        self.commit_all()
        self.plan("A", [{"say": GOOD}])
        self.critique()  # falls back to A
        self.assertEqual(self.calls("B"), [])
        self.assertIn("without --sandbox", self.outputs()[0].read_text())

    def test_allow_list_mode_excludes_the_verify_command(self):
        self.config({"verify_cmd": "npm run danger-verify", "critique_sandbox": False})
        self.commit_all()
        self.plan("B", [{"say": GOOD}])
        self.critique()
        argv = self.calls("B")[0]["argv"]
        self.assertNotIn("--sandbox", argv)
        allowed = json.loads(argv[-1])["permissions"]["allow"]
        self.assertIn("command(git diff)", allowed)
        self.assertNotIn("command(*)", allowed)
        self.assertFalse(any("danger-verify" in a for a in allowed))
        self.assertNotIn("danger-verify", self.prompts("B"))
        self.assertIn("one simple command at a time", self.prompts("B"))

    def test_no_os_sandbox_falls_back_to_the_allow_list(self):
        self.commit_all()
        self.plan("B", [{"say": GOOD}])
        with mock.patch.object(o, "os_sandbox_present", return_value=False):
            self.critique()
        self.assertNotIn("--sandbox", self.calls("B")[0]["argv"])

    def test_denied_empty_response_retries_then_falls_back(self):
        self.commit_all()
        self.plan("B", [{"say": RUN_CMD, "agy_result": DENIED}])
        self.plan("A", [{"say": GOOD}])
        with mock.patch("builtins.print") as out:
            self.critique()
        self.assertEqual(len(self.calls("B")), 2)
        self.assertIn("NOTE: your previous attempt", self.prompts("B").split("=====CALL 1")[1])
        self.assertIn("git status && git branch", self.prompts("B").split("=====CALL 1")[1])
        self.assertEqual(len(self.calls("A")), 1)
        [path] = self.outputs()
        self.assertIn("spec-critique-A-", path.name)
        text = path.read_text()
        self.assertTrue(text.startswith("_Critique by A, after: B (attempt 1): Bash refused"))
        self.assertIn(GOOD, text)
        printed = "\n".join(str(c.args[0]) for c in out.call_args_list)
        self.assertIn("(after: B (attempt 1)", printed)

    def test_every_attempt_failing_exits_non_zero_with_the_reason(self):
        self.commit_all()
        self.plan("B", [{"say": RUN_CMD, "agy_result": DENIED}])
        self.plan("A", [{"say": ""}])
        with self.assertRaises(SystemExit) as e:
            self.critique()
        msg = str(e.exception.code)
        self.assertIn("critique failed", msg)
        self.assertIn("last command: `git status && git branch`", msg)
        self.assertIn("A (attempt 2): empty response", msg)
        self.assertEqual(self.outputs(), [])

    def test_unfinished_critique_counts_as_failed(self):
        self.commit_all()
        self.plan("B", [{"say": "### C-01 [major] half done"}, {"say": GOOD}])
        self.critique()
        self.assertEqual(len(self.calls("B")), 2)
        self.assertIn("spec-critique-B-", self.outputs()[0].name)

    def test_refused_while_a_run_holds_the_lock(self):
        self.commit_all()
        sd = self.root / "orchestrator" / "local"
        sd.mkdir(parents=True, exist_ok=True)
        (sd / "run.pid").write_text(str(os.getpid()))
        with self.assertRaises(SystemExit) as e:
            self.critique()
        self.assertIn("in progress", str(e.exception.code))
        self.assertEqual(self.calls("B"), [])

    def test_agent_option_picks_the_critic(self):
        self.commit_all()
        self.plan("A", [{"say": GOOD}])
        self.critique(agent="A")
        self.assertEqual(self.calls("B"), [])
        self.assertIn("ro", self.calls("A")[0]["argv"])  # A's read-only review_cmd
        self.assertIn("no terminal", self.prompts("A"))

    def test_read_dirs_turn_the_sandbox_off(self):
        self.config({"read_dirs": ["../shared"]})
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["agents"]["B"]["add_dir_flag"] = None  # the fake agent takes no flags
        (self.root / "orchestrator" / "config.json").write_text(json.dumps(cfg))
        self.commit_all()
        self.plan("B", [{"say": GOOD}])
        self.critique()
        argv = self.calls("B")[0]["argv"]
        self.assertNotIn("--sandbox", argv)
        self.assertNotIn("command(*)", argv[-1])

    def test_sandbox_failure_retries_with_the_allow_list(self):
        self.commit_all()
        self.plan("B", [{"say": "bwrap: creating new namespace failed: Operation not permitted",
                         "agy_result": {"conversation_id": "c", "status": "SUCCESS", "response": ""}},
                        {"say": GOOD}])
        self.critique()
        first, second = [c["argv"] for c in self.calls("B")]
        self.assertIn("--sandbox", first)
        self.assertNotIn("--sandbox", second)
        self.assertNotIn("command(*)", second[-1])
        self.assertIn("spec-critique-B-", self.outputs()[0].name)

    def test_critique_that_discusses_auth_limits_and_sandboxes_is_not_a_failure(self):
        self.commit_all()
        text = ("## Findings\n\n### C-01 [major] 401 Unauthorized not logged in; rate limit 429; "
                "the iframe sandbox is disabled; cannot prompt for consent\n\n## Verdict\nok\n")
        self.plan("B", [{"agy_result": {"conversation_id": "c", "status": "SUCCESS", "response": text}}])
        self.critique()
        self.assertEqual(len(self.calls("B")), 1)
        self.assertIn("C-01 [major]", self.outputs()[0].read_text())

    def test_a_usage_limit_moves_on_without_a_retry(self):
        self.commit_all()
        self.plan("B", [{"say": "Error: quota exhausted", "exit": 1}])
        self.plan("A", [{"say": GOOD}])
        self.critique()
        self.assertEqual(len(self.calls("B")), 1)
        self.assertIn("B (attempt 1): usage limit reached", self.outputs()[0].read_text())

    def test_builder_as_critic_falls_back_to_the_reviewer(self):
        self.config({"fallbacks": {"A": ["@other"]}})
        self.commit_all()
        self.plan("A", [{"say": ""}])
        self.plan("B", [{"say": GOOD}])
        self.critique(agent="A")
        self.assertIn("spec-critique-B-", self.outputs()[0].name)

    def test_cli_and_doctor(self):
        self.commit_all()
        self.plan("B", [{"say": GOOD}])
        o.main(["critique", "--agent", "B", str(self.root)])
        self.assertEqual(len(self.outputs()), 1)
        line = o.critique_line(o.Project(self.root))
        self.assertIn("B (terminal sandbox, any command)", line)
        self.assertIn("A (read-only tools)", line)
        self.config({"critique_sandbox": False})
        self.assertIn("B (allow list: critique_sandbox is false)",
                      o.critique_line(o.Project(self.root)))

    def test_run_and_doctor_say_when_the_spec_has_no_current_critique(self):
        self.commit_all()
        proj = o.Project(self.root)
        self.assertEqual(o.critique_status(proj), ("never run on this project (`critique` before a run)", True))
        self.plan("B", [{"say": GOOD}])
        self.critique()
        line, suggest = o.critique_status(o.Project(self.root))
        self.assertIn("SPEC.md unchanged since", line)
        self.assertFalse(suggest)
        self.assertIn("spec critique: last ", o.doctor_text(o.Project(self.root)))
        (self.root / "orchestrator" / "SPEC.md").write_text("rev 4\n")
        line, suggest = o.critique_status(o.Project(self.root))
        self.assertIn("SPEC.md has changed since", line)
        self.assertTrue(suggest)

    def test_run_prints_the_hint_at_a_fresh_start_only(self):
        import test_orchestrate as t
        self.plan("A", [t.OK_BUILD])
        self.plan("B", [t.CLEAN])
        with mock.patch.object(o, "log", wraps=o.log) as logged:
            self.run_it()
        self.assertTrue(any("spec critique: never run" in str(c.args[0]) for c in logged.call_args_list))

    def test_a_run_by_another_user_counts_as_running(self):
        sd = self.root / "orchestrator" / "local"
        sd.mkdir(parents=True, exist_ok=True)
        (sd / "run.pid").write_text("4242")
        with mock.patch.object(o.os, "kill", side_effect=PermissionError):
            self.assertEqual(o.running_pid(sd), 4242)
        (sd / "run.pid").write_text("0")
        self.assertIsNone(o.running_pid(sd))


class TestWorkState(Base):
    def git(self, *args, cwd=None):
        subprocess.run(["git", *args], cwd=cwd or self.root, check=True, capture_output=True)

    def test_subfolder_project_paths_and_changes(self):
        top = Path(self.tmp.name) / "mono"
        sub = top / "apps" / "web"
        sub.mkdir(parents=True)
        self.git("init", "-q", cwd=top)
        (sub / "a.py").write_text("1\n")
        self.git("add", "-A", cwd=top)
        self.git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x", cwd=top)
        proj = type("P", (), {"root": sub})
        (sub / "a.py").write_text("2\n")
        (sub / "new.py").write_text("n\n")
        state = o.work_state(proj)
        self.assertEqual(set(state) - {":head"}, {"a.py", "new.py"})
        self.assertNotIn("deleted", state["a.py"])
        before = o.sha(json.dumps(state, sort_keys=True))
        (sub / "a.py").write_text("3\n")  # an already-dirty file edited again
        self.assertNotEqual(o.sha(json.dumps(o.work_state(proj), sort_keys=True)), before)

    def test_staging_mode_and_branch_changes_count(self):
        self.commit_all()
        (self.root / "s.sh").write_text("echo\n")
        self.git("add", "s.sh")
        self.git("commit", "-qm", "s")
        proj = type("P", (), {"root": self.root})
        (self.root / "s.sh").write_text("echo 2\n")
        a = o.work_state(proj)
        self.git("add", "s.sh")
        b = o.work_state(proj)
        self.assertNotEqual(a, b)  # staged now, same content
        os.chmod(self.root / "s.sh", 0o755)
        c = o.work_state(proj)
        self.assertNotEqual(b, c)
        self.git("checkout", "-q", "-b", "stray")
        self.assertNotEqual(c[":head"], o.work_state(proj)[":head"])


class TestCritiqueGuards(CritiqueBase):
    def test_a_changed_hook_is_reported_and_no_retry_follows(self):
        self.commit_all()
        self.plan("B", [{"say": "", "write": {".git/hooks/pre-commit": "#!/bin/sh\nevil\n"}}])
        self.plan("A", [{"say": GOOD}])
        with self.assertRaises(SystemExit) as e:
            self.critique()
        msg = str(e.exception.code)
        self.assertIn(".git/hooks/pre-commit", msg)
        self.assertIn("There were no uncommitted files to back up", msg)
        self.assertIn("No critique was written", msg)
        self.assertEqual(len(self.calls("B")), 1)
        self.assertEqual(self.calls("A"), [])

    def test_large_files_are_named_as_not_backed_up(self):
        self.commit_all()
        (self.root / "big.bin").write_bytes(b"x" * 10)
        self.plan("B", [{"say": GOOD, "write": {"big.bin": "changed"}}])
        with mock.patch.object(o, "BACKUP_MAX_BYTES", 5), self.assertRaises(SystemExit) as e:
            self.critique()
        self.assertIn("not backed up: big.bin", str(e.exception.code))

    def test_a_timeout_is_not_read_as_a_limit(self):
        self.commit_all()
        self.plan("B", [{"say": "quota", "sleep": 5}, {"say": GOOD}])
        self.config({"agent_timeout_minutes": 0.01})
        self.commit_all()
        self.critique()
        self.assertIn("B (attempt 1): timed out", self.outputs()[0].read_text())

    def test_sandbox_failure_inside_a_step_switches_to_the_allow_list(self):
        self.commit_all()
        step = json.dumps({"event": "step_update", "step_update": {
            "tool_name": "run_command", "state": "DONE", "tool_info": {
                "parameters": {"CommandLine": "ls"},
                "output": "Command exited with code 1.\n\nCommand output:\nbwrap: creating new namespace failed"}}})
        self.plan("B", [{"say": step, "agy_result": {"conversation_id": "c", "status": "SUCCESS",
                                                     "response": "## Verdict\nno"}},
                        {"say": GOOD}])
        self.critique()
        first, second = [c["argv"] for c in self.calls("B")]
        self.assertIn("--sandbox", first)
        self.assertNotIn("--sandbox", second)

    def test_critique_cmd_without_sandbox_is_read_only_and_skip_permissions_refused(self):
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["agents"]["B"]["critique_cmd"] = FAKE + ["B", "{prompt}", "opus"]
        cfg["agents"]["A"]["review_cmd"] = FAKE + ["A", "{prompt}", "--dangerously-skip-permissions"]
        (self.root / "orchestrator" / "config.json").write_text(json.dumps(cfg))
        proj = o.Project(self.root)
        base, settings, terminal, _ = o.critique_plan(proj, "B")
        self.assertIn("opus", base)
        self.assertIsNone(settings)
        self.assertIn("no terminal", terminal)
        base, why, _, _ = o.critique_plan(proj, "A")
        self.assertIsNone(base)
        self.assertIn("review_cmd allows every command", why)

    def test_corrupt_record_and_non_utf8_spec_dont_crash(self):
        sd = self.root / "orchestrator" / "local"
        sd.mkdir(parents=True, exist_ok=True)
        (sd / "critique-last.json").write_text('{"t": "soon", "report": "r", "spec_sha": "x"}')
        (self.root / "orchestrator" / "SPEC.md").write_bytes(b"\xff\xfe spec")
        self.assertTrue(o.critique_status(o.Project(self.root))[1])


class TestDiagnostics(unittest.TestCase):
    def test_long_partial_answer_keeps_the_limit_message_classifiable(self):
        res = {"conversation_id": "c", "status": "ERROR", "response": "401 unauthorized " * 400,
               "error": "Individual quota reached. Resets in 1h2m3s."}
        text, meta = o.unwrap_output(json.dumps({"event": "result", "result": res}))
        proj = type("P", (), {"cfg": o.DEFAULT_CONFIG})
        self.assertEqual(o.classify_failure(proj, o.diagnostics(text, meta), 1), "limit")
        self.assertIsNotNone(o.limit_reset_time(text))

    def test_plain_text_agent_talking_about_401_on_a_clean_exit_is_fine(self):
        proj = type("P", (), {"cfg": o.DEFAULT_CONFIG})
        self.assertIsNone(o.classify_failure(proj, "x" * 700 + " 401 unauthorized", 0))


class TestReviewerRefusal(Base):
    def test_a_review_that_discusses_401s_is_not_an_auth_failure(self):
        o_loop = __import__("test_orchestrate")
        self.plan("A", [o_loop.OK_BUILD])
        report = {"summary": "401 Unauthorized: not logged in users see a 429 rate limit", "findings": []}
        self.plan("B", [{"agy_result": {"conversation_id": "c", "status": "SUCCESS",
                                        "response": "```json\n" + json.dumps(report) + "\n```"}}])
        state = self.run_it()
        self.assertEqual(state["status"], "done")

    def test_denied_actions_without_stderr_text_retries_with_the_quote_note(self):
        o_loop = __import__("test_orchestrate")
        self.plan("A", [o_loop.OK_BUILD])
        self.plan("B", [{"say": RUN_CMD, "agy_result": DENIED}, o_loop.CLEAN])
        state = self.run_it()
        self.assertEqual(state["status"], "done")
        self.assertIn("NOTE: your previous attempt", self.prompts("B").split("=====CALL 1")[1])
        events = " ".join(h["msg"] for h in state["history"])
        self.assertIn("isn't allowed to run headless (Bash refused; last command: "
                      "`git status && git branch`)", events)


class TestUnwrapDenied(unittest.TestCase):
    def test_meta_names_the_denied_tool_and_last_command(self):
        out = RUN_CMD + "\n" + json.dumps({"event": "result", "result": DENIED})
        text, meta = o.unwrap_output(out)
        self.assertEqual(meta["denied"], ["Bash"])
        self.assertEqual(meta["last_command"], "git status && git branch")
        self.assertEqual(meta["response"], "")
        self.assertEqual(o.denied_text(meta), "Bash refused; last command: `git status && git branch`")

    def test_count_findings_dedupes_ids_and_ignores_prose(self):
        self.assertEqual(o.count_findings(GOOD), {"blocker": 1, "major": 1, "minor": 1})
        prose = "C-01 avoids a major outage.\n" + GOOD
        self.assertEqual(o.count_findings(prose), {"blocker": 1, "major": 1, "minor": 1})

    def test_verdict_needs_a_heading(self):
        self.assertIsNone(o.VERDICT_RE.search("### C-01 [minor] the verdict field is wrong"))
        self.assertTrue(o.VERDICT_RE.search("## Verdict\nok"))
        self.assertTrue(o.VERDICT_RE.search("**Verdict:** ok"))

    def test_last_command_only_for_a_refused_command(self):
        res = dict(DENIED, denied_actions=[{"action": "read_file", "display_name": "ReadFile"}])
        _, meta = o.unwrap_output(RUN_CMD + "\n" + json.dumps({"event": "result", "result": res}))
        self.assertNotIn("last_command", meta)
        self.assertEqual(o.denied_text(meta), "ReadFile refused")


if __name__ == "__main__":
    unittest.main()
