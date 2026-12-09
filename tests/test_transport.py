"""Offline tests for the code that talks to the outside world (SMTP, IMAP, ntfy,
subprocess timeouts) and for the CLI commands. The network libraries are replaced
with in-memory stand-ins, so nothing leaves the machine."""
import email
import email.policy
import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from email.message import EmailMessage
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import orchestrate as o  # noqa: E402
from test_orchestrate import Base, OK_BUILD, CLEAN  # noqa: E402

BOT, ME = "bot@example.com", "me@example.com"


class FakeSMTP:
    """Stands in for smtplib.SMTP / SMTP_SSL and records what would be sent."""
    sent, logins, starttls_calls, fail = [], [], [], None

    def __init__(self, host, port, timeout=None):
        self.host, self.port = host, port

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self):
        FakeSMTP.starttls_calls.append(self.port)

    def login(self, user, pw):
        if FakeSMTP.fail:
            raise FakeSMTP.fail
        FakeSMTP.logins.append((self.host, self.port, user, pw))

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)

    @classmethod
    def reset(cls):
        cls.sent, cls.logins, cls.starttls_calls, cls.fail = [], [], [], None


class FakeIMAP:
    """Stands in for imaplib.IMAP4_SSL over a list of raw messages per folder."""
    folders = {}
    searches = []
    selected = []

    def __init__(self, host, timeout=None):
        self.host = host
        self.folder = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, user, pw):
        self.user = user

    def select(self, folder, readonly=False):
        name = folder.strip('"')
        FakeIMAP.selected.append(name)
        if name not in FakeIMAP.folders:
            return "NO", [b"no such folder"]
        self.folder = name
        return "OK", [str(len(FakeIMAP.folders[name])).encode()]

    def search(self, charset, *criteria):
        FakeIMAP.searches.append(criteria)
        subj = criteria[criteria.index("SUBJECT") + 1].strip('"')
        ids = [str(i + 1).encode() for i, raw in enumerate(FakeIMAP.folders[self.folder])
               if subj in str(email.message_from_bytes(raw, policy=email.policy.default)["Subject"])]
        return "OK", [b" ".join(ids)]

    def fetch(self, i, what):
        return "OK", [(b"1 (BODY[] {n}", FakeIMAP.folders[self.folder][int(i) - 1]), b")"]

    @classmethod
    def reset(cls, folders):
        cls.folders, cls.searches, cls.selected = folders, [], []


def mail(subject, body, sender=ME, reply=True, extra=None):
    m = EmailMessage()
    m["Subject"], m["From"], m["To"] = subject, sender, BOT
    m["Message-ID"] = f"<{abs(hash((subject, body, sender)))}@x>"
    if reply:
        m["In-Reply-To"] = "<orig@x>"
    for k, v in (extra or {}).items():
        m[k] = v
    m.set_content(body)
    return bytes(m)


class Patched(Base):
    """Base project with email configured and the network libraries swapped out."""
    port = 465

    def setUp(self):
        super().setUp()
        self.config({"notify": {"email_to": ME, "smtp_user": BOT, "smtp_port": self.port,
                                "smtp_password_env": "ORCH_TEST_PW", "mail_poll_minutes": 0}})
        os.environ["ORCH_TEST_PW"] = "pw123"
        self._saved = (o.smtplib.SMTP_SSL, o.smtplib.SMTP, o.imaplib.IMAP4_SSL,
                       o.urllib.request.urlopen, o.new_token)
        o.smtplib.SMTP_SSL = o.smtplib.SMTP = FakeSMTP
        o.imaplib.IMAP4_SSL = FakeIMAP
        FakeSMTP.reset()
        FakeIMAP.reset({"[Gmail]/All Mail": [], "INBOX": []})
        tokens = iter(f"t-{i:010x}" for i in range(1, 100))
        o.new_token = lambda: next(tokens)

    def tearDown(self):
        (o.smtplib.SMTP_SSL, o.smtplib.SMTP, o.imaplib.IMAP4_SSL,
         o.urllib.request.urlopen, o.new_token) = self._saved
        os.environ.pop("ORCH_TEST_PW", None)
        super().tearDown()

    def proj(self):
        p = o.Project(self.root)
        p.sd.mkdir(exist_ok=True)
        return p


