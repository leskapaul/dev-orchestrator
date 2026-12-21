"""Environment scrubbing, git push blocking, config guarding and the security section of
doctor."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_orchestrate import Base, OK_BUILD, CLEAN, o  # noqa: E402

FAKE_ENV = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp"), "TERM": "xterm",
            "GITHUB_TOKEN": "gh", "GITHUB_PAT": "p", "AWS_ACCESS_KEY_ID": "a",
            "AWS_SECRET_ACCESS_KEY": "s", "SSH_AUTH_SOCK": "/tmp/agent", "MY_PASSWORD": "p",
            "STRIPE_TEST_SECRET": "s", "SUPABASE_SERVICE_ROLE_KEY": "k", "SENTRY_DSN": "d",
            "ANTHROPIC_API_KEY": "k", "CLAUDE_CODE_OAUTH_TOKEN": "t", "GEMINI_API_KEY": "g",
            # look alike, but aren't secrets
            "AWS_REGION": "us-east-2", "GIT_AUTHOR_NAME": "me", "NEXTAUTH_URL": "http://x",
            "XAUTHORITY": "/x", "TOKENIZERS_PARALLELISM": "false", "DATABASE_URL": "pg://x",
            "PWD": "/x"}
REMOVED = ["GITHUB_TOKEN", "GITHUB_PAT", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
           "SSH_AUTH_SOCK", "MY_PASSWORD", "STRIPE_TEST_SECRET", "SUPABASE_SERVICE_ROLE_KEY",
           "SENTRY_DSN"]
KEPT = ["PATH", "TERM", "AWS_REGION", "GIT_AUTHOR_NAME", "NEXTAUTH_URL", "XAUTHORITY",
        "TOKENIZERS_PARALLELISM", "DATABASE_URL", "PWD"]


def plain_env(**extra):
    """This process's environment without the orchestrator's own git settings, which are
    present when this suite runs as dev-orchestrator's verify command."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("GIT_CONFIG_") and k != "GH_CONFIG_DIR"}
    env.update(GIT_CONFIG_NOSYSTEM="1", **extra)
    return env


