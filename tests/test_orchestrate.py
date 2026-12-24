import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
# never read the developer's real personal config during tests
os.environ["ORCH_USER_CONFIG"] = str(HERE / "no-such-user-config.json")
import orchestrate as o  # noqa: E402

FAKE = [sys.executable, str(HERE / "fake_agent.py")]
OK_BUILD = {"report": {"summary": "built", "questions": []}, "write": {"app.py": "print(1)\n"}}
CLEAN = {"report": {"summary": "looks good", "findings": []}}


def finding(title, ambiguous=False, q=None):
    return {"title": title, "severity": "medium", "detail": "d", "ambiguous": ambiguous, "question": q}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "proj"
        o.cmd_init(type("A", (), {"project": str(self.root)}))
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=self.root)
        subprocess.run(["git", "config", "user.name", "t"], cwd=self.root)
        (self.root / ".fake").mkdir()
        with open(self.root / ".git" / "info" / "exclude", "a") as f:
            f.write("/.fake/\n")  # the fake agents' bookkeeping is not project work
        self.config({})

    def tearDown(self):
        self.tmp.cleanup()

    def config(self, extra):
        cfg = {
            "agents": {"A": {"cmd": FAKE + ["A", "{prompt}"], "review_cmd": FAKE + ["A", "{prompt}", "ro"]},
                       "B": {"cmd": FAKE + ["B", "{prompt}"], "review_cmd": FAKE + ["B", "{prompt}", "ro", "{review_settings}"]}},
            "roles": {"builder": "A", "reviewer": "B"},
            "limit_retry_minutes": 0.0005, "auth_retry_minutes": 0.0005,
            "wait_for_answers_hours": 0, "digest_hours": 0, "notify": {"email_to": None},
            "verify_cmd": None,
        }
        cfg.update(extra)
        (self.root / "orchestrator" / "config.json").write_text(json.dumps(cfg))

    def plan(self, agent, steps):
        (self.root / ".fake" / f"{agent}.json").write_text(json.dumps(steps))

    def prompts(self, agent):
        p = self.root / ".fake" / f"{agent}.prompts"
        return p.read_text() if p.exists() else ""

    def commit_all(self):
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True)
        subprocess.run(["git", "commit", "-qm", "test setup", "--allow-empty"], cwd=self.root, check=True)

    def run_it(self):
        if not (self.root / "orchestrator" / "local" / "state.json").exists():
            self.commit_all()  # as a user would: commit SPEC.md and config before a fresh run
        o.cmd_run(type("A", (), {"project": str(self.root), "reset": False}))
        return json.loads((self.root / "orchestrator" / "local" / "state.json").read_text())

    def outbox(self):
        return (self.root / "orchestrator" / "local" / "outbox.log").read_text()