class TestSMTP(Patched):
    def test_sends_over_ssl_with_headers(self):
        o.notify(self.proj(), "hello", "body text")
        self.assertEqual(FakeSMTP.logins, [("smtp.gmail.com", 465, BOT, "pw123")])
        self.assertEqual(FakeSMTP.starttls_calls, [])
        msg = FakeSMTP.sent[0]
        self.assertEqual(msg["To"], ME)
        self.assertEqual(msg["From"], BOT)
        self.assertEqual(msg["X-Orchestrator"], "1")
        self.assertEqual(msg["Subject"], "[orchestrator:proj] hello")
        self.assertIn("SENT: [orchestrator:proj] hello", self.outbox())

    def test_token_is_in_the_email_but_not_the_outbox(self):
        p = self.proj()
        added = o.add_questions(p, ["Which colour?"], "test")
        o.notify_questions(p, added)
        self.assertIn("[t-0000000001]", FakeSMTP.sent[0]["Subject"])
        self.assertNotIn("t-0000000001", self.outbox())
        self.assertNotIn("t-0000000001", (self.root / "orchestrator" / "local" / "state.json").read_text())

    def test_missing_password_skips_email_but_keeps_outbox(self):
        os.environ.pop("ORCH_TEST_PW")
        o.notify(self.proj(), "hello", "body")
        self.assertEqual(FakeSMTP.sent, [])
        self.assertIn("NOT SENT: [orchestrator:proj] hello", self.outbox())

    def test_smtp_failure_never_raises(self):
        FakeSMTP.fail = OSError("connection refused")
        o.notify(self.proj(), "hello", "body")  # must not raise
        self.assertIn("NOT SENT", self.outbox())


class TestSTARTTLS(Patched):
    port = 587

    def test_port_587_uses_starttls(self):
        o.notify(self.proj(), "hi", "b")
        self.assertEqual(FakeSMTP.starttls_calls, [587])
        self.assertEqual(len(FakeSMTP.sent), 1)


class TestNtfy(Patched):
    def test_ntfy_post(self):
        calls = []

        class Resp:
            def read(self):
                return b"ok"

        def fake_urlopen(req, timeout=None):
            calls.append(req)
            return Resp()
        o.urllib.request.urlopen = fake_urlopen
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["notify"]["ntfy_topic"] = "secret-topic"
        self.config(cfg)
        o.notify(self.proj(), "ping", "body")
        self.assertEqual(calls[0].full_url, "https://ntfy.sh/secret-topic")
        self.assertEqual(calls[0].data, b"body")
        self.assertEqual(calls[0].get_header("Title"), "[orchestrator:proj] ping")