class TestChildEnv(Base):
    def env(self, agent=None, base=None, **cfg):
        if cfg:
            c = json.loads((self.root / "orchestrator" / "config.json").read_text())
            c.update(cfg)
            self.config(c)
        with mock.patch.dict(os.environ, base or FAKE_ENV, clear=True):
            p = o.Project(self.root)
            return o.child_env(p, agent=agent), o.scrubbed_names(p, agent)

    def test_verify_gets_no_secrets_and_keeps_look_alikes(self):
        env, gone = self.env()
        for k in REMOVED + ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "GEMINI_API_KEY"]:
            self.assertNotIn(k, env, k)
            self.assertIn(k, gone, k)
        for k in KEPT:
            self.assertIn(k, env, k)

    def test_each_agent_keeps_only_its_own_login(self):
        claude, _ = self.env(agent="claude")
        self.assertIn("ANTHROPIC_API_KEY", claude)
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", claude)
        self.assertNotIn("GEMINI_API_KEY", claude)
        self.assertNotIn("GITHUB_TOKEN", claude)
        agy, _ = self.env(agent="agy")
        self.assertIn("GEMINI_API_KEY", agy)
        self.assertNotIn("ANTHROPIC_API_KEY", agy)

    def test_passthrough_ignores_case_and_scrub_can_be_off(self):
        env, _ = self.env(env_passthrough=["stripe_test_*"])
        self.assertEqual(env["STRIPE_TEST_SECRET"], "s")
        self.assertNotIn("GITHUB_TOKEN", env)
        env, gone = self.env(scrub_env=False)
        self.assertEqual(env["GITHUB_TOKEN"], "gh")
        self.assertEqual(gone, [])

    def test_orchestrators_own_secret_is_removed_but_not_listed(self):
        with mock.patch.object(o, "SECRET_KEYS", {"ORCH_SMTP_PASSWORD"}):
            env, gone = self.env(base={**FAKE_ENV, "ORCH_SMTP_PASSWORD": "x"}, agent="claude")
        self.assertNotIn("ORCH_SMTP_PASSWORD", env)
        self.assertNotIn("ORCH_SMTP_PASSWORD", gone)

    def git_repos(self, d):
        run = lambda *a, cwd=d, e=None: subprocess.run(a, cwd=cwd, env=e or plain_env(HOME=d),
                                                       capture_output=True, text=True)
        run("git", "init", "-q", "--bare", "remote.git")
        run("git", "clone", "-q", "remote.git", "work")
        w = os.path.join(d, "work")
        run("git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
            "--allow-empty", "-m", "x", cwd=w)
        return run, w

    def test_push_is_blocked_even_with_the_users_own_push_rewrites(self):
        env, _ = self.env()
        self.assertTrue(env["GH_CONFIG_DIR"].endswith("gh-logged-out"))
        with tempfile.TemporaryDirectory() as d:
            run, w = self.git_repos(d)
            # a common setup: pushes to one URL rewritten to another (longest prefix wins)
            Path(d, ".gitconfig").write_text(
                f'[url "{d}/remote.git"]\n\tpushInsteadOf = {d}/remote\n')
            run("git", "remote", "set-url", "origin", f"{d}/remote", cwd=w)
            blocked = {**env, "HOME": d, "GIT_CONFIG_NOSYSTEM": "1"}
            for args in (["push", "origin", "HEAD:main"],
                         ["push", "--no-recurse-submodules", "origin", "HEAD:main"],
                         ["push", f"{d}/remote.git", "HEAD:other"]):
                r = run("git", *args, cwd=w, e=blocked)
                self.assertNotEqual(r.returncode, 0, args)
                self.assertIn("blocked-by-dev-orchestrator", r.stderr)
            self.assertEqual(run("git", "fetch", "origin", cwd=w, e=blocked).returncode, 0)
            self.assertEqual(run("git", "status", "-s", cwd=w, e=blocked).returncode, 0)
            self.assertEqual(run("git", "-c", "user.email=t@t", "-c", "user.name=t", "commit",
                                 "-q", "--allow-empty", "-m", "y", cwd=w, e=blocked).returncode, 0)
            # and without the orchestrator's settings, the same push works
            self.assertEqual(run("git", "push", "-q", "origin", "HEAD:main", cwd=w).returncode, 0)

    def test_existing_or_malformed_git_config_count(self):
        env, _ = self.env(base={**FAKE_ENV, "GIT_CONFIG_COUNT": "1",
                                "GIT_CONFIG_KEY_0": "core.editor", "GIT_CONFIG_VALUE_0": "vi"})
        self.assertEqual(env["GIT_CONFIG_COUNT"], "3")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "core.editor")
        self.assertEqual(env["GIT_CONFIG_KEY_1"], "push.recurseSubmodules")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], "vi")  # KEY_n isn't a secret
        env, _ = self.env(base={**FAKE_ENV, "GIT_CONFIG_COUNT": "lots"})
        self.assertEqual(env["GIT_CONFIG_COUNT"], "2")

    def test_push_allowed_when_turned_off(self):
        env, _ = self.env(block_git_push=False)
        self.assertNotIn("GH_CONFIG_DIR", env)
        self.assertNotIn("GIT_CONFIG_COUNT", env)


class TestVerifyEnv(Base):
    def test_verify_runs_without_secrets_and_with_push_blocked(self):
        check = ("import os,sys; e=os.environ; "
                 "bad=[k for k in ('GITHUB_TOKEN','ANTHROPIC_API_KEY') if k in e]; "
                 "ok='push.recurseSubmodules' in e.values() and not bad; "
                 "print('Ran 1 test in 0s'); print('OK' if ok else bad); sys.exit(0 if ok else 1)")
        c = json.loads((self.root / "orchestrator" / "config.json").read_text())
        c["verify_cmd"] = f'{sys.executable} -c "{check}"'
        self.config(c)
        with mock.patch.dict(os.environ, FAKE_ENV, clear=True):
            p = o.Project(self.root)
            p.out.mkdir(parents=True, exist_ok=True)
            ok, path = o.run_verify(p)
        self.assertTrue(ok, path.read_text())