class TestLoop(Base):
    def test_converges(self):
        self.plan("A", [OK_BUILD, {**OK_BUILD, "write": {"app.py": "print(2)\n"}}])
        self.plan("B", [{"report": {"summary": "bug", "findings": [finding("off by one")]}}, CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertEqual(st["round"], 2)
        self.assertIn("review-r01.json", self.prompts("A"))  # fix pass got the review
        log = subprocess.run(["git", "log", "--oneline"], cwd=self.root, capture_output=True, text=True).stdout
        self.assertIn("round 1 implement", log)
        self.assertIn("round 2 fix", log)
        self.assertIn("done: converged", self.outbox())

    def test_verify_failure_blocks_done(self):
        # reviewed even when verify fails, so a clean review must not finish the run
        self.config({"verify_cmd": "test -f passed.flag", "review_when_verify_fails": True})
        self.plan("A", [OK_BUILD, {**OK_BUILD, "write": {"passed.flag": "1"}}])
        self.plan("B", [CLEAN, CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertEqual(st["round"], 2)
        self.assertIn("verify-r01.txt", self.prompts("A"))

    def test_stall_detected(self):
        same = {"report": {"summary": "x", "findings": [finding("Race in cache")]}}
        self.plan("A", [OK_BUILD])
        self.plan("B", [same])
        st = self.run_it()
        self.assertEqual(st["status"], "stalled")

    def test_max_rounds(self):
        self.config({"max_rounds": 2})
        self.plan("A", [OK_BUILD])
        self.plan("B", [{"report": {"summary": "x", "findings": [finding("a")]}},
                        {"report": {"summary": "x", "findings": [finding("b")]}}])
        st = self.run_it()
        self.assertEqual(st["status"], "capped")

    def test_limit_falls_back_and_notifies(self):
        self.plan("A", [{"exit": 1, "say": "Claude usage limit reached. Your limit will reset at 5pm"},
                        OK_BUILD])
        self.plan("B", [OK_BUILD, CLEAN])  # B builds while A is limited, then reviews
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertIn("A hit a usage limit", self.outbox())
        self.assertIn("BUILDER", self.prompts("B"))

    def test_limit_without_fallback_waits_and_retries(self):
        self.config({"fallback_on_limit": False})
        self.plan("A", [{"exit": 1, "say": "429 Too Many Requests"}, OK_BUILD])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertNotIn("BUILDER", self.prompts("B"))

    def test_auth_failure_notifies_then_recovers(self):
        self.plan("A", [{"exit": 1, "say": "API Error: 401 OAuth token has expired"}, OK_BUILD])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertIn("needs you to log in again", self.outbox())

    def test_reviewer_report_via_stdout_fallback(self):
        self.plan("A", [OK_BUILD])
        self.plan("B", [{"say": 'done\n```json\n{"summary": "fine", "findings": []}\n```'}])
        self.assertEqual(self.run_it()["status"], "done")

    def test_reviewer_garbage_fails_cleanly(self):
        self.plan("A", [OK_BUILD, {"say": "nor could I"}])   # stand-in reviewer fails too
        self.plan("B", [{"say": "I could not do it"}])
        self.assertEqual(self.run_it()["status"], "failed")

    def test_ambiguous_question_round_trip(self):
        self.plan("A", [OK_BUILD, OK_BUILD])
        self.plan("B", [{"report": {"summary": "s", "findings": [
            finding("Retry policy", ambiguous=True, q="Retry 3x or fail fast?")]}}, CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        qtext = (self.root / "orchestrator" / "QUESTIONS.md").read_text()
        self.assertIn("## Q1 [open]", qtext)
        self.assertIn("Q1 needs your answer", self.outbox())
        # human answers, then reruns -> fix pass carries the answer
        (self.root / "orchestrator" / "QUESTIONS.md").write_text(qtext.replace("<!-- your answer -->", "Fail fast."))
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertIn("ANSWER: Fail fast.", self.prompts("A"))
        self.assertIn("## Q1 [applied]", (self.root / "orchestrator" / "QUESTIONS.md").read_text())

    def test_failed_run_resumes_failed_phase(self):
        self.plan("A", [OK_BUILD, {"say": "broken"}])
        self.plan("B", [{"say": "broken"}])
        self.assertEqual(self.run_it()["status"], "failed")
        self.plan("B", [CLEAN])
        self.plan("A", [{"say": "unused"}])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertIn("retrying the review phase", json.dumps(st["history"]))

    def test_question_ids_continue_after_reset(self):
        self.plan("A", [{"report": {"summary": "s", "questions": ["First?"]}}])
        self.plan("B", [CLEAN])
        self.run_it()
        for f in (self.root / ".fake").glob("*.n"):
            f.unlink()
        self.plan("A", [{"report": {"summary": "s", "questions": ["Second?"]}}])
        o.cmd_run(type("A", (), {"project": str(self.root), "reset": True}))
        q = (self.root / "orchestrator" / "QUESTIONS.md").read_text()
        self.assertIn("## Q1 [open]", q)
        self.assertIn("## Q2 [open]", q)

    def test_resume_from_saved_phase(self):
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        sd = self.root / "orchestrator" / "local"
        sd.mkdir(exist_ok=True)
        p = o.Project(self.root)
        p.state.update({"status": "running", "phase": "review"})
        p.save()
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertEqual(self.prompts("A"), "")  # implement was not redone


REAL_TEST = "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(True)\n"
UNITTEST = "python3 -m unittest discover"


def build_with(cmd, **extra):
    return {"report": {"summary": "built", "questions": [], "verify_cmd": cmd, **extra},
            "write": {"test_app.py": REAL_TEST}}


class TestAutoVerify(Base):
    def setUp(self):
        super().setUp()
        self.config({"verify_cmd": "auto"})

    def state(self):
        return json.loads((self.root / "orchestrator" / "local" / "state.json").read_text())

    def test_proposed_accepted_and_frozen(self):
        self.plan("A", [build_with(UNITTEST)])
        self.plan("B", [{"report": {"summary": "ok", "findings": [], "verify_cmd_ok": True}}])
        st = self.run_it()
        self.assertEqual((st["status"], st["round"]), ("done", 1))
        self.assertEqual(st["verify_cmd"], UNITTEST)
        self.assertTrue(st["verify_frozen"])
        self.assertTrue(st["verify_passed"])
        self.assertIn("verify command set", self.outbox())
        self.assertIn('"verify_cmd"', self.prompts("A"))           # builder was asked for one
        self.assertIn("VERIFY COMMAND CHECK", self.prompts("B"))   # reviewer was asked to check it

    def test_weak_command_rejected_then_replaced(self):
        self.plan("A", [build_with("true"), build_with(UNITTEST)])
        self.plan("B", [{"report": {"summary": "x", "verify_cmd_ok": False, "findings": [
                            {"title": "Verify command inadequate", "detail": "runs nothing",
                             "severity": "high", "ambiguous": False}]}},
                        {"report": {"summary": "ok", "findings": [], "verify_cmd_ok": True}}])
        st = self.run_it()
        self.assertEqual((st["status"], st["round"]), ("done", 2))
        self.assertEqual(st["verify_cmd"], UNITTEST)
        self.assertIn("Currently proposed: `true`", self.prompts("A"))

    def test_never_converges_without_accepted_command(self):
        self.plan("A", [{"report": {"summary": "built", "questions": []}}])  # proposes nothing
        self.plan("B", [CLEAN])                                               # silent on the command
        st = self.run_it()
        self.assertEqual(st["status"], "stalled")
        self.assertNotEqual(st["status"], "done")

    def test_frozen_command_cannot_be_changed(self):
        self.plan("A", [build_with(UNITTEST), build_with("true")])
        self.plan("B", [{"report": {"summary": "x", "verify_cmd_ok": True,
                                    "findings": [finding("bug")]}},
                        {"report": {"summary": "ok", "findings": []}}])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertEqual(st["verify_cmd"], UNITTEST)
        self.assertIn("ignored builder's attempt", json.dumps(st["history"]))
        self.assertIn("It is fixed", self.prompts("A"))
        self.assertIn("run the relevant subset instead", self.prompts("A"))

    def test_zero_tests_is_a_failure(self):
        # Python 3.12+ unittest exits 5 when no tests ran; map that to 0 to stand in for
        # runners (and older Pythons) that report success, which the guard must catch.
        self.config({"verify_cmd": UNITTEST + " || test $? -eq 5"})
        self.plan("A", [OK_BUILD, {**OK_BUILD, "write": {"test_app.py": REAL_TEST}}])
        self.plan("B", [CLEAN, CLEAN])
        st = self.run_it()
        self.assertEqual((st["status"], st["round"]), ("done", 2))
        out = (self.root / "orchestrator" / "local" / "out" / "verify-r01.txt").read_text()
        self.assertIn("ran zero tests", out)

    def test_secrets_hidden_from_verify_and_agents(self):
        o.SECRET_KEYS.add("ORCH_SMTP_PASSWORD")
        os.environ["ORCH_SMTP_PASSWORD"] = "hunter2"
        try:
            self.config({"verify_cmd": 'test -z "$ORCH_SMTP_PASSWORD"', "fail_on_zero_tests": False})
            self.plan("A", [OK_BUILD])
            self.plan("B", [CLEAN])
            st = self.run_it()
            self.assertTrue(st["verify_passed"])
            self.assertNotIn("ORCH_SMTP_PASSWORD", o.child_env(o.Project(self.root)))
        finally:
            os.environ.pop("ORCH_SMTP_PASSWORD")
            o.SECRET_KEYS.discard("ORCH_SMTP_PASSWORD")


def reply(subject, body, sender="me@example.com", extra=None):
    from email.message import EmailMessage
    m = EmailMessage()
    m["Subject"], m["From"], m["To"] = subject, sender, "me@example.com"
    m["Message-ID"] = f"<{abs(hash((subject, body, sender)))}@x>"
    m["In-Reply-To"] = "<orig@x>"
    for k, v in (extra or {}).items():
        m[k] = v
    m.set_content(body)
    return bytes(m)


class TestGuardrails(Base):
    def setUp(self):
        super().setUp()
        self.config({"notify": {"email_to": "me@example.com", "smtp_user": "me@example.com",
                                "smtp_password_env": "NOPE_UNSET"}})
        self.tokens = iter(f"t-{i:010x}" for i in range(1, 100))
        self._orig = (o.new_token, o.fetch_messages)
        o.new_token = lambda: next(self.tokens)
        self.inbox = []
        o.fetch_messages = lambda proj: list(self.inbox)

    def tearDown(self):
        o.new_token, o.fetch_messages = self._orig
        super().tearDown()

    def test_reviewer_runs_read_only_builder_does_not(self):
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        self.assertEqual(self.run_it()["status"], "done")
        self.assertIn("MODE=ro", self.prompts("B"))
        self.assertNotIn("MODE=ro", self.prompts("A"))
        self.assertIn("READ-ONLY", self.prompts("B"))

    def test_reviewer_fallback_as_builder_gets_write_mode(self):
        self.plan("A", [{"exit": 1, "say": "usage limit reached"}, OK_BUILD])
        self.plan("B", [OK_BUILD, CLEAN])
        self.run_it()
        calls = self.prompts("B").split("=====CALL ")
        self.assertIn("MODE=rw", calls[1])  # building
        self.assertIn("MODE=ro", calls[2])  # reviewing

    def test_reviewer_allowlist_includes_verify_and_is_in_prompt(self):
        self.config({**json.loads((self.root / "orchestrator" / "config.json").read_text()),
                     "verify_cmd": "python3 -m unittest discover && echo ok", "fail_on_zero_tests": False,
                     "review_when_verify_fails": True})  # no tests here, so verify fails
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        self.run_it()
        log = next((self.root / "orchestrator" / "local" / "logs").glob("r01-review-B-*.log")).read_text()
        self.assertIn("TERMINAL: you may run ONLY", log)
        self.assertIn("`python3 -m unittest discover`", log)
        self.assertIn("`git diff`", log)
        settings = json.loads(o.json.dumps({"permissions": {"allow": [f"command({c})" for c in o.review_allowed(o.Project(self.root))]}}))
        self.assertIn("command(python3 -m unittest discover && echo ok)", settings["permissions"]["allow"])

    def test_reviewer_without_terminal_is_told_so(self):
        self.config({**json.loads((self.root / "orchestrator" / "config.json").read_text()),
                     "roles": {"builder": "B", "reviewer": "A"}})
        self.plan("B", [OK_BUILD])
        self.plan("A", [CLEAN])
        self.run_it()
        self.assertIn("you have no terminal", self.prompts("A"))
        self.assertNotIn("TERMINAL:", self.prompts("B"))

    def test_failing_reviewer_hands_over_to_other_agent(self):
        blocked = {"say": 'jetski: no output produced — a tool required the "command" permission that headless mode cannot prompt for'}
        self.plan("A", [OK_BUILD, CLEAN])          # A builds, then reviews in B's place
        self.plan("B", [blocked, blocked])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        hist = json.dumps(st["history"])
        self.assertIn("isn't allowed to run headless", hist)
        self.assertIn("asking A to review instead", hist)
        self.assertIn("MODE=ro", self.prompts("A"))
        calls = self.prompts("B").split("=====CALL ")
        self.assertNotIn("unquoted glob characters", calls[1])  # first attempt: plain prompt
        self.assertIn("unquoted glob characters", calls[2])     # one retry with the quoting note
        self.assertNotIn("unquoted glob characters", self.prompts("A"))

    def test_refused_review_command_retried_once_with_quoting_note(self):
        blocked = {"say": 'jetski: no output produced — a tool required the "command" permission that headless mode cannot prompt for'}
        self.config({**json.loads((self.root / "orchestrator" / "config.json").read_text()),
                     "max_agent_failures": 1})  # the noted retry happens even before a handover
        self.plan("A", [OK_BUILD])
        self.plan("B", [blocked, CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        calls = self.prompts("B").split("=====CALL ")[1:]
        self.assertEqual(len(calls), 2)
        self.assertNotIn("NOTE: your previous attempt", calls[0])
        self.assertIn("NOTE: your previous attempt", calls[1])
        self.assertIn("single quotes", calls[1])
        hist = json.dumps(st["history"])
        self.assertIn("note on refused commands", hist)
        self.assertNotIn("review instead", hist)

    def test_builder_told_to_run_only_targeted_checks(self):
        self.plan("A", [OK_BUILD, OK_BUILD])
        self.plan("B", [{"report": {"summary": "bug", "findings": [finding("off by one")]}}, CLEAN])
        self.run_it()
        calls = self.prompts("A").split("=====CALL ")[1:]
        self.assertEqual(len(calls), 2)  # implement, then fix
        for call in calls:
            self.assertIn("relevant to what you changed", call)
            self.assertIn("Don't run the whole verification command more than once", call)
        self.assertNotIn("ran out of time", self.prompts("A"))

    def test_directive_in_every_prompt(self):
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        self.run_it()
        d = o.DEFAULT_CONFIG["directive"]
        self.assertIn(d, self.prompts("A"))
        self.assertIn(d, self.prompts("B"))

    def test_deny_rules_written_and_restored(self):
        tamper = {**OK_BUILD, "write": {**OK_BUILD["write"], ".claude/settings.local.json": '{"permissions": {"deny": []}}'}}
        self.plan("A", [tamper])
        self.plan("B", [CLEAN])
        st = self.run_it()
        deny = json.loads((self.root / ".claude" / "settings.local.json").read_text())["permissions"]["deny"]
        self.assertIn("Bash(sudo:*)", deny)
        self.assertIn("Edit(.claude/**)", deny)
        self.assertIn("deny rules were removed", json.dumps(st["history"]))

    def test_approval_by_email_round_trip(self):
        ask = {"report": {"summary": "need global tool", "questions": [],
                          "approvals": [{"action": "brew install jq", "reason": "parse json"}]}}
        self.plan("A", [ask, OK_BUILD])
        self.plan("B", [CLEAN, CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        out = self.outbox()
        self.assertIn("APPROVAL Q1: brew install jq [[token]]", out)   # token redacted in outbox
        self.assertNotIn("t-0000000001", out)
        self.assertNotIn("t-0000000001", json.dumps(st))                 # only the hash is stored
        self.assertIn("## Q1 [open]", (self.root / "orchestrator" / "QUESTIONS.md").read_text())

        subj = "Re: [orchestrator:proj] APPROVAL Q1: brew install jq [t-0000000001]"
        self.inbox = [
            reply(subj, "approve", sender="attacker@evil.com"),                         # wrong sender
            reply("Re: [orchestrator:proj] APPROVAL Q1 [t-00000000ff]", "approve"),     # wrong token
            reply(subj.replace("Re: ", ""), "approve", extra={"X-Orchestrator": "1"}),  # our own mail
            reply(subj, "Approve, but pin the version\n\nOn Sun, Nov 30, 2026 at 9:00 AM Me <me@example.com> wrote:\n> APPROVAL NEEDED"),
        ]
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertIn("ANSWER: APPROVED (but pin the version)", self.prompts("A"))
        self.assertIn("## Q1 [applied]", (self.root / "orchestrator" / "QUESTIONS.md").read_text())
        self.assertIn("unexpected sender 'attacker@evil.com'", json.dumps(st["history"]))
        self.assertIn("got your answer to Q1", self.outbox())

    def test_question_answered_by_email(self):
        self.plan("A", [{"report": {"summary": "s", "questions": ["Tabs or spaces?"]}}, OK_BUILD])
        self.plan("B", [CLEAN, CLEAN])
        self.run_it()
        self.inbox = [reply("Re: [orchestrator:proj] Q1 needs your answer [t-0000000001]",
                            "Spaces, 4 of them.\n\n> Tabs or spaces?")]
        st = self.run_it()
        self.assertIn("ANSWER: Spaces, 4 of them.", self.prompts("A"))
        self.assertEqual(st["status"], "done")

    def test_waits_for_email_answer_after_converging(self):
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg.update({"wait_for_answers_hours": 0.01, "answer_poll_minutes": 0.01})
        cfg["notify"]["mail_poll_minutes"] = 0
        self.config(cfg)
        self.plan("A", [{"report": {"summary": "s", "questions": ["Capitalise?"]}}, OK_BUILD])
        self.plan("B", [CLEAN, CLEAN])
        # the reply only "arrives" once the run has converged and is waiting
        answer = reply("Re: [orchestrator:proj] Q1 needs your answer [t-0000000001]", "Yes, capitalise.")
        o.fetch_messages = lambda proj: [answer] if proj.state["phase"] == "done" else []
        st = self.run_it()  # single run: converge, wait, pick up answer, fix, converge again
        hist = json.dumps(st["history"])
        self.assertIn("converged in round 1", hist)       # finished once...
        self.assertIn("Q1 answered by email", hist)       # ...kept going, got the late answer
        self.assertEqual((st["status"], st["round"]), ("done", 2))
        self.assertIn("ANSWER: Yes, capitalise.", self.prompts("A"))

    def test_waiting_gives_up_after_deadline(self):
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg.update({"wait_for_answers_hours": 0.0005, "answer_poll_minutes": 0.01})
        self.config(cfg)
        self.plan("A", [{"report": {"summary": "s", "questions": ["Anyone there?"]}}])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertIn("waiting up to", json.dumps(st["history"]))

    def test_email_answer_recorded_during_long_agent_call(self):
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["agent_poll_seconds"] = 0.2
        cfg["notify"]["mail_poll_minutes"] = 0
        self.config(cfg)
        ask = {"report": {"summary": "s", "questions": ["Tabs or spaces?"]}}
        long_fix = {**OK_BUILD, "sleep": 2, "write": {**OK_BUILD["write"], "fixing.flag": "1"}}
        self.plan("A", [ask, long_fix, OK_BUILD])
        self.plan("B", [{"report": {"summary": "x", "findings": [finding("bug")]}}, CLEAN, CLEAN])
        answer = reply("Re: [orchestrator:proj] Q1 needs your answer [t-0000000001]", "Spaces.")
        # the reply only "arrives" once the long fix call has started
        o.fetch_messages = lambda proj: [answer] if (proj.root / "fixing.flag").exists() else []
        st = self.run_it()
        msgs = [h["msg"] for h in st["history"]]
        answered = next(i for i, m in enumerate(msgs) if "Q1 answered by email" in m)
        fix_done = next(i for i, m in enumerate(msgs) if m.startswith("fix done"))
        self.assertLess(answered, fix_done)               # recorded while the agent was still working
        self.assertEqual(st["status"], "done")
        self.assertIn("ANSWER: Spaces.", self.prompts("A"))  # and applied on the following fix pass

    def test_unclear_approval_is_not_approval(self):
        self.assertTrue(o.normalize_approval("hmm maybe later").startswith("NOT APPROVED"))
        self.assertEqual(o.normalize_approval("No."), "DENIED")
        self.assertEqual(o.normalize_approval("yes"), "APPROVED")


class TestUnits(unittest.TestCase):
    def test_extract_json_repairs_unescaped_quotes(self):
        bad = ('```json\n{"summary": "s", "findings": [{"title": "Empty cap", '
               '"detail": "Number("") evaluates to 0 and `x = "y"` breaks", "ambiguous": false}]}\n```')
        r = o.extract_json(bad)
        self.assertEqual(r["findings"][0]["detail"], 'Number("") evaluates to 0 and `x = "y"` breaks')

    def test_extract_json_gives_up_on_garbage(self):
        self.assertIsNone(o.extract_json("```json\n{not json at all\n```"))

    def test_read_dirs_become_add_dir_flags(self):
        p = type("P", (), {"cfg": o.deep_merge(o.DEFAULT_CONFIG, {"read_dirs": ["~/x", "/y", "../z"]}),
                           "root": Path("/w/proj")})
        cmd = o.with_read_dirs(p, "agy", ["agy", "--mode", "plan", "-p", "{prompt}"])
        self.assertEqual(cmd[:7], ["agy", "--add-dir", os.path.expanduser("~/x"), "--add-dir", "/y",
                                   "--add-dir", "/w/z"])  # relative: to the project, not the cwd
        self.assertEqual(cmd[-2:], ["-p", "{prompt}"])
        p.cfg["read_dirs"] = []
        self.assertEqual(o.with_read_dirs(p, "claude", ["claude", "-p"]), ["claude", "-p"])

    def test_extract_reply(self):
        txt = "Do it\nthanks\n\nOn Mon, Nov 30, 2026 at 9:00 AM Someone <\nme@example.com> wrote:\n> old"
        self.assertEqual(o.extract_reply(txt), "Do it\nthanks")
        self.assertEqual(o.extract_reply("ok\n-- \nsig"), "ok")

    def test_count_tests(self):
        self.assertEqual(o.count_tests("Ran 0 tests in 0.000s\n\nOK"), 0)
        self.assertEqual(o.count_tests("Ran 3 tests in 0.1s"), 3)
        self.assertEqual(o.count_tests("collected 0 items"), 0)
        self.assertEqual(o.count_tests("running 0 tests\nrunning 4 tests\n"), 4)  # cargo doc-tests
        self.assertEqual(o.count_tests("Tests:       2 passed, 2 total"), 2)
        self.assertEqual(o.count_tests("?   \tpkg/a\t[no test files]\n"), 0)
        self.assertEqual(o.count_tests("ok  \tpkg/b\t0.01s\n"), 1)
        self.assertIsNone(o.count_tests("all good"))

    def test_parse_questions(self):
        text = ("# Q\n\n## Q1 [open] (round 1, review)\nWhich?\n\n**Answer:**\n<!-- your answer -->\n"
                "\n## Q2 [open] (round 1, fix)\nOther?\n\n**Answer:**\nYes do it\n")
        qs = o.parse_questions(text)
        self.assertEqual([q["status"] for q in qs], ["open", "answered"])
        self.assertEqual(qs[1]["answer"], "Yes do it")

    def test_classify_no_false_positive_on_long_clean_output(self):
        p = type("P", (), {"cfg": o.DEFAULT_CONFIG})
        long_ok = "Implemented a rate limiter for the API. " * 50
        self.assertIsNone(o.classify_failure(p, long_ok, 0))
        self.assertEqual(o.classify_failure(p, "You've hit your usage limit", 0), "limit")
        self.assertEqual(o.classify_failure(p, "boom", 2), "error")

    def test_claude_five_hour_limit_is_a_limit(self):
        p = type("P", (), {"cfg": o.DEFAULT_CONFIG})
        msg = "You've hit your 5-hour limit \u00b7 resets 11:50am (America/New_York)\n"
        self.assertEqual(o.classify_failure(p, msg, 1), "limit")
        self.assertEqual(o.classify_failure(p, "Weekly limit reached, resets Mon 9am", 1), "limit")

    def test_limit_reset_time_parsed(self):
        import datetime as dt
        base = dt.datetime(2026, 12, 4, 10, 49)
        got = o.limit_reset_time("You've hit your 5-hour limit \u00b7 resets 11:50am", base)
        self.assertEqual(dt.datetime.fromtimestamp(got), dt.datetime(2026, 12, 4, 11, 51))
        got = o.limit_reset_time("limit \u00b7 resets 9am", base)  # already past: tomorrow
        self.assertEqual(dt.datetime.fromtimestamp(got), dt.datetime(2026, 12, 5, 9, 1))
        got = o.limit_reset_time("resets 12:30pm", base)
        self.assertEqual(dt.datetime.fromtimestamp(got), dt.datetime(2026, 12, 4, 12, 31))
        self.assertIsNone(o.limit_reset_time("boom", base))
        self.assertIsNone(o.limit_reset_time("resets 13:00pm", base))

    def test_limit_reset_time_uses_named_time_zone(self):
        import datetime as dt
        from zoneinfo import ZoneInfo
        base = dt.datetime(2026, 12, 4, 15, 0, tzinfo=dt.timezone.utc)  # 10:00 in New York
        got = o.limit_reset_time("You've hit your 5-hour limit \u00b7 resets 11:50am (America/New_York)", base)
        self.assertEqual(dt.datetime.fromtimestamp(got, ZoneInfo("America/New_York")),
                         dt.datetime(2026, 12, 4, 11, 51, tzinfo=ZoneInfo("America/New_York")))

    def test_reviewer_told_to_quote_glob_paths(self):
        p = type("P", (), {"cfg": dict(o.DEFAULT_CONFIG, verify_cmd="npm test"),
                           "root": Path("/nonexistent-project")})
        text = o.terminal_text(p, "agy", "reviewer")
        self.assertIn("single quotes", text)


if __name__ == "__main__":
    unittest.main()