class TestIMAP(Patched):
    def ask(self, p, text="Which colour?"):
        added = o.add_questions(p, [text], "test")
        o.notify_questions(p, added)
        return added[0]

    def test_fetch_uses_since_and_subject_and_reads_all_mail(self):
        p = self.proj()
        FakeIMAP.folders["[Gmail]/All Mail"] = [mail("Re: [orchestrator:proj] Q1 [t-0000000001]", "x"),
                                                 mail("unrelated", "y")]
        out = o.fetch_messages(p)
        self.assertEqual(len(out), 1)
        crit = FakeIMAP.searches[0]
        self.assertEqual(crit[0], "SINCE")
        self.assertRegex(crit[1], r"^\d{2}-[A-Z][a-z]{2}-\d{4}$")
        self.assertEqual(crit[3], '"[orchestrator:proj]"')

    def test_falls_back_to_inbox_when_folder_missing(self):
        FakeIMAP.reset({"INBOX": [mail("Re: [orchestrator:proj] Q1 [t-0000000001]", "x")]})
        out = o.fetch_messages(self.proj())
        self.assertEqual(FakeIMAP.selected, ["[Gmail]/All Mail", "INBOX"])
        self.assertEqual(len(out), 1)

    def test_full_reply_path_through_imap(self):
        p = self.proj()
        self.ask(p)
        sent = FakeSMTP.sent[0]
        FakeIMAP.folders["[Gmail]/All Mail"] = [
            bytes(sent),  # our own outgoing question is in All Mail too and must be ignored
            mail("Re: " + sent["Subject"], "Teal please\n\nOn Mon, Nov 30, 2026 Bot <bot@example.com> wrote:\n> Which colour?"),
        ]
        o.check_mail(p, force=True)
        q = o.load_questions(p)[0]
        self.assertEqual((q["status"], q["answer"]), ("answered", "Teal please"))
        self.assertIn("got your answer to Q1", FakeSMTP.sent[-1]["Subject"])

    def test_same_reply_is_processed_once(self):
        p = self.proj()
        self.ask(p)
        r = mail("Re: " + FakeSMTP.sent[0]["Subject"], "Teal")
        FakeIMAP.folders["[Gmail]/All Mail"] = [r]
        o.check_mail(p, force=True)
        n_sent = len(FakeSMTP.sent)
        o.check_mail(p, force=True)
        self.assertEqual(len(FakeSMTP.sent), n_sent)  # no second acknowledgement

    def test_html_only_reply(self):
        p = self.proj()
        self.ask(p)
        m = EmailMessage()
        m["Subject"] = "Re: " + FakeSMTP.sent[0]["Subject"]
        m["From"], m["To"], m["In-Reply-To"], m["Message-ID"] = ME, BOT, "<o@x>", "<h@x>"
        m.set_content("<div>Magenta &amp; teal</div><div class=\"gmail_quote\">On ... wrote: old</div>", subtype="html")
        FakeIMAP.folders["[Gmail]/All Mail"] = [bytes(m)]
        o.check_mail(p, force=True)
        self.assertEqual(o.load_questions(p)[0]["answer"], "Magenta & teal")

    def test_second_answer_does_not_overwrite_first(self):
        p = self.proj()
        self.ask(p)
        subj = "Re: " + FakeSMTP.sent[0]["Subject"]
        FakeIMAP.folders["[Gmail]/All Mail"] = [mail(subj, "First"), mail(subj, "Second")]
        o.check_mail(p, force=True)
        self.assertEqual(o.load_questions(p)[0]["answer"], "First")

    def test_imap_error_never_raises(self):
        class Boom(FakeIMAP):
            def login(self, u, pw):
                raise OSError("imap down")
        o.imaplib.IMAP4_SSL = Boom
        p = self.proj()
        self.ask(p)
        o.check_mail(p, force=True)  # must not raise
        self.assertEqual(o.load_questions(p)[0]["status"], "open")

    def test_poll_interval_respected(self):
        cfg = json.loads((self.root / "orchestrator" / "config.json").read_text())
        cfg["notify"]["mail_poll_minutes"] = 60
        self.config(cfg)
        p = self.proj()
        self.ask(p)
        o.check_mail(p, force=True)
        o.check_mail(p)  # within the interval: no second IMAP search
        self.assertEqual(len(FakeIMAP.searches), 1)