class TestConfigGuard(Base):
    def test_builder_edit_to_config_is_undone_and_reported(self):
        cfg_path = self.root / "orchestrator" / "config.json"
        original = cfg_path.read_text()
        self.plan("A", [{**OK_BUILD, "write": {**OK_BUILD.get("write", {}),
                                               "orchestrator/config.json": '{"scrub_env": false}'}}])
        self.plan("B", [CLEAN])
        st = self.run_it()
        self.assertEqual(st["status"], "done")
        self.assertEqual(cfg_path.read_text(), original)
        self.assertIn("builder edited orchestrator/config.json", self.outbox())

    def test_claude_is_denied_editing_it(self):
        with mock.patch.dict(os.environ, FAKE_ENV, clear=True):
            p = o.Project(self.root)
            o.ensure_claude_settings(p)
        deny = json.loads((self.root / ".claude" / "settings.local.json").read_text())
        self.assertIn("Edit(orchestrator/config.json)", deny["permissions"]["deny"])


class TestSecurityDoctor(Base):
    def lines(self, home, users):
        with mock.patch.dict(os.environ, FAKE_ENV, clear=True):
            return "\n".join(o.security_lines(o.Project(self.root), home=home, users_dir=users))

    def test_reports_what_agents_can_reach(self):
        with tempfile.TemporaryDirectory() as d:
            users = Path(d) / "Users"
            home, other, closed = users / "me", users / "someone", users / "private"
            (home / ".ssh").mkdir(parents=True)
            (home / ".ssh" / "github").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nx")
            (home / ".ssh" / "github.pub").write_text("ssh-ed25519 AAA")
            (home / ".ssh" / "known_hosts").write_text("host key")
            (home / ".aws").mkdir()
            (home / ".aws" / "credentials").write_text("[default]")
            (home / ".npmrc").write_text("//registry/:_auth=abc\n")
            (home / ".docker").mkdir()
            (home / ".docker" / "config.json").write_text('{"credsStore": "desktop"}')
            (home / "Library/Application Support/Google/Chrome").mkdir(parents=True)
            other.mkdir()
            (other / "notes").write_text("x")
            closed.mkdir()
            closed.chmod(0o100)  # can't list, can enter
            (self.root / ".env").write_text("KEY=1")
            (self.root / ".env.example").write_text("KEY=")
            try:
                text = self.lines(home, users)
            finally:
                closed.chmod(0o755)
        self.assertIn("~/.ssh (1 private key(s)); ~/.aws/credentials; ~/.npmrc", text)
        self.assertNotIn(".docker", text)  # a credsStore helper, no token in the file
        self.assertIn("browser profiles (cookies, sessions): Chrome", text)
        self.assertIn("secrets in the project: .env\n", text)
        self.assertIn(f"{other}", text)
        self.assertIn(f"{closed} (enter only)", text)
        self.assertIn("removed (each agent keeps its own auth_env; verify gets none): "
                      "ANTHROPIC_API_KEY, AWS_ACCESS_KEY_ID", text)
        self.assertIn("git push from agents and verify: blocked", text)
        self.assertIn("isolation: none", text)

    def test_sibling_repos_count_as_exposure(self):
        with tempfile.TemporaryDirectory() as d:
            sib = self.root.parent / "sibling"
            (sib / ".git").mkdir(parents=True)
            home = Path(d) / "orch"
            home.mkdir()
            text = self.lines(home, Path(d))
        self.assertIn("other git repos next to this one that agents can read and change: 1", text)
        self.assertIn("isolation: none", text)

    def test_clean_user_looks_isolated(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d) / "orch"
            home.mkdir()
            text = self.lines(home, Path(d))
        self.assertIn("credentials agents can read: none found", text)
        self.assertIn("isolation: nothing sensitive found", text)

    def test_warns_when_guardrails_are_off(self):
        c = json.loads((self.root / "orchestrator" / "config.json").read_text())
        c.update(scrub_env=False, block_git_push=False)
        self.config(c)
        with tempfile.TemporaryDirectory() as d:
            text = self.lines(Path(d), Path(d))
        self.assertIn("WARNING: environment passed to agents unfiltered", text)
        self.assertIn("WARNING: allowed (block_git_push is off)", text)


if __name__ == "__main__":
    unittest.main()