class TestTimeouts(Base):
    def test_agent_timeout_counts_as_failure_and_run_survives(self):
        self.config({"agent_timeout_minutes": 0.01})  # 0.6s
        self.plan("A", [{"sleep": 5, "say": "never"}, OK_BUILD])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        logs = "".join(f.read_text() for f in (self.root / "orchestrator" / "local" / "logs").glob("r01-implement-*"))
        self.assertIn("TIMEOUT", logs)
        calls = self.prompts("A").split("=====CALL ")[1:]
        self.assertNotIn("ran out of time", calls[0])
        self.assertIn("ran out of time", calls[1])  # the retry is told why the last one died
        self.assertIn("timed out after", json.dumps(st["history"]))

    def test_log_is_written_while_agent_runs(self):
        import threading, time as _t
        self.config({"agent_timeout_minutes": 1})
        self.plan("A", [{**OK_BUILD, "sleep": 2}])
        self.plan("B", [CLEAN])
        seen = {}

        def peek():
            _t.sleep(1)
            logs = list((self.root / "orchestrator" / "local" / "logs").glob("r01-implement-*"))
            seen["text"] = logs[0].read_text() if logs else ""
        t = threading.Thread(target=peek)
        t.start()
        st = self.run_it()
        t.join()
        self.assertIn("working...", seen["text"])       # output visible mid-call
        self.assertNotIn("exit=", seen["text"])         # ...before the call finished
        self.assertEqual(st["status"], "done")

    def test_timeout_kills_agent_child_processes(self):
        marker = self.root / "child_alive"
        script = self.root / "spawner.sh"
        script.write_text(f"#!/bin/sh\n(sleep 3; touch {marker}) &\nsleep 30\n")
        script.chmod(0o755)
        self.config({"agents": {"A": {"cmd": [str(script), "{prompt}"]}, "B": {"cmd": [str(script), "{prompt}"]}},
                     "roles": {"builder": "A", "reviewer": "B"}, "agent_timeout_minutes": 0.01,
                     "max_agent_failures": 1})
        import time as _t
        self.run_it()
        _t.sleep(4)
        self.assertFalse(marker.exists())  # the background child died with its parent

    def test_verify_timeout_is_a_fail(self):
        self.config({"verify_cmd": "sleep 5", "verify_timeout_minutes": 0.01,
                     "max_rounds": 1, "fail_on_zero_tests": False})
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertFalse(st["verify_passed"])
        self.assertEqual(st["status"], "capped")
        self.assertIn("verify TIMEOUT", (self.root / "orchestrator" / "local" / "out" / "verify-r01.txt").read_text())

    def test_missing_agent_binary(self):
        self.config({"agents": {"A": {"cmd": ["/nonexistent/agent", "{prompt}"]},
                                "B": {"cmd": ["/nonexistent/agent", "{prompt}"]}},
                     "roles": {"builder": "A", "reviewer": "B"}})
        st = self.run_it()
        self.assertEqual(st["status"], "failed")
        logs = "".join(f.read_text() for f in (self.root / "orchestrator" / "local" / "logs").glob("*.log"))
        self.assertIn("command not found", logs)


class TestCommands(Base):
    def test_status_and_digest(self):
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        self.run_it()
        buf = io.StringIO()
        with redirect_stdout(buf):
            o.cmd_status(type("A", (), {"project": str(self.root)}))
        self.assertIn("Status: done", buf.getvalue())
        o.cmd_digest(type("A", (), {"project": str(self.root)}))
        self.assertIn("digest: done", self.outbox())

    def test_init_is_idempotent_and_keeps_edits(self):
        (self.root / "orchestrator" / "SPEC.md").write_text("mine")
        o.cmd_init(type("A", (), {"project": str(self.root), "builder": None, "reviewer": None}))
        self.assertEqual((self.root / "orchestrator" / "SPEC.md").read_text(), "mine")
        exclude = (self.root / ".git" / "info" / "exclude").read_text()
        self.assertEqual(exclude.count("/orchestrator/local/"), 1)
        self.assertEqual(exclude.count("/.claude/settings.local.json"), 1)
        self.assertFalse((self.root / ".gitignore").exists())  # the project's .gitignore is untouched

    def test_fresh_run_refuses_uncommitted_changes(self):
        self.commit_all()
        (self.root / "notes.txt").write_text("my uncommitted work")
        with self.assertRaises(SystemExit) as cm:
            o.cmd_run(type("A", (), {"project": str(self.root), "reset": False}))
        self.assertIn("uncommitted changes", str(cm.exception))
        self.assertIn("notes.txt", str(cm.exception))
        self.assertFalse((self.root / "orchestrator" / "local" / "state.json").exists())

    def test_local_files_never_count_as_uncommitted(self):
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        st = self.run_it()  # writes orchestrator/local/ and .claude/settings.local.json
        self.assertEqual(st["status"], "done")
        self.assertEqual(o.uncommitted_changes(self.root), [])

    def test_resume_allowed_with_work_in_progress(self):
        self.plan("A", [OK_BUILD])
        self.plan("B", [CLEAN])
        self.commit_all()
        p = o.Project(self.root)
        p.sd.mkdir(exist_ok=True)
        p.state.update({"status": "running", "phase": "review"})
        p.save()
        (self.root / "half_done.py").write_text("# interrupted builder work")
        self.assertEqual(o.cmd_run(type("A", (), {"project": str(self.root), "reset": False})), None)

    def test_not_a_git_repo_is_refused(self):
        import shutil, tempfile
        d = Path(tempfile.mkdtemp())
        try:
            (d / "orchestrator").mkdir()
            (d / "orchestrator" / "SPEC.md").write_text("x")
            with self.assertRaises(SystemExit) as cm:
                o.cmd_run(type("A", (), {"project": str(d), "reset": False}))
            self.assertIn("not a git repository", str(cm.exception))
        finally:
            shutil.rmtree(d)

    def test_project_in_repo_subdirectory_excludes_with_prefix(self):
        import shutil, tempfile
        repo = Path(tempfile.mkdtemp())
        try:
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            sub = repo / "platform"
            o.cmd_init(type("A", (), {"project": str(sub), "builder": None, "reviewer": None}))
            self.assertFalse((sub / ".git").exists())  # used the existing repo, no nested one
            exclude = (repo / ".git" / "info" / "exclude").read_text()
            self.assertIn("/platform/orchestrator/local/", exclude)
        finally:
            shutil.rmtree(repo)

    def test_init_creates_one_folder_only(self):
        import shutil, tempfile
        d = Path(tempfile.mkdtemp())
        try:
            subprocess.run(["git", "init", "-q"], cwd=d, check=True)
            (d / "SPECIFICATION.md").write_text("the project's own spec")
            o.cmd_init(type("A", (), {"project": str(d), "builder": None, "reviewer": None}))
            self.assertEqual(sorted(x.name for x in d.iterdir() if x.name != ".git"),
                             ["SPECIFICATION.md", "orchestrator"])
            self.assertEqual(sorted(x.name for x in (d / "orchestrator").iterdir()),
                             ["QUESTIONS.md", "SPEC.md", "STATUS.md", "config.json"])
        finally:
            shutil.rmtree(d)

    def test_old_layout_gets_a_helpful_message(self):
        import shutil, tempfile
        d = Path(tempfile.mkdtemp())
        try:
            subprocess.run(["git", "init", "-q"], cwd=d, check=True)
            (d / "SPEC.md").write_text("x")
            (d / "orchestrator.json").write_text("{}")
            with self.assertRaises(SystemExit) as cm:
                o.cmd_run(type("A", (), {"project": str(d), "reset": False}))
            self.assertIn("old layout", str(cm.exception))
        finally:
            shutil.rmtree(d)

    def test_personal_config_layering(self):
        import tempfile
        user = Path(tempfile.mkdtemp()) / "config.json"
        user.write_text(json.dumps({"notify": {"email_to": "me@example.com", "smtp_user": "bot@example.com"},
                                    "max_rounds": 3, "digest_hours": 5}))
        (self.root / "orchestrator" / "config.json").write_text(json.dumps({"max_rounds": 9}))
        old = os.environ["ORCH_USER_CONFIG"]
        os.environ["ORCH_USER_CONFIG"] = str(user)
        try:
            cfg = o.Project(self.root).cfg
        finally:
            os.environ["ORCH_USER_CONFIG"] = old
        self.assertEqual(cfg["notify"]["email_to"], "me@example.com")  # from personal config
        self.assertEqual(cfg["notify"]["smtp_host"], "smtp.gmail.com")  # default kept
        self.assertEqual(cfg["digest_hours"], 5)                         # personal
        self.assertEqual(cfg["max_rounds"], 9)                           # project wins

    def test_second_runner_is_refused(self):
        sd = self.root / "orchestrator" / "local"
        sd.mkdir(exist_ok=True)
        (sd / "run.pid").write_text(str(os.getpid()))  # a live process "holds" the lock
        with self.assertRaises(SystemExit):
            self.run_it()


if __name__ == "__main__":
    unittest.main()
