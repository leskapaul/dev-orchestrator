#!/usr/bin/env python3
"""dev-orchestrator: a file-based build -> verify -> adversarial-review -> fix loop
driven by CLI coding agents (Claude Code, Antigravity, ...).

Usage:
  orchestrate.py init   <project>     scaffold orchestrator/ (SPEC.md, STATUS.md, QUESTIONS.md, config.json)
  orchestrate.py run    <project>     run (or resume) the loop until done / stalled / capped
  orchestrate.py status <project>     print current state
  orchestrate.py doctor <project>     show which checks, reruns and agents are active here
  orchestrate.py digest <project>     send a progress digest now (cron-friendly)
  orchestrate.py notify-test <project> send a test notification
  orchestrate.py critique [--agent A] <project>  adversarial critique of SPEC.md before a run

Standard library only (Python 3.9+).
"""
import argparse
import email
import email.policy
import imaplib
import secrets
import datetime as dt
import hashlib
import html
import fnmatch
import json
import os
import re
import shutil
import signal
import smtplib
import subprocess
import sys
import time
import urllib.request
from email.message import EmailMessage
from email.utils import parseaddr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import checks  # noqa: E402  (deterministic checks and report parsing; no LLM)

HERE = Path(__file__).resolve().parent
PROMPTS = HERE / "prompts"
TEMPLATES = HERE / "templates"
# Everything the orchestrator keeps in a project lives in one folder, so it never mixes
# with the project's own files. Its local/ subfolder (run state, logs) is never committed.
ORCH_DIR = "orchestrator"
STATE_DIR = ORCH_DIR + "/local"
PROJECT_FILES = ("SPEC.md", "STATUS.md", "QUESTIONS.md", "config.json")

DEFAULT_CONFIG = {
    "agents": {
        # --output-format json: claude prints nothing until it finishes either way, and the
        # JSON adds token usage and a session id (for resume_builder_session).
        "claude": {
            "cmd": ["claude", "-p", "{prompt}", "--dangerously-skip-permissions",
                    "--output-format", "json"],
            # read-only: only file-reading tools exist, anything else is refused
            "review_cmd": ["claude", "-p", "{prompt}", "--tools", "Read,Grep,Glob",
                           "--permission-mode", "dontAsk", "--output-format", "json"],
            "fix_cmd": ["claude", "-p", "{prompt}", "--dangerously-skip-permissions",
                        "--output-format", "json", "--model", "sonnet"],
            "followup_review_cmd": ["claude", "-p", "{prompt}", "--tools", "Read,Grep,Glob",
                                    "--permission-mode", "dontAsk", "--output-format", "json",
                                    "--model", "sonnet"],
            "resume_args": ["--resume", "{session}"],
            # variables this agent logs in with, kept for it by scrub_env (never for verify)
            "auth_env": ["ANTHROPIC_*", "CLAUDE_*"],
        },
        "agy": {
            "cmd": ["agy", "--dangerously-skip-permissions", "--output-format", "stream-json",
                    "-p", "{prompt}"],
            # plan mode can't edit files; headless agy aborts the whole run if it tries a
            # command not on the allow list, so the list is spelled out in the prompt too
            "review_cmd": ["agy", "--mode", "plan", "--settings", "{review_settings}",
                           "--output-format", "stream-json", "-p", "{prompt}"],
            # `critique`: any command, but only in agy's terminal sandbox (no network, no
            # access outside the workspace); see README "Spec critique"
            "critique_cmd": ["agy", "--sandbox", "--mode", "plan", "--settings",
                             "{critique_settings}", "--output-format", "stream-json",
                             "-p", "{prompt}"],
            "progress_output": True,  # stream-json prints a line per step and tool call, so
                                      # agent_idle_minutes applies
            "usage_cmd": ["agy", "usage"],  # quota % remaining, recorded before/after calls
            "auth_env": ["GEMINI_*", "GOOGLE_API_KEY", "GOOGLE_GENAI_*", "ANTIGRAVITY_*"],
        },
        # agy running a Claude model: Google meters its Claude models separately from Gemini,
        # so this is real extra capacity when `claude` or `agy` (Gemini) is rate-limited.
        "agy-claude": {
            "cmd": ["agy", "--model", "claude-opus-5-5-high", "--dangerously-skip-permissions",
                    "--output-format", "stream-json", "-p", "{prompt}"],
            "review_cmd": ["agy", "--model", "claude-opus-5-5-high", "--mode", "plan",
                           "--settings", "{review_settings}", "--output-format", "stream-json",
                           "-p", "{prompt}"],
            "fix_cmd": ["agy", "--model", "claude-sonnet-5-5-high", "--dangerously-skip-permissions",
                        "--output-format", "stream-json", "-p", "{prompt}"],
            "followup_review_cmd": ["agy", "--model", "claude-sonnet-5-5-high", "--mode", "plan",
                                    "--settings", "{review_settings}", "--output-format",
                                    "stream-json", "-p", "{prompt}"],
            "critique_cmd": ["agy", "--model", "claude-opus-5-5-high", "--sandbox", "--mode",
                             "plan", "--settings", "{critique_settings}", "--output-format",
                             "stream-json", "-p", "{prompt}"],
            "progress_output": True,
            "usage_cmd": ["agy", "usage"],
            "auth_env": ["GEMINI_*", "GOOGLE_API_KEY", "GOOGLE_GENAI_*", "ANTIGRAVITY_*"],
        },
        # Optional per agent:
        #   "fix_cmd": used instead of "cmd" for fix passes (a lighter model; fixes are narrower)
        #   "followup_review_cmd": used instead of "review_cmd" for follow-up reviews
        #     (both step back to the full model when a finding repeats; see light_pass_ok)
        #   "progress_output": true if the CLI prints while it works, tool calls included
        #     (enables the idle watchdog; agy does with --output-format stream-json)
        #   "critique_cmd": used by `critique` (else review_cmd). {critique_settings} allows
        #     every command, so the command must also pass --sandbox
        #   "usage_cmd": a command printing "... NN%" quota lines, run before and after calls
        #   "resume_args": e.g. ["--resume", "{session}"], for resume_builder_session
        #   "env": extra environment variables for this agent
        #   "auth_env": names/globs of variables it logs in with, kept for it by scrub_env
        #     (e.g. add "AWS_*" for Claude on Bedrock); verify never gets them
    },
    # terminal commands a read-only reviewer may run (prefix match; the verify command is
    # added automatically). Used by agents whose review_cmd has {review_settings}.
    "review_allow_commands": ["git diff", "git log", "git show", "git status", "git ls-files",
                              "git blame", "ls", "cat", "head", "tail", "wc", "grep", "pwd"],
    "readonly_reviewer": True,
    # `critique`: who critiques orchestrator/SPEC.md (null: the reviewer), and whether agents
    # with a critique_cmd may use it (false: review_cmd and its allow list instead)
    "critique_agent": None,
    "critique_sandbox": True,
    # extra directories agents may read (e.g. a sibling repo the spec points at). Passed as
    # --add-dir to every agent call; headless agy refuses reads outside its workspace otherwise.
    "read_dirs": [],
    "directive": ("I have --dangerously-skip-permissions enabled, so you MUST not mutate or delete "
                  "any file or resource outside the current directory without my explicit "
                  "approval."),
    # Environment for agents and verify: variables whose names look like secrets (tokens,
    # passwords, API keys, cloud credentials, the SSH agent socket) are removed, so a confused
    # or prompt-injected agent can't use or leak them. List names (or globs like "STRIPE_*")
    # a project's tests or agents genuinely need in env_passthrough. See README "Security".
    "scrub_env": True,
    "env_passthrough": [],
    # Make every git push from agents and verify fail (fetch still works), and hide gh's
    # stored login. Agents never need to push; the orchestrator itself never pushes.
    "block_git_push": True,
    # Claude Code permission deny rules, written to <project>/.claude/settings.local.json before every
    # Claude call. They hold even with --dangerously-skip-permissions. Claude only.
    "deny_rules": ["Bash(sudo:*)", "Read(~/.config/dev-orchestrator/**)",
                   "Edit(~/.config/dev-orchestrator/**)"],
    # @paul/code-standards on JS/TS projects: "auto" adopts/enforces it unless existing tooling
    # might clash; true requires it; false turns it off. See README "Code standards".
    "code_standards": "auto",
    "code_standards_spec": "git+https://github.com/leskapaul/code-standards.git#v0.1.0",
    # "auto": deny Claude edits to .standards/** and lint configs while the gate is enforced
    "protect_standards": "auto",
    "roles": {"builder": "claude", "reviewer": "agy"},
    "fallback_on_limit": True,
    # who stands in, in order, while an agent is rate-limited (agents not listed: the other role's)
    # "@other" is the other role's agent; [] means no stand-in. Agents whose CLI isn't
    # installed are skipped.
    "fallbacks": {"claude": ["agy-claude", "@other"], "agy": ["agy-claude", "@other"],
                  "agy-claude": ["@other"]},
    # review even when verify failed? false: go straight to a fix pass, review once it's green
    "review_when_verify_fails": False,
    # review each build before verifying it, so findings are fixed before the slow step and a
    # clean review plus a passing verify finishes the run. "auto": when verify last took at
    # least review_before_verify_minutes; true / false: always / never
    "review_before_verify": "auto",
    "review_before_verify_minutes": 5,
    # the review prompt includes the diff when it has at most this many lines
    "review_diff_max_lines": 1500,
    "review_diff_max_chars": 60000,  # ~15k tokens; also keeps the prompt within argv limits
    "verify_cmd": "auto",
    # --- deterministic help, no LLM involved (see README "Checks the orchestrator runs") ---
    # after a failed verify, rerun just the failed tests once; if they pass, they're flaky and
    # the round passes without a fix pass. "auto" (derive the command), a command, or false.
    "rerun_failed_cmd": "auto",
    "rerun_max_failures": 5,   # more failures than this are not flakes: no rerun
    # test reports to parse for the failed-test list: "auto" (likely names written during
    # verify), a list of globs, or false (parse the text output only)
    "test_reports": "auto",
    # after a failed verify, run this (e.g. "npm run format") and verify again before the LLM
    "autofix_cmd": None,
    # for the reviewer, before each review: coverage of the changed lines ("auto" finds
    # lcov / istanbul / Cobertura / coverage.py / Go reports written by verify; or paths;
    # or false), optionally produced by coverage_cmd
    "coverage_report": "auto",
    "coverage_cmd": None,
    # project commands whose output the reviewer gets: strings or {"name": .., "cmd": ..}
    "review_checks": [],
    # gitleaks / semgrep (with a project config) / dependency audit when installed
    "review_auto_checks": True,
    # extra paths whose changes the reviewer sees as a diff (the standards configs are
    # included automatically while code standards apply)
    "protected_paths": [],
    "check_output_max_chars": 4000,  # per check
    "check_timeout_minutes": 10,
    # run once when the run finishes (e.g. mutation testing); results go in the done email
    "final_checks": [],
    # fix passes continue the builder's previous session (agents with resume_args)
    "resume_builder_session": False,
    "fail_on_zero_tests": True,
    "verify_timeout_minutes": 30,
    "agent_timeout_minutes": 60,
    # stop an agent that has printed nothing for this long (agents with progress_output only:
    # agy's stream-json prints every step and tool call; claude prints nothing until it is
    # done). Then it is retried with a note.
    "agent_idle_minutes": 30,
    "agent_poll_seconds": 30,   # how often email and digests are checked during an agent call
    "max_rounds": 6,
    "max_agent_failures": 2,
    "limit_retry_minutes": 30,
    "auth_retry_minutes": 30,
    "digest_hours": 12,
    "wait_for_answers_hours": 24,
    "answer_poll_minutes": 15,
    "git_commit": True,
    "limit_patterns": [
        r"usage limit", r"rate.?limit", r"quota", r"\b429\b", r"resource.?exhausted",
        r"too many requests", r"limit reached", r"limit will reset", r"out of (credits|tokens)",
        r"overloaded",
        # Claude Code: "You've hit your 5-hour limit · resets 11:50am (America/New_York)"
        r"hit your [\w -]{0,30}limit", r"\blimit\b[^\n]{0,40}\bresets?\b",
    ],
    "auth_patterns": [
        r"\b401\b", r"unauthori[sz]ed", r"authentication (failed|error)", r"invalid api key",
        r"please (run )?/?login", r"not logged in", r"oauth token (has )?expired",
    ],
    "notify": {
        "email_to": None,
        "email_from": None,
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 465,
        "smtp_user": None,
        "smtp_password_env": "ORCH_SMTP_PASSWORD",
        "ntfy_topic": None,
        "ntfy_server": "https://ntfy.sh",
        "reply_by_email": True,
        "imap_host": "imap.gmail.com",
        "imap_folder": "[Gmail]/All Mail",
        "mail_poll_minutes": 5,
    },
}

SECRETS_FILE = Path.home() / ".config" / "dev-orchestrator" / "secrets.env"


def user_config_path():
    """Personal settings shared by all your projects (email, agent commands). Never committed."""
    return Path(os.environ.get("ORCH_USER_CONFIG")
                or Path.home() / ".config" / "dev-orchestrator" / "config.json")


def load_json(path):
    return json.loads(path.read_text()) if path.exists() else {}


# ---------------------------------------------------------------- utilities

def now():
    return time.time()


def ts(t=None):
    return dt.datetime.fromtimestamp(t or now()).strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    print(f"[{ts()}] {msg}", flush=True)


def deep_merge(base, over):
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


SECRET_KEYS = set()


def load_secrets():
    if SECRETS_FILE.exists():
        for line in SECRETS_FILE.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
                SECRET_KEYS.add(k.strip())


# Environment variable names that look like credentials: a "_"-separated part of the name is
# one of these words (so GITHUB_TOKEN and SSH_AUTH_SOCK match; GIT_AUTHOR_NAME, XAUTHORITY,
# NEXTAUTH_URL and TOKENIZERS_PARALLELISM don't). KEY catches AWS_ACCESS_KEY_ID, STRIPE_KEY,
# RAILS_MASTER_KEY, ...; AUTH covers SSH_AUTH_SOCK, the SSH agent, which needs no key file.
SECRET_WORDS = {"TOKEN", "TOKENS", "SECRET", "SECRETS", "PASSWORD", "PASSWORDS", "PASSWD",
                "PASSPHRASE", "CREDENTIAL", "CREDENTIALS", "COOKIE", "COOKIES", "PAT", "AUTH",
                "OAUTH", "KEY", "KEYS", "APIKEY", "PRIVATEKEY", "DSN"}
NOT_SECRET = {"PWD", "OLDPWD"}
BLOCKED_PUSH = "push-blocked-by-dev-orchestrator::"


def secret_name(name):
    up = name.upper()
    if up in NOT_SECRET or up.startswith("GIT_CONFIG_"):  # git's own KEY_n/VALUE_n pairs
        return False
    return bool(SECRET_WORDS & set(up.split("_")))


def name_in(name, patterns):
    return any(fnmatch.fnmatchcase(name.upper(), p.upper()) for p in patterns)


def scrubbed_names(proj, agent=None, env=None):
    """Secret-looking names child_env removes (beyond the orchestrator's own secrets, which
    are always removed). An agent keeps the variables it logs in with (its auth_env)."""
    if not proj.cfg.get("scrub_env", True):
        return []
    env = os.environ if env is None else env
    keep = list(proj.cfg.get("env_passthrough") or [])
    if agent:
        keep += list(proj.cfg["agents"].get(agent, {}).get("auth_env") or [])
    own = SECRET_KEYS | {proj.cfg["notify"].get("smtp_password_env") or ""}
    return sorted(k for k in env if k not in own and secret_name(k) and not name_in(k, keep))


def child_env(proj, extra=None, agent=None):
    """Environment for agents (agent=name) and for verify and other project commands
    (agent=None): without the orchestrator's own secrets, without secret-looking variables
    (scrub_env; an agent keeps its own auth_env), and with git push blocked (block_git_push)."""
    hidden = SECRET_KEYS | {proj.cfg["notify"].get("smtp_password_env") or ""}
    hidden |= set(scrubbed_names(proj, agent))
    env = {k: v for k, v in os.environ.items() if k not in hidden}
    if proj.cfg.get("block_git_push", True):
        # push.recurseSubmodules is read by `git push` alone, before anything else, and an
        # invalid value makes it stop ("bad push.recursesubmodules argument"), whatever the
        # user's own url.*.pushInsteadOf rules or command-line flags; fetch, pull, commit and
        # the rest never read it. The pushInsteadOf rewrite is a second line for old gits.
        try:
            n = max(0, int(env.get("GIT_CONFIG_COUNT") or 0))
        except ValueError:
            n = 0
        env.update({f"GIT_CONFIG_KEY_{n}": "push.recurseSubmodules",
                    f"GIT_CONFIG_VALUE_{n}": "blocked-by-dev-orchestrator",
                    f"GIT_CONFIG_KEY_{n + 1}": f"url.{BLOCKED_PUSH}.pushInsteadOf",
                    f"GIT_CONFIG_VALUE_{n + 1}": "",
                    "GIT_CONFIG_COUNT": str(n + 2)})
        env["GH_CONFIG_DIR"] = str(proj.sd / "gh-logged-out")  # gh sees no stored login
    env.update(extra or {})
    return env


TERMINAL_SLOT = "\x00TERMINAL\x00"  # filled per agent in run_agent; never occurs in file text


SHARED_PROMPTS = {"test_layers": "test-layers.md", "structure": "structure.md",
                  "self_check": "self-check.md"}


def render(template_name, **vars_):
    """One pass, so text substituted in (a diff, an answer) is never itself substituted."""
    vars_.setdefault("terminal", TERMINAL_SLOT)
    text = (PROMPTS / template_name).read_text()
    for name, file in SHARED_PROMPTS.items():  # rules shared by the builder prompts
        if "{{%s}}" % name in text:
            vars_.setdefault(name, (PROMPTS / file).read_text().strip())
    return re.sub(r"\{\{(\w+)\}\}",
                  lambda m: str(vars_[m.group(1)]) if m.group(1) in vars_ else m.group(0), text)


REPAIRABLE = ("Expecting ',' delimiter", "Expecting ':' delimiter")


def loads_lenient(text):
    """json.loads that also repairs the most common agent mistake: unescaped double quotes
    inside a string value (e.g. "detail": "Number("") is 0"). Each failure points just past a
    quote that ended a string too early, so that quote is escaped and parsing retried."""
    for _ in range(500):
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            q = text.rfind('"', 0, e.pos)
            if e.msg not in REPAIRABLE or q <= 0 or text[q - 1] == "\\":
                raise
            text = text[:q] + '\\"' + text[q + 1:]
    raise json.JSONDecodeError("too many repairs", text, 0)


def extract_json(text):
    """Return the last parseable ```json fenced block in text (tolerating unescaped quotes)."""
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    for b in reversed(blocks):
        try:
            return loads_lenient(b)
        except json.JSONDecodeError:
            continue
    return None


class Project:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.dir = self.root / ORCH_DIR
        self.sd = self.root / STATE_DIR
        self.out = self.sd / "out"
        self.logs = self.sd / "logs"
        # defaults < your personal config < the project's orchestrator/config.json
        self.cfg = deep_merge(deep_merge(DEFAULT_CONFIG, load_json(user_config_path())),
                              load_json(self.dir / "config.json"))
        self.state_path = self.sd / "state.json"
        self.state = self._load_state()

    # ------------------------------------------------------------ state
    def _load_state(self):
        if self.state_path.exists():
            return json.loads(self.state_path.read_text())
        return {
            "round": 1, "phase": "implement", "status": "new",
            "started": now(), "last_digest": now(), "limited_until": {},
            "fingerprints": [], "history": [], "next_qid": 1,
            "verify_passed": None, "failures": 0, "done_at": None,
        }

    def save(self):
        self.sd.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2))
        tmp.replace(self.state_path)

    def event(self, msg):
        log(msg)
        self.state["history"].append({"t": now(), "round": self.state["round"],
                                      "phase": self.state["phase"], "msg": msg})
        self.state["history"] = self.state["history"][-200:]
        self.save()

    def rel(self, p):
        return os.path.relpath(p, self.root)


# ---------------------------------------------------------------- questions
# QUESTIONS.md is owned by the driver. Each entry:
#   ## Q3 [open] (round 2, review)
#   <question text>
#
#   **Answer:**
#   <your answer here; once non-empty the question counts as answered>
# Status tags: open -> answered (auto-detected) -> applied (after a fix pass).

Q_HEADER = re.compile(r"^## Q(\d+) \[(open|answered|applied)\](.*)$", re.M)


def parse_questions(text):
    qs = []
    matches = list(Q_HEADER.finditer(text))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[m.end():end]
        parts = re.split(r"\*\*Answer:\*\*", body, maxsplit=1)
        question = parts[0].strip()
        answer = parts[1].strip() if len(parts) > 1 else ""
        answer = re.sub(r"<!--.*?-->", "", answer, flags=re.S).strip()
        status = m.group(2)
        if status == "open" and answer:
            status = "answered"
        qs.append({"id": int(m.group(1)), "status": status, "meta": m.group(3).strip(),
                   "question": question, "answer": answer})
    return qs


def write_questions(proj, qs):
    head = ("# Questions\n\nThe orchestrator adds items here that it judged ambiguous. "
            "Write your answer under **Answer:** (leave the header alone). Answered questions "
            "are applied on the next fix pass.\n\n")
    parts = []
    for q in qs:
        parts.append(f"## Q{q['id']} [{q['status']}] {q['meta']}\n{q['question']}\n\n"
                     f"**Answer:**\n{q['answer'] or '<!-- your answer -->'}\n")
    (proj.dir / "QUESTIONS.md").write_text(head + "\n".join(parts))


def load_questions(proj):
    p = proj.dir / "QUESTIONS.md"
    return parse_questions(p.read_text()) if p.exists() else []


def add_questions(proj, new, source):
    if not new:
        return []
    qs = load_questions(proj)
    existing = {q["question"].strip().lower() for q in qs}
    added = []
    for text in new:
        text = (text or "").strip()
        if not text or text.lower() in existing:
            continue
        proj.state["next_qid"] = max([proj.state["next_qid"]] + [x["id"] + 1 for x in qs])
        q = {"id": proj.state["next_qid"], "status": "open",
             "meta": f"(round {proj.state['round']}, {source})", "question": text, "answer": ""}
        proj.state["next_qid"] += 1
        qs.append(q)
        added.append(q)
    if added:
        write_questions(proj, qs)
        proj.save()
    return added


# ---------------------------------------------------------------- notify

def notify(proj, subject, body, redact=()):
    n = proj.cfg["notify"]
    name = proj.root.name
    subject = f"[orchestrator:{name}] {subject}"
    sent = False
    if n.get("email_to") and n.get("smtp_user"):
        pw = os.environ.get(n.get("smtp_password_env") or "", "")
        if not pw:
            log(f"email skipped: env var {n.get('smtp_password_env')} not set")
        else:
            try:
                msg = EmailMessage()
                msg["Subject"] = subject
                msg["From"] = n.get("email_from") or n["smtp_user"]
                msg["To"] = n["email_to"]
                msg["X-Orchestrator"] = "1"
                msg.set_content(body)
                port = int(n.get("smtp_port", 465))
                if port == 465:
                    with smtplib.SMTP_SSL(n["smtp_host"], port, timeout=30) as s:
                        s.login(n["smtp_user"], pw)
                        s.send_message(msg)
                else:
                    with smtplib.SMTP(n["smtp_host"], port, timeout=30) as s:
                        s.starttls()
                        s.login(n["smtp_user"], pw)
                        s.send_message(msg)
                sent = True
            except Exception as e:  # never let notification failure kill the loop
                log(f"email failed: {e}")
    if n.get("ntfy_topic"):
        try:
            req = urllib.request.Request(
                f"{n.get('ntfy_server', 'https://ntfy.sh').rstrip('/')}/{n['ntfy_topic']}",
                data=body[:3500].encode(), headers={"Title": subject[:200]}, method="POST")
            urllib.request.urlopen(req, timeout=20).read()
            sent = True
        except Exception as e:
            log(f"ntfy failed: {e}")
    proj.sd.mkdir(exist_ok=True)
    for secret in redact:  # reply tokens never land anywhere an agent can read
        subject, body = subject.replace(secret, "[token]"), body.replace(secret, "[token]")
    with open(proj.sd / "outbox.log", "a") as f:
        f.write(f"\n===== {ts()} {'SENT' if sent else 'NOT SENT'}: {subject}\n{body}\n")
    log(f"notify ({'sent' if sent else 'outbox only'}): {subject}")


def digest_text(proj):
    s = proj.state
    qs = load_questions(proj)
    open_q = [q for q in qs if q["status"] == "open"]
    lines = [
        f"Project: {proj.root}",
        f"Status: {s['status']}   Round: {s['round']}/{proj.cfg['max_rounds']}   Phase: {s['phase']}",
        f"Started: {ts(s['started'])}   Verify passed last time: {s.get('verify_passed')}",
        f"Verify command: {verify_desc(proj)}",
        f"Open questions: {len(open_q)}",
    ]
    lim = {a: ts(t) for a, t in s.get("limited_until", {}).items() if t > now()}
    if lim:
        lines.append(f"Rate-limited agents (retry at): {lim}")
    lines.append("\nRecent events:")
    since = s.get("last_digest", 0)
    recent = [h for h in s["history"] if h["t"] >= since] or s["history"][-10:]
    for h in recent[-40:]:
        lines.append(f"  {ts(h['t'])}  r{h['round']} {h['phase']}: {h['msg']}")
    for q in open_q:
        lines.append(f"\nQ{q['id']} {q['meta']}: {q['question'][:600]}")
    status_md = proj.dir / "STATUS.md"
    if status_md.exists():
        lines.append("\n----- STATUS.md -----\n" + status_md.read_text()[:6000])
    if (proj.root / ".git").exists():
        r = subprocess.run(["git", "log", "--oneline", "-15"], cwd=proj.root,
                           capture_output=True, text=True)
        lines.append("\n----- git log -----\n" + r.stdout)
    return "\n".join(lines)


def maybe_digest(proj, force=False):
    hours = proj.cfg.get("digest_hours") or 0
    if force or (hours and now() - proj.state.get("last_digest", 0) >= hours * 3600):
        notify(proj, f"digest: {proj.state['status']}, round {proj.state['round']}",
               digest_text(proj))
        proj.state["last_digest"] = now()
        proj.save()


def housekeeping(proj, force_mail=False):
    maybe_digest(proj)
    check_mail(proj, force=force_mail)


def sleep_until(proj, until, reason):
    """Sleep in chunks so digests and email replies keep flowing while we wait."""
    while now() < until:
        housekeeping(proj)
        time.sleep(max(1, min(60, until - now())))


# ---------------------------------------------------------------- code standards

CS_PACKAGE = "@paul/code-standards"
CS_TS_RANGE = ((5, 0), (6, 1))  # the package's typescript peer range: >=5.0.0 <6.1.0
CS_CONFLICT_GLOBS = ["eslint.config.*", ".eslintrc", ".eslintrc.*", ".prettierrc", ".prettierrc.*",
                     "prettier.config.*", "biome.json", "biome.jsonc", ".jscpd.json",
                     ".dependency-cruiser.*", "knip.json", "knip.config.*"]
NON_JS_MANIFESTS = {"pyproject.toml", "requirements.txt", "setup.py", "setup.cfg", "Pipfile",
                    "Cargo.toml", "go.mod", "Gemfile", "pom.xml", "build.gradle",
                    "build.gradle.kts", "composer.json", "mix.exs", "Package.swift"}
NON_JS_SOURCE = {".py", ".rs", ".go", ".rb", ".java", ".kt", ".swift", ".c", ".cc", ".cpp",
                 ".h", ".cs", ".php", ".ex", ".exs", ".scala"}
# what a project may contain and still count as greenfield (besides dot-files and dot-dirs)
GREENFIELD_OK = re.compile(r"^(orchestrator|docs|(README|LICENSE|DESIGN|CHANGELOG|CONTRIBUTING)[^/]*|[^/]*\.md)$", re.I)
# Claude deny rules that keep builders from loosening the gate. `Edit` rules cover every
# file-writing tool (a path-scoped `Write(...)` rule is accepted but never matched).
# `standards check --update` (only tightens the baseline) and `npm run format` stay allowed.
STANDARDS_DENY = ["Edit(./.standards/**)", "Edit(./eslint.config.*)", "Edit(./.jscpd.json)",
                  "Edit(./.dependency-cruiser.*)", "Edit(./knip.json)", "Edit(./.prettierrc*)",
                  "Edit(./.prettierignore)", "Bash(*standards baseline*)"]
PROTECTED_CONFIGS = ("`eslint.config.*`, `.jscpd.json`, `.dependency-cruiser.*`, `knip.json`, "
                     "`.prettierrc*`, `.prettierignore`")


def tristate(value):
    """'auto' | True | False config values (JSON booleans or the strings)."""
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    return value if isinstance(value, bool) else "auto"


def _version(text):
    m = re.search(r"(\d+)(?:\.(\d+))?", text or "")
    return (int(m.group(1)), int(m.group(2) or 0)) if m else None


def typescript_conflict(root, pkg):
    """A reason string if the project's TypeScript is outside the supported peer range."""
    declared = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}.get("typescript")
    if declared is None:
        return None
    lo, hi = CS_TS_RANGE
    installed = load_json(root / "node_modules" / "typescript" / "package.json").get("version")
    if not installed:
        try:
            lock = load_json(root / "package-lock.json")
        except json.JSONDecodeError:
            lock = {}
        installed = (lock.get("packages") or {}).get("node_modules/typescript", {}).get("version")
    if installed:
        v = _version(installed)
        if v and not lo <= v < hi:
            return f"typescript {installed} is installed; {CS_PACKAGE} supports >=5.0.0 <6.1.0"
        return None
    v = _version(declared)
    if v is None:
        return None  # "latest", "*", a tag...: nothing to go on
    open_ended = declared.strip().startswith(">") and "<" not in declared
    may_float_past = declared.strip().startswith("^") and v[0] >= 6  # ^6.0 allows 6.1+
    if not lo <= v < hi or may_float_past or open_ended:
        return (f"typescript {declared!r} is declared; {CS_PACKAGE} supports >=5.0.0 <6.1.0")
    return None


def inspect_code_standards(root):
    """Classify a project for @paul/code-standards. Returns (state, reasons), state one of
    adopted | adoptable | conflict | greenfield | non_js."""
    root = Path(root)
    pkg_path = root / "package.json"
    if not pkg_path.exists():
        entries = [p for p in root.iterdir()] if root.exists() else []
        manifests = sorted(p.name for p in entries if p.name in NON_JS_MANIFESTS)
        if manifests:
            return "non_js", [f"no package.json; found {', '.join(manifests)}"]
        source = None
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")
                           and d not in ("node_modules", ORCH_DIR)]
            if len(Path(dirpath).relative_to(root).parts) >= 3:
                dirnames[:] = []
            source = next((f for f in filenames if Path(f).suffix in NON_JS_SOURCE), None)
            if source:
                source = os.path.relpath(Path(dirpath) / source, root)
                break
        if source:
            return "non_js", [f"no package.json; found non-JS/TS source such as {source}"]
        other = sorted(p.name for p in entries
                       if not p.name.startswith(".") and not GREENFIELD_OK.match(p.name))
        if other:
            return "non_js", [f"no package.json, but other project files: {', '.join(other[:8])}"]
        return "greenfield", ["no package.json and no other project files yet"]
    try:
        pkg = json.loads(pkg_path.read_text())
    except json.JSONDecodeError as e:
        return "conflict", [f"package.json is not valid JSON ({e})"]
    deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
    if CS_PACKAGE in deps:
        return "adopted", [f"{CS_PACKAGE} is in package.json"]
    if (root / ".standards" / "baseline.json").exists() and "standards" in (pkg.get("scripts") or {}):
        return "adopted", [".standards/baseline.json and a `standards` script exist"]
    reasons = []
    for pattern in CS_CONFLICT_GLOBS:
        reasons += [f"existing config file {p.name}" for p in sorted(root.glob(pattern)) if p.is_file()]
    reasons = list(dict.fromkeys(reasons))
    reasons += [f"inline \"{k}\" in package.json" for k in ("eslintConfig", "prettier") if k in pkg]
    ts_reason = typescript_conflict(root, pkg)
    if ts_reason:
        reasons.append(ts_reason)
    if reasons:
        return "conflict", reasons
    return "adoptable", ["package.json without existing lint/format tooling"]


def standards_state(proj):
    """(state, reasons) for this project right now; state 'off' when code_standards is false."""
    if tristate(proj.cfg.get("code_standards", "auto")) is False:
        return "off", ["code_standards is false"]
    return inspect_code_standards(proj.root)


def standards_enforced(proj):
    return standards_state(proj)[0] == "adopted"


def protect_standards_active(proj):
    setting = tristate(proj.cfg.get("protect_standards", "auto"))
    if setting != "auto":
        return setting
    return standards_enforced(proj)


def standards_cmd(proj):
    """The gate command: the `standards` script if the project has one."""
    try:
        scripts = load_json(proj.root / "package.json").get("scripts") or {}
    except json.JSONDecodeError:
        scripts = {}
    return "npm run standards" if "standards" in scripts else "npx --no-install standards check"


def invokes_standards(cmd):
    return bool(re.search(r"\bstandards\b", cmd or ""))


def standards_block(proj, role, kind=None):
    state, _ = standards_state(proj)
    spec = proj.cfg.get("code_standards_spec") or ""
    if state == "adopted" and role == "builder":
        return (f"CODE STANDARDS: {CS_PACKAGE} is enforced as part of verification "
                f"(`{standards_cmd(proj)}` must pass after the tests). Don't edit the lint/quality "
                f"configs ({PROTECTED_CONFIGS}), don't hand-edit `.standards/baseline.json`, and "
                "don't run `standards baseline` to make verification pass. If a rule or config "
                "change is genuinely required, request it under \"approvals\" instead. Fix "
                "formatting drift with `npm run format`. The orchestrator runs the gate itself "
                "after the tests, so run `npx standards check --update` just once, before "
                "finishing (it runs the same checks and tightens `.standards/baseline.json` for "
                "any debt you removed), not after every change.")
    if state == "adopted" and role == "reviewer":
        base = base_commit(proj) if hasattr(proj, "state") else None
        rng = f"`git diff {base[:12]}`" if base else "`git diff`"
        return (f"CODE STANDARDS CHECK: inspect the changes ({rng}, or WHAT CHANGED above) for "
                "changes to `.standards/**` and to the "
                f"lint/quality configs ({PROTECTED_CONFIGS}). Downward tightening of "
                "`.standards/baseline.json` (from `standards check --update`) is expected and good. "
                "Any baseline entry that grew or was newly added, and any rule or config weakening "
                "that the human did not explicitly approve in the answered questions, is a "
                "finding with severity \"high\".")
    if state == "greenfield" and role == "builder" and kind == "implement":
        return ("CODE STANDARDS: if you scaffold a new JS/TS project (a package.json), install "
                f"{CS_PACKAGE} as a devDependency (`npm install --save-dev \"{spec}\"`), initialise "
                f"it with `npx standards init --package-spec \"{spec}\"`, format with `npm run "
                "format`, and make sure `npm run standards` passes with zero debt. It then runs as "
                "part of verification.")
    return ""


def run_npm_step(cmd, root):
    """Runs one adoption step with its output shown; (ok, message). Patched in tests."""
    try:
        r = subprocess.run(cmd, cwd=root)
    except FileNotFoundError:
        return False, f"{cmd[0]} not found; install Node.js 24+ first"
    return r.returncode == 0, f"exit {r.returncode}"


def adopt_code_standards(root, spec):
    """npm install + standards init. On failure, package.json and package-lock.json are put
    back as they were. Returns True on success."""
    root = Path(root)
    saved = {n: (root / n).read_bytes() if (root / n).exists() else None
             for n in ("package.json", "package-lock.json")}
    before = set(uncommitted_changes(root)) if in_git_repo(root) else set()
    steps = [["npm", "install", "--save-dev", spec],
             # --no-install: never fetch an unrelated "standards" package from the registry
             ["npx", "--no-install", "standards", "init", "--package-spec", spec]]
    for cmd in steps:
        print(f"$ {' '.join(cmd)}")
        ok, why = run_npm_step(cmd, root)
        if ok:
            continue
        for name, content in saved.items():
            if content is None:
                (root / name).unlink(missing_ok=True)
            else:
                (root / name).write_bytes(content)
        print(f"\n{CS_PACKAGE} was NOT adopted: `{' '.join(cmd)}` failed ({why}). "
              "package.json and package-lock.json are restored.")
        left = [l for l in (uncommitted_changes(root) if in_git_repo(root) else [])
                if l not in before]
        if left:
            print("Other files it changed (review or `git checkout`/delete them):\n  "
                  + "\n  ".join(left[:20]))
        print("Fix the cause (network, access to GitHub, Node.js 24+) and run `init` again, "
              "or set \"code_standards\": false in orchestrator/config.json.")
        return False
    return True


def init_code_standards(root, cfg, skip=False):
    """The code-standards part of `init`."""
    setting = tristate(cfg.get("code_standards", "auto"))
    if skip or setting is False:
        print(f"\n{CS_PACKAGE}: skipped ({'--no-standards' if skip else 'code_standards is false'}).")
        return
    state, reasons = inspect_code_standards(root)
    spec = cfg.get("code_standards_spec")
    if state == "adopted":
        print(f"\n{CS_PACKAGE} is already configured; `run` enforces it automatically.")
    elif state == "adoptable":
        print(f"\nAdopting {CS_PACKAGE} ({spec}); pass --no-standards to skip.")
        if adopt_code_standards(root, spec):
            print(f"\n{CS_PACKAGE} adopted. Once, before `run`: `npm run format`, then commit "
                  "everything (package.json, configs, .standards/baseline.json, formatting).")
    elif state == "conflict":
        print(f"\n{CS_PACKAGE} NOT adopted: this project already has tooling it could clash with:\n  "
              + "\n  ".join(reasons) + "\nNothing was installed or changed. Adopt it by hand "
              "(see the code-standards README), or set \"code_standards\": false in "
              "orchestrator/config.json to silence this.")
    elif state == "greenfield":
        print(f"\nNo package.json yet: if the builder scaffolds a JS/TS project, it is told to "
              f"install and configure {CS_PACKAGE}, which is then enforced.")
    # non_js: nothing to say until there are presets for other stacks


# ---------------------------------------------------------------- agents

class AgentLimited(Exception):
    pass


def classify_failure(proj, output, code):
    text = output[-4000:].lower()
    # On a clean exit only trust a match in short output (avoids false positives when the
    # agent merely *talks* about logins or rate limits in real work).
    trusted = code != 0 or len(output.strip()) < 600
    for pat in proj.cfg["auth_patterns"]:
        if re.search(pat, text) and trusted:
            return "auth"
    for pat in proj.cfg["limit_patterns"]:
        if re.search(pat, text) and trusted:
            return "limit"
    return "error" if code != 0 else None


RESET_RE = re.compile(r"\bresets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)\b"
                      r"(?:\s*\(([A-Za-z_]+(?:/[A-Za-z0-9_+-]+)+)\))?", re.I)


# agy: "Resets in 2h14m15s", "resets in 59m25s"; also "try again in 3 hours 5 minutes"
RESET_IN_RE = re.compile(
    r"\b(?:resets?|try again|retry)\s+in\s+((?:\d+\s*(?:d|days?|h|hrs?|hours?|m|mins?|minutes?|"
    r"s|secs?|seconds?)(?![a-z])[\s,]*(?:and\s+)?)+)", re.I)
DURATION_PART = re.compile(r"(\d+)\s*(d|h|m|s)", re.I)


def limit_reset_time(output, now_dt=None):
    """Epoch seconds when a reported usage limit resets, or None. Understands a clock time
    ("resets 11:50am (America/New_York)"; without a time zone it is local time, and a time
    already past means tomorrow) and a duration ("Resets in 2h14m15s")."""
    tail = output[-4000:]
    durations = list(RESET_IN_RE.finditer(tail))
    if durations:
        unit = {"d": 86400, "h": 3600, "m": 60, "s": 1}
        secs = sum(int(n) * unit[u.lower()]
                   for n, u in DURATION_PART.findall(durations[-1].group(1)))
        if secs:
            base = (now_dt or dt.datetime.now(dt.timezone.utc)).timestamp()
            return base + secs + 60  # a minute of slack after the reset
    m = RESET_RE.search(tail)
    if not m:
        return None
    hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3).lower()
    if not 1 <= hour <= 12 or minute > 59:
        return None
    hour %= 12
    if ampm == "pm":
        hour += 12
    tz = None
    if m.group(4):
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(m.group(4))
        except Exception:
            tz = None
    now_dt = now_dt or dt.datetime.now(dt.timezone.utc)
    if tz is not None:
        now_dt = now_dt.astimezone(tz)
    elif now_dt.tzinfo is not None:
        now_dt = now_dt.astimezone()  # local time
    at = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if at <= now_dt:
        at += dt.timedelta(days=1)
    return at.timestamp() + 60  # a minute of slack after the reset


def ensure_claude_settings(proj, record=True):
    """(Re)write deny rules into the project's Claude settings; restores them if tampered with.
    record=False (outside a run) leaves the run state alone."""
    rules = list(proj.cfg.get("deny_rules") or [])
    protect = protect_standards_active(proj)
    if protect:
        rules += STANDARDS_DENY
    path = proj.root / ".claude" / "settings.local.json"  # personal; excluded from git
    if not rules and not path.exists():
        return
    if rules:
        # agents must not loosen their own rules, or the orchestrator's settings for the
        # next run (scrub_env, block_git_push, agent commands); see guard_config for agy
        rules += ["Edit(.claude/**)", "Edit(orchestrator/config.json)"]
    try:
        cur = json.loads(path.read_text()) if path.exists() else {}
    except json.JSONDecodeError:
        cur = {}
    deny = cur.setdefault("permissions", {}).setdefault("deny", [])
    missing = [r for r in rules if r not in deny]
    # protection switched off (protect_standards: false, or the gate no longer applies)
    stale = [] if protect else [r for r in deny if r in STANDARDS_DENY]
    if missing or stale:
        tracked = set(proj.state.get("deny_written") or []) if isinstance(
            proj.state.get("deny_written"), list) else set()
        lost = [r for r in missing if r in tracked]
        if path.exists() and lost and record:
            proj.event(f"deny rules were removed from .claude/settings.local.json; restored {lost}")
        deny[:] = [r for r in deny if r not in stale] + missing
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(cur, indent=2) + "\n")
    if record:
        proj.state["deny_written"] = rules


def light_fix_ok(proj):
    """fix_cmd (a lighter model) is used only after a review, and not once the review repeats
    an earlier finding or verify has failed twice running: then the full model takes over."""
    last = proj.state.get("last_review")
    if not last:  # nothing reviewed yet: the implement pass may be far from done
        return False
    if proj.state.get("verify_fail_streak", 0) >= 2 and not proj.state.get("unverified"):
        return False

    def titles(r):
        return {re.sub(r"\W+", " ", str(f.get("title", "")).lower()).strip()
                for f in previous_findings(proj, r)}
    latest = titles(last["round"])
    return not any(latest & titles(r) for r in range(1, last["round"]))


def light_review_ok(proj):
    """followup_review_cmd (a lighter model) only for a follow-up review, which checks a
    fix's diff against the previous findings, and not once a finding has repeated."""
    last = proj.state.get("last_review")
    if not (proj.cfg.get("git_commit") and last and last.get("commit")):
        return False
    return light_fix_ok(proj)


def agent_cmd(proj, agent_name, role, label=None):
    spec = proj.cfg["agents"][agent_name]
    if role == "reviewer" and proj.cfg.get("readonly_reviewer") and spec.get("review_cmd"):
        if spec.get("followup_review_cmd") and light_review_ok(proj):
            return spec["followup_review_cmd"]
        return spec["review_cmd"]
    if role == "builder" and label == "fix" and spec.get("fix_cmd") and light_fix_ok(proj):
        return spec["fix_cmd"]
    return spec["cmd"]


def review_allowed(proj):
    cmds = list(proj.cfg.get("review_allow_commands") or [])
    vc = verify_cmd(proj)
    if vc and not getattr(proj, "state", {}).get("unverified"):  # before verify, the orchestrator runs it next
        cmds.append(vc)
        cmds += [part.strip() for part in re.split(r"&&|;", vc) if part.strip()]
    if standards_enforced(proj):
        cmds.append(standards_cmd(proj))
    return list(dict.fromkeys(cmds))


def terminal_text(proj, agent_name, role):
    base = agent_cmd(proj, agent_name, role)
    if role != "reviewer" or base is proj.cfg["agents"][agent_name]["cmd"]:
        return ""
    if any("{review_settings}" in c for c in base):
        return allowlist_terminal(review_allowed(proj))
    return ("TERMINAL: you have no terminal in this session. Use your file-reading and search "
            "tools; the verification output is in the file named above.")


def allowlist_terminal(cmds):
    listed = ", ".join(f"`{c}`" for c in cmds)
    return ("TERMINAL: you may run ONLY these terminal commands (with any arguments): "
            f"{listed}. Any other terminal command, and any pipe, redirection or command "
            "chaining, ends your session with nothing reported, so don't try: run one simple "
            "command at a time (an allowed `git status` doesn't cover `git status && git log`). "
            "Put every path or argument that contains [ ] * ? or other glob characters in "
            "single quotes (e.g. `git diff main...HEAD -- 'src/app/[id]/page.tsx'`); unquoted, "
            "the command is refused the same way. Use your file-reading and search tools for "
            "everything else, including searches across the whole repository.")


def allow_settings(cmds):
    return json.dumps({"permissions": {"allow": [f"command({c})" for c in cmds]}})


def with_read_dirs(proj, agent_name, base):
    flag = proj.cfg["agents"][agent_name].get("add_dir_flag", "--add-dir")
    extra = []
    for d in proj.cfg.get("read_dirs") or []:
        extra += [flag, os.path.normpath(proj.root / os.path.expanduser(d))]
    return [base[0]] + extra + list(base[1:]) if extra and flag else list(base)


STREAM_EVENTS = ("init", "step_update", "result", "error")


def stream_events(output):
    """agy --output-format stream-json: (events, other lines), or (None, None) if the
    output isn't an event stream."""
    events, other = [], []
    for line in output.splitlines():
        t = line.strip()
        if t.startswith("{") and t.endswith("}"):
            try:
                ev = json.loads(t)
            except ValueError:
                ev = None
            # agy's shape: {"event": "<kind>", "<kind>": {...}}
            name = ev.get("event") if isinstance(ev, dict) else None
            if isinstance(name, str) and (name in STREAM_EVENTS or name in ev):
                events.append(ev)
                continue
        other.append(line)
    return (events, other) if events else (None, None)


def unwrap_stream(events, other):
    """(text, meta) from an agy event stream. Lines that aren't events (stderr: limit
    messages, errors) are kept after the text, and in meta["diagnostics"], so failures can
    still be classified (and the tail, where limit messages are looked for, keeps them)."""
    result = next((e["result"] for e in reversed(events)
                   if e.get("event") == "result" and isinstance(e.get("result"), dict)), None)
    # events other than progress (errors, or kinds added later) that mention a failure
    errors = [json.dumps(e) for e in events if e.get("event") not in ("init", "step_update", "result")
              and re.search(r"error|fail|quota|limit|exhaust", json.dumps(e), re.I)]
    rest = "\n".join(l for l in other if l.strip())
    if result is None:  # stopped before it finished: keep what it had said so far
        text = "".join((e.get("step_update") or {}).get("text_delta") or "" for e in events)
        conv = next((c for e in events for c in [e.get("conversation_id"),
                     (e.get("step_update") or {}).get("conversation_id")] if c), None)
        meta = {"session": conv, "is_error": False}  # the exit code decides
        tokens = {"in": 0, "cached": 0, "out": 0}
        for e in events:
            u = (e.get("step_update") or {}).get("usage") or {}
            tokens["in"] += (u.get("input_tokens") or 0) + (u.get("cache_read_tokens") or 0)
            tokens["cached"] += u.get("cache_read_tokens") or 0
            tokens["out"] += (u.get("output_tokens") or 0) + (u.get("thinking_tokens") or 0)
        if any(tokens.values()):
            meta["tokens"] = tokens
        meta["response"] = text
        partial = text[-2000:]  # it crashed or was stopped: its last words may say why
    else:
        text, meta = agy_result(result)
        partial = ""
    commands = [((s.get("tool_info") or {}).get("parameters") or {}).get("CommandLine")
                for e in events for s in [e.get("step_update") or {}]
                if s.get("tool_name") == "run_command"]
    refused = [a for a in result.get("denied_actions") or [] if isinstance(a, dict)] if result else []
    if any(a.get("action") == "command" for a in refused) and any(commands):
        meta["last_command"] = [c for c in commands if c][-1]
    # a command that couldn't start in the OS sandbox fails inside its own step's output
    if any(re.match(r"\s*(Command exited with code [1-9]\d*\.\s*)?(Command output:\s*)?"
                    r"(bwrap|sandbox-exec):", str(((e.get("step_update") or {}).get("tool_info")
                                                   or {}).get("output") or ""))
           for e in events if (e.get("step_update") or {}).get("tool_name") == "run_command"):
        meta["sandbox_failed"] = True
    head = "\n".join(x for x in [rest] + errors if x)
    meta["diagnostics"] = "\n".join(x for x in [partial, head, meta.pop("error_details", "")] if x)
    return text + ("\n" + head if head else ""), meta


def agy_result(found):
    text = found.get("response") or ""
    u = found.get("usage") or {}
    meta = {"session": found.get("conversation_id"), "is_error": found.get("status") != "SUCCESS",
            # agy's input_tokens excludes cache reads; "in" counts both, as for claude
            "tokens": {"in": (u.get("input_tokens") or 0) + (u.get("cache_read_tokens") or 0),
                       "cached": u.get("cache_read_tokens") or 0,
                       "out": (u.get("output_tokens") or 0) + (u.get("thinking_tokens") or 0)},
            "turns": found.get("num_turns"), "response": str(text)}
    denied = [a.get("display_name") or a.get("action") or "?" if isinstance(a, dict) else str(a)
              for a in found.get("denied_actions") or []]
    if denied:  # headless agy ends the session on a refused tool and still reports SUCCESS
        meta["denied"] = denied
    if meta["is_error"]:  # keep the error details (a limit message, say) for classifying
        details = json.dumps({k: v for k, v in found.items() if k not in ("response", "usage")})
        meta["error_details"] = details
        text = (str(text) + "\n" if text else "") + details
    return str(text), meta


def unwrap_output(output):
    """(text, meta) for CLIs that print JSON: one result object (claude, agy with
    --output-format json) or an event stream (agy with stream-json); (output, {}) otherwise."""
    events, other = stream_events(output)
    if events is not None:
        return unwrap_stream(events, other)
    stripped = output.strip()
    found, rest = None, stripped
    if stripped.startswith("{"):
        try:
            found, rest = json.loads(stripped), ""
        except ValueError:
            found = None
    if found is None:
        lines = stripped.splitlines()
        for i in range(len(lines) - 1, max(-1, len(lines) - 6), -1):
            line = lines[i].strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    found, rest = json.loads(line), "\n".join(lines[:i] + lines[i + 1:])
                    break
                except ValueError:
                    continue
    if not isinstance(found, dict):
        return output, {}
    if found.get("type") == "result" and "result" in found:  # claude
        text, err = found.get("result") or "", bool(found.get("is_error"))
        u = found.get("usage") or {}
        tokens = {"in": (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
                  + (u.get("cache_read_input_tokens") or 0),
                  "cached": u.get("cache_read_input_tokens") or 0, "out": u.get("output_tokens") or 0}
        meta = {"session": found.get("session_id"), "tokens": tokens, "is_error": err,
                "cost": found.get("total_cost_usd"), "turns": found.get("num_turns"),
                "response": str(text), "error_details": str(text) if err else ""}
    elif "response" in found and "conversation_id" in found:  # agy
        text, meta = agy_result(found)
    else:
        return output, {}
    meta["diagnostics"] = "\n".join(x for x in [rest.strip(), meta.pop("error_details", "")] if x)
    return str(text) + ("\n" + rest.strip() if rest.strip() else ""), meta


QUOTA_LINE = re.compile(r"^(.*?\S)\s+(\d{1,3})%", re.M)


def quota_snapshot(proj, agent_name):
    """{label: percent} from the agent's usage_cmd (e.g. `agy usage`), or None."""
    cmd = proj.cfg["agents"][agent_name].get("usage_cmd")
    if not cmd:
        return None
    try:
        r = subprocess.run(cmd, cwd=proj.root, capture_output=True, text=True, timeout=30,
                           env=child_env(proj, proj.cfg["agents"][agent_name].get("env"),
                                         agent=agent_name))
    except (OSError, subprocess.TimeoutExpired):
        return None
    got = {re.sub(r"\s+", " ", m.group(1)).strip(): int(m.group(2))
           for m in QUOTA_LINE.finditer(r.stdout or "")}
    return got or None


IDLE_MARK = "[orchestrator] IDLE"
DENIED_MARK = "[orchestrator] REFUSED"


def denied_text(meta):
    """What a headless agent was refused, from its result: the tools, and the last terminal
    command it ran (most likely the refused one)."""
    what = ", ".join(dict.fromkeys(meta.get("denied") or []))
    cmd = meta.get("last_command")
    return f"{what} refused" + (f"; last command: `{cmd}`" if cmd else "")


def diagnostics(output, meta):
    """What the CLI said besides the agent's answer (stderr, error events and details), for
    classifying a failure: an answer that discusses 401s, quotas or sandboxes is not itself a
    failure. Plain-text CLIs give no way to tell the two apart: all their output counts."""
    if meta and "diagnostics" in meta:
        return meta["diagnostics"] + "".join(
            "\n" + m for m in (TIMEOUT_MARK, IDLE_MARK) if m in output)
    return output


def was_refused(output):
    """A headless agent stopped because a tool or command it tried isn't allowed."""
    return "cannot prompt for" in output or DENIED_MARK in output


def last_activity(logfile):
    """A short description of the agent's last output line, for the IDLE diagnostic."""
    with open(logfile, "rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 8192))
        lines = [l for l in f.read().decode("utf-8", "replace").splitlines() if l.strip()]
    if not lines or lines[-1] == "--- OUTPUT ---":
        return "nothing since it started"
    last = lines[-1].strip()
    try:
        ev = json.loads(last)
    except ValueError:
        return last[:200]
    step = ev.get("step_update") if isinstance(ev, dict) else None
    if not step:
        return f"{ev.get('event', 'event') if isinstance(ev, dict) else 'event'} event"
    what = step.get("tool_name") or step.get("step_type") or "step"
    return f"step {step.get('step_index')}: {what} ({str(step.get('state', '')).lower()})"


def exec_agent(proj, agent_name, base, cmd, prompt, use_stdin, logfile, cwd, while_waiting=None):
    """Run an agent CLI with the timeout and idle watchdog, logging to logfile as it goes.
    Returns (raw output, exit code, start time); while_waiting runs at every poll."""
    spec = proj.cfg["agents"][agent_name]
    timeout = proj.cfg["agent_timeout_minutes"] * 60
    idle = (proj.cfg.get("agent_idle_minutes") or 0) * 60 if spec.get("progress_output") else 0
    poll = float(proj.cfg.get("agent_poll_seconds", 30))
    # The log is written while the agent runs, so `tail -f` shows live progress.
    logfile.write_text(f"$ {' '.join(base)}\n\n--- PROMPT ---\n{prompt}\n\n--- OUTPUT ---\n")
    started, code, proc = now(), None, None
    size, quiet_since = logfile.stat().st_size, now()
    with open(logfile, "a", buffering=1) as lf:
        try:
            proc = subprocess.Popen(
                cmd, cwd=cwd, stdin=subprocess.PIPE if use_stdin else subprocess.DEVNULL,
                stdout=lf, stderr=subprocess.STDOUT, text=True,
                env=child_env(proj, spec.get("env"), agent=agent_name),
                start_new_session=True)  # own process group, so a timeout kills its children too
            if use_stdin:
                proc.stdin.write(prompt)
                proc.stdin.close()
            while code is None:
                left = timeout - (now() - started)
                if left <= 0:
                    kill_group(proc)
                    lf.write(f"\n{TIMEOUT_MARK}\n")
                    code = -9
                    break
                if idle and now() - quiet_since >= idle:
                    kill_group(proc)
                    lf.flush()
                    lf.write(f"\n{IDLE_MARK}: no output for {int(now() - quiet_since) // 60} min "
                             f"({int(now() - started) // 60} min into the call); "
                             f"last: {last_activity(logfile)}\n")
                    code = -9
                    break
                try:
                    wait = min(poll, left, idle - (now() - quiet_since)) if idle else min(poll, left)
                    code = proc.wait(timeout=max(0.05, wait))
                except subprocess.TimeoutExpired:
                    if while_waiting:
                        while_waiting()
                    grown = logfile.stat().st_size
                    if grown != size:
                        size, quiet_since = grown, now()
        except FileNotFoundError:
            lf.write(f"[orchestrator] command not found: {cmd[0]}\n")
            code = 127
        except BaseException:
            # Ctrl-C / SIGTERM: the agent is in its own session, so stop it explicitly.
            if proc is not None and proc.poll() is None:
                kill_group(proc)
            raise
        lf.write(f"\n[orchestrator] exit={code} after {int(now() - started)}s\n")
    output = logfile.read_text().split("--- OUTPUT ---\n", 1)[1]
    return output.rsplit("\n[orchestrator] exit=", 1)[0], code, started


def run_agent(proj, agent_name, prompt, label, role="builder"):
    spec = proj.cfg["agents"][agent_name]
    base = with_read_dirs(proj, agent_name, agent_cmd(proj, agent_name, role, label))
    session = (proj.state.get("sessions") or {}).get(agent_name)
    resumed = bool(role == "builder" and label == "fix" and proj.cfg.get("resume_builder_session")
                   and spec.get("resume_args") and session)
    if resumed:
        base = base + [a.replace("{session}", session) for a in spec["resume_args"]]
    prompt = prompt.replace(TERMINAL_SLOT, terminal_text(proj, agent_name, role))
    settings = allow_settings(review_allowed(proj))
    cmd = [c.replace("{review_settings}", settings).replace("{prompt}", prompt) for c in base]
    use_stdin = not any("{prompt}" in c for c in base)
    ensure_claude_settings(proj)
    proj.logs.mkdir(parents=True, exist_ok=True)
    logfile = proj.logs / f"r{proj.state['round']:02d}-{label}-{agent_name}-{dt.datetime.now():%Y%m%d-%H%M%S-%f}.log"
    log(f"running {agent_name} for {label}{' (resuming its session)' if resumed else ''} "
        f"(log: {proj.rel(logfile)})")
    quota_before = quota_snapshot(proj, agent_name)
    output, code, started = exec_agent(proj, agent_name, base, cmd, prompt, use_stdin, logfile,
                                       proj.root, lambda: housekeeping(proj))
    output, meta = unwrap_output(output)
    if meta:
        with open(logfile, "a") as lf:  # the JSON is one long line; keep the log readable
            lf.write(f"\n--- RESULT (from the JSON output) ---\n{output}\n")
        if meta.get("is_error") and code == 0:
            code = 1
    kind = classify_failure(proj, diagnostics(output, meta), code)
    if meta.get("denied"):  # headless agy stopped at a refused tool: a failure, whatever it says
        output += f"\n{DENIED_MARK}: {denied_text(meta)}\n"
        code, kind = code or 1, kind if kind in ("limit", "auth") else "error"
    record_usage(proj, agent_name, role, label, started, code, kind, meta, quota_before)
    if role == "builder":
        sessions = proj.state.setdefault("sessions", {})
        if kind is None and meta.get("session"):
            sessions[agent_name] = meta["session"]
        elif resumed and kind == "error":
            sessions.pop(agent_name, None)  # a broken session: the retry starts fresh
    return output, code, kind


def record_usage(proj, agent, role, label, started, code, kind, meta, quota_before):
    entry = {"t": started, "round": proj.state["round"], "agent": agent, "role": role,
             "label": label, "secs": int(now() - started), "exit": code, "kind": kind}
    for k in ("tokens", "cost", "turns"):
        if meta.get(k) is not None:
            entry[k] = meta[k]
    if quota_before:
        after = quota_snapshot(proj, agent)
        if after:
            entry["quota"] = {k: [quota_before[k], after[k]] for k in quota_before if k in after}
    usage = proj.state.setdefault("usage", [])
    usage.append(entry)
    del usage[:-400]


def usage_summary(proj, since=None):
    usage = [u for u in proj.state.get("usage") or [] if since is None or u["t"] >= since]
    if not usage:
        return ""
    per = {}
    for u in usage:
        a = per.setdefault(u["agent"], {"calls": 0, "secs": 0, "in": 0, "out": 0, "cached": 0,
                                        "cost": 0.0, "limits": 0, "quota": {}, "tok": False})
        a["calls"] += 1
        a["secs"] += u.get("secs") or 0
        a["limits"] += u.get("kind") == "limit"
        if u.get("tokens"):
            a["tok"] = True
            for k in ("in", "out", "cached"):
                a[k] += u["tokens"].get(k) or 0
        a["cost"] += u.get("cost") or 0
        for label, (before, after) in (u.get("quota") or {}).items():
            if after <= before:  # a reset in between would read as negative use
                a["quota"][label] = a["quota"].get(label, 0) + before - after
    lines = ["Usage this run (per agent):"]
    for agent, a in per.items():
        bits = [f"{a['calls']} call(s)", f"{a['secs'] // 60} min"]
        if a["tok"]:
            bits.append(f"{a['in'] / 1e6:.2f}M tokens in ({a['cached'] / 1e6:.2f}M cached), "
                        f"{a['out'] / 1e3:.0f}k out")
        if a["cost"]:
            bits.append(f"~${a['cost']:.2f} at API list price")
        if a["limits"]:
            bits.append(f"{a['limits']} limit hit(s)")
        lines.append(f"  {agent}: " + ", ".join(bits))
        for label, used in a["quota"].items():
            name = re.sub(r"\s*remaining\s*:?\s*$", "", label, flags=re.I).rstrip(" :")
            lines.append(f"      quota used: {name}: {used} percentage points")
    lines.append("By pass:")
    for u in usage[-30:]:
        tok = u.get("tokens")
        lines.append(f"  r{u['round']} {u['label']:<9} {u['agent']:<11} {u['secs'] // 60:>3} min"
                     + (f"  {tok['in'] / 1e3:.0f}k in / {tok['out'] / 1e3:.0f}k out" if tok else "")
                     + (f"  [{u['kind']}]" if u.get("kind") else ""))
    return "\n".join(lines)


def kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=10)
    except (ProcessLookupError, PermissionError):
        pass
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()


def agent_installed(proj, agent):
    cmd = proj.cfg["agents"].get(agent, {}).get("cmd") or []
    return bool(cmd) and shutil.which(cmd[0]) is not None


def fallback_chain(proj, agent, role):
    other = proj.cfg["roles"]["reviewer" if role == "builder" else "builder"]
    fb = proj.cfg.get("fallbacks") or {}
    chain = [other if a == "@other" else a for a in (fb[agent] if agent in fb else ["@other"])]
    return [a for a in dict.fromkeys(chain)
            if a != agent and a in proj.cfg["agents"] and agent_installed(proj, a)]


def pick_agent(proj, role, skip=()):
    primary = proj.cfg["roles"][role]
    lim = proj.state.setdefault("limited_until", {})
    if lim.get(primary, 0) <= now():
        return primary
    if proj.cfg.get("fallback_on_limit"):
        for a in fallback_chain(proj, primary, role):
            if a not in skip and lim.get(a, 0) <= now():
                log(f"{primary} is rate-limited; using {a} as {role}")
                return a
    return None


QUOTE_NOTE = ("NOTE: your previous attempt at this task ended because a terminal command was "
              "refused: one not on the allowed list, one chained to another (&&, ;, a pipe), or "
              "one with a path with unquoted glob characters ([ ] * ?). Run one allowed command "
              "at a time. "
              "Put any such path or argument in single quotes, e.g. "
              "`git diff main...HEAD -- 'src/app/[id]/page.tsx'`.\n\n")


TIMEOUT_MARK = "[orchestrator] TIMEOUT"
TIMEOUT_NOTE = ("NOTE: your previous attempt at this task was stopped because it ran out of time, "
                "most likely while waiting on long commands such as the full test suite. Run only "
                "the tests and checks relevant to what you change; the orchestrator runs the full "
                "verification itself when you finish. Report before you run out of time.\n\n")
IDLE_NOTE = ("NOTE: your previous attempt at this task was stopped because it showed no activity "
             "(no steps or tool calls) for {minutes} minutes, most likely while waiting on "
             "subagents or background tasks that never finished. Work already on disk is kept: "
             "check orchestrator/STATUS.md and git status, then carry on from there. Do the work "
             "yourself, step by step, rather than waiting on background work; run commands in the "
             "foreground with a time limit; keep STATUS.md updated as each task finishes; and "
             "keep going until you can report.\n\n")


def call_role(proj, role, prompt, label, report_path):
    """Run the agent for a role, handling limits, auth failures and retries.
    Returns (report_dict_or_None, output)."""
    failures = 0
    override = None  # set when the usual agent keeps failing a review
    notes = {}  # agent -> notes prepended to its later attempts (QUOTE_NOTE, TIMEOUT_NOTE)
    dropped = set()  # stand-ins that failed this call repeatedly
    primary = proj.cfg["roles"][role]
    lim = proj.state.setdefault("limited_until", {})
    while True:
        agent = pick_agent(proj, role, dropped)
        if override and lim.get(override, 0) <= now():
            agent = override
        if agent is None:
            waiting = [primary] + (fallback_chain(proj, primary, role)
                                   if proj.cfg.get("fallback_on_limit") else [])
            future = [lim[a] for a in waiting if a not in dropped and lim.get(a, 0) > now()]
            if not future:  # only an expired or dropped agent left: try again at once
                continue
            until = min(future)
            proj.state["status"] = "paused_limit"
            proj.save()
            log(f"all usable agents limited; sleeping until {ts(until)}")
            sleep_until(proj, until, "limit")
            continue
        if report_path.exists():
            report_path.unlink()
        proj.state["status"] = "running"
        proj.save()
        sent = "".join(notes.get(agent, [])) + prompt
        output, code, kind = run_agent(proj, agent, sent, label, role)
        if kind == "limit":
            retry = limit_reset_time(output) or now() + proj.cfg["limit_retry_minutes"] * 60
            first = proj.state["limited_until"].get(agent, 0) <= now() - 1
            proj.state["limited_until"][agent] = retry
            stand_in = pick_agent(proj, role, dropped | {agent})
            proj.event(f"{agent} hit a usage limit during {label}; retry after {ts(retry)}")
            if first:
                notify(proj, f"{agent} hit a usage limit",
                       f"{agent} reported a usage/rate limit during {label} (round "
                       f"{proj.state['round']}). Will retry at {ts(retry)}, then every "
                       f"{proj.cfg['limit_retry_minutes']} min. "
                       + (f"Meanwhile {stand_in} takes over as {role}." if stand_in else
                          "No other agent is available, so the run pauses until then.")
                       + f"\n\nLast output:\n{output[-1500:]}")
            continue
        if kind == "auth":
            proj.state["status"] = "paused_auth"
            proj.event(f"{agent} authentication failure during {label}")
            notify(proj, f"{agent} needs you to log in again",
                   f"{agent} failed with what looks like an auth error during {label}.\n"
                   f"Re-authenticate it (e.g. run `{proj.cfg['agents'][agent]['cmd'][0]}` "
                   f"interactively); the orchestrator retries every "
                   f"{proj.cfg['auth_retry_minutes']} min.\n\nLast output:\n{output[-1500:]}")
            sleep_until(proj, now() + proj.cfg["auth_retry_minutes"] * 60, "auth")
            continue
        report = None
        if report_path.exists():
            try:
                report = loads_lenient(report_path.read_text())
            except json.JSONDecodeError:
                report = None
        if report is None:
            report = extract_json(output)
            if report is not None:
                report_path.write_text(json.dumps(report, indent=2))
        if kind is None and report is not None:
            return report, output
        failures += 1
        timed_out = code == -9 and TIMEOUT_MARK in output
        went_idle = code == -9 and IDLE_MARK in output
        if was_refused(output):
            why = "it tried a command it isn't allowed to run headless"
            refused = re.search(re.escape(DENIED_MARK) + r": (.*)", output)
            if refused:
                why += f" ({refused.group(1)})"
        elif timed_out:
            why = f"timed out after {proj.cfg['agent_timeout_minutes']} min"
        elif went_idle:
            why = f"no activity for {proj.cfg['agent_idle_minutes']} min"
        else:
            why = f"exit {code}" if kind == "error" else "no report produced"
        proj.event(f"{agent} {label} failed ({why}), attempt {failures}")
        if timed_out and TIMEOUT_NOTE not in notes.get(agent, []):
            notes.setdefault(agent, []).append(TIMEOUT_NOTE)
        idle_note = IDLE_NOTE.format(minutes=proj.cfg.get("agent_idle_minutes"))
        if went_idle and idle_note not in notes.get(agent, []):
            notes.setdefault(agent, []).append(idle_note)
        if role == "reviewer" and was_refused(output) and not any(
                QUOTE_NOTE in n for n in notes.get(agent, [])):
            # Usually an allowed command refused for unquoted glob characters in a path:
            # retry once with a reminder before counting towards a handover.
            said = re.search(re.escape(DENIED_MARK) + r": (.*)", output)
            notes.setdefault(agent, []).append(
                QUOTE_NOTE + (f"(What was refused: {said.group(1)}.)\n\n" if said else ""))
            proj.event(f"retrying {agent} {label} once with a note on refused commands")
            continue
        if failures >= proj.cfg["max_agent_failures"]:
            if agent not in (primary, override) and not (role == "builder" and kind is None):
                dropped.add(agent)
                failures = 0
                proj.event(f"stand-in {agent} failed {label} repeatedly; trying the next agent")
                continue
            choices = [a for a in fallback_chain(proj, agent, role) if a not in dropped]
            free = [a for a in choices if lim.get(a, 0) <= now()]
            other = (free or choices or [None])[0]
            if role == "reviewer" and other and override is None:
                override, failures = other, 0
                proj.event(f"{agent} failed the review repeatedly; asking {other} to review instead")
                notify(proj, f"{agent} could not review; {other} is reviewing instead",
                       f"{agent} failed the review {proj.cfg['max_agent_failures']} times ({why}). "
                       f"See {STATE_DIR}/logs/.\n\nLast output:\n{output[-1500:]}")
                continue
            if role == "builder" and kind is None:
                # Work may well have happened even without a report; carry on.
                return {"summary": "(agent produced no report)", "questions": []}, output
            return None, output


# ---------------------------------------------------------------- verify / git

def is_auto(proj):
    return proj.cfg.get("verify_cmd") == "auto"


def verify_cmd(proj):
    return proj.state.get("verify_cmd") if is_auto(proj) else proj.cfg.get("verify_cmd")


def verify_desc(proj):
    cmd = verify_cmd(proj)
    if not is_auto(proj):
        return f"`{cmd}` (set in {ORCH_DIR}/config.json)" if cmd else "none configured"
    if not cmd:
        return "auto: none proposed yet"
    return f"`{cmd}` (auto: {'accepted by reviewer, frozen' if proj.state.get('verify_frozen') else 'proposed, not yet accepted'})"


# Test-count lines from common runners. If any are present and they add up to zero,
# the run tested nothing, so it must not count as a pass.
TEST_COUNT_PATTERNS = [
    r"\bRan (\d+) tests?\b",            # python unittest
    r"\bcollected (\d+) items?\b",      # pytest
    r"\brunning (\d+) tests?\b",        # cargo
    r"\bTests:.*?(\d+) total\b",        # jest / vitest
    r"^# tests (\d+)",                  # TAP / node --test
    r"^\S* ?tests (\d+)$",              # node --test (spec reporter)
]


def count_tests(output):
    found, total = False, 0
    for pat in TEST_COUNT_PATTERNS:
        for m in re.finditer(pat, output, re.M):
            found, total = True, total + int(m.group(1))
    for _ in re.finditer(r"^ok\s+\S+", output, re.M):  # go test packages that ran
        found, total = True, total + 1
    if "[no test files]" in output:
        found = True
    return total if found else None


def run_shell(proj, cmd, minutes=None, what="verify"):
    """(output, exit code) of a shell command in the project; -9 on timeout."""
    try:
        r = subprocess.run(cmd, shell=True, cwd=proj.root, capture_output=True, text=True,
                           errors="replace", env=child_env(proj),
                           timeout=(minutes or proj.cfg["verify_timeout_minutes"]) * 60)
        return (r.stdout or "") + (r.stderr or ""), r.returncode
    except subprocess.TimeoutExpired:
        return f"[orchestrator] {what} TIMEOUT", -9


def run_gate(proj):
    """The code-standards gate on its own: (text for the verify file, exit code)."""
    gate = standards_cmd(proj)
    log(f"verify: {gate}")
    sout, scode = run_shell(proj, gate, what="standards")
    verdict = "" if scode == 0 else (f"[orchestrator] FAIL: {CS_PACKAGE} gate failed; "
                                     "the tests passed but the code standards did not.\n")
    shown = checks.condense_output(sout[-2_000_000:])[0]
    return f"\n\n$ {gate}\nexit={scode}\n{verdict}\n{shown[-50000:]}", scode


def gate_needed(proj, cmd):
    return standards_enforced(proj) and not invokes_standards(cmd)


def run_verify(proj):
    s = proj.state
    cmd = verify_cmd(proj)
    path = proj.out / f"verify-r{s['round']:02d}.txt"
    s["verify_failures"], s["verify_tests_exit"] = [], None
    if not cmd:
        path.write_text(f"(no verify command: {verify_desc(proj)})\n")
        return None, path
    log(f"verify: {cmd}")
    started = s["verify_started"] = now()
    out, code = run_shell(proj, cmd)
    note = ""
    if code == 0 and proj.cfg.get("fail_on_zero_tests") and count_tests(out) == 0:
        code = 99
        note = ("[orchestrator] FAIL: the command exited 0 but ran zero tests, "
                "so nothing was verified.\n")
    s["verify_tests_exit"] = code
    listed = ""
    if code not in (0, 99, -9):
        found, source = checks.collect_failures(
            proj.root, out, started,
            proj.cfg.get("test_reports") if proj.cfg.get("test_reports") != "auto" else None)
        s["verify_failures"] = found[:50]
        if found:
            listed = (f"[orchestrator] FAILED TESTS ({len(found)}, from the {source}; the full "
                      f"output follows):\n{checks.failure_list(found)}\n\n")
    tail = out[-2_000_000:]  # only the tail is kept anyway
    shown, removed = checks.condense_output(tail)
    passed_lines = 0
    if code != 0:  # the builder reads this to fix it: passed tests are noise
        shown, passed_lines = checks.collapse_passing(shown)
    if removed or passed_lines:
        note += (f"[orchestrator] condensed: {removed} repeated line(s) of log noise and "
                 f"{passed_lines} passed-test line(s) collapsed; everything needed to fix "
                 "a failure is below\n")
    if len(tail) - len(shown) >= max(5000, len(tail) // 10):
        # a raw copy for people debugging the orchestrator, kept out of the agents' way
        proj.logs.mkdir(parents=True, exist_ok=True)
        (proj.logs / f"{path.stem}-raw.txt").write_text(f"$ {cmd}\nexit={code}\n\n{out}")
    text = f"$ {cmd}\nexit={code}\n{note}{listed}\n{shown[-50000:]}"
    if code == 0 and gate_needed(proj, cmd):
        # zero-test detection above only ever sees the test command's own output
        gate_text, scode = run_gate(proj)
        text += gate_text
        if scode != 0:
            code = scode
    path.write_text(text)
    elapsed, known = now() - started, last_verify_secs(proj)
    # a full pass sets the time; a failure (often early: a type error after 5 s) may only
    # raise it, and a timeout says nothing about how long verify normally takes
    if code == 0 or (code != -9 and (known is None or elapsed > known)):
        save_verify_secs(proj, elapsed)
    return code == 0, path


def verify_time_path(proj):
    return proj.sd / "verify-time.json"


def save_verify_secs(proj, secs):
    path = verify_time_path(proj)
    try:
        proj.sd.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"secs": round(secs), "cmd": verify_cmd(proj)}))
        tmp.replace(path)
    except OSError:
        pass


def last_verify_secs(proj):
    """How long the current verify command took last time, in this run or an earlier one."""
    try:
        d = json.loads(verify_time_path(proj).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or d.get("cmd") != verify_cmd(proj):
        return None
    secs = d.get("secs")
    return secs if isinstance(secs, (int, float)) and not isinstance(secs, bool) else None


def review_first(proj):
    """Review a build before verifying it? Worth it when verify is slow: findings are then
    fixed before verify, and a clean review plus a passing verify ends the run."""
    if review_first_blocked(proj):
        return False
    setting = tristate(proj.cfg.get("review_before_verify", "auto"))
    if setting == "auto":
        secs = last_verify_secs(proj)
        return secs is not None and secs >= review_first_minutes(proj) * 60
    return setting


def review_first_blocked(proj):
    if not verify_cmd(proj):
        return "no verify command"
    if is_auto(proj) and not proj.state.get("verify_frozen"):
        # the reviewer has to judge a builder-chosen command by its output
        return "the verify command isn't accepted yet"
    return None


def review_first_minutes(proj):
    raw = proj.cfg.get("review_before_verify_minutes")
    try:
        return 5.0 if raw is None else float(raw)
    except (TypeError, ValueError):
        return 5.0


def review_first_desc(proj):
    setting = tristate(proj.cfg.get("review_before_verify", "auto"))
    blocked = review_first_blocked(proj)
    if setting is False or blocked:
        return "off" + (f" ({blocked})" if blocked and setting is not False else "")
    if setting is True:
        return "on"
    secs = last_verify_secs(proj)
    seen = (f"verify last took {secs / 60:.1f} min" if secs is not None
            else "verify not timed yet")
    return (f"{'on' if review_first(proj) else 'off'} (auto: {seen}; "
            f"threshold {review_first_minutes(proj):g} min)")


def flaky_key(f):
    return f"{f.get('file') or ''} > {f['test']}" + (f" [{f['project']}]" if f.get("project") else "")


def rerun_failed(proj, path):
    """Rerun just the failed tests once. True when they all pass, i.e. they were flaky, and
    the round can pass without an LLM fix (the rest of verify is rerun when needed)."""
    s, cfg = proj.state, proj.cfg
    mode = cfg.get("rerun_failed_cmd", "auto")
    fails = s.get("verify_failures") or []
    if not mode or not fails or s.get("verify_tests_exit") in (0, 99, -9, None):
        return False
    if len(fails) > int(cfg.get("rerun_max_failures") or 0):
        return False
    if mode == "auto":
        cmds = checks.rerun_commands(fails, proj.root)
        if cmds is None:  # e.g. failures came from a JUnit report: target from the text
            text_fails = checks.parse_text(path.read_text(errors="replace"))
            cmds = checks.rerun_commands(text_fails, proj.root) if text_fails else None
        if not cmds:
            return False
    else:
        cmds = [mode]
    report, ok = [], True
    for c in cmds:
        log(f"verify: rerunning the failed tests: {c}")
        out, code = run_shell(proj, c, what="rerun")
        good = code == 0 and checks.failed_count(out) == 0 and (
            checks.passed_count(out) > 0 or mode != "auto")
        report.append(f"$ {c}\nexit={code}\n{out[-6000:]}")
        ok = ok and good
        if not ok:
            break
    with open(path, "a") as f:
        f.write("\n\n[orchestrator] RERUN of just the failed tests:\n" + "\n\n".join(report) + "\n")
    names = [flaky_key(f) for f in fails]
    if not ok:
        proj.event(f"verify: the {len(fails)} failed test(s) failed again when rerun; not flaky")
        return False
    cmd = verify_cmd(proj)
    failed_runners = {f["runner"] for f in fails}
    last = checks.last_step_runners(cmd, proj.root)
    covered = last is not None and all(
        r in last or (r == "vitest/jest" and last & {"vitest", "jest"}) for r in failed_runners)
    if covered:
        # every failure came from the last step, so the earlier steps had passed
        passed = True
        if gate_needed(proj, cmd):
            gate_text, scode = run_gate(proj)
            with open(path, "a") as f:
                f.write(gate_text)
            passed = scode == 0
    else:
        proj.event("verify: the failed tests passed when rerun alone; running the full "
                   "verify again, since steps after the failure never ran")
        first = path.with_name(path.stem + "-first-attempt.txt")
        shutil.copy(path, first)
        passed, _ = run_verify(proj)
        if passed:
            with open(path, "a") as f:
                f.write(f"\n[orchestrator] the first attempt failed: see {first.name}\n")
    if passed:
        flaky = s.setdefault("flaky", {})
        for n in names:
            flaky[n] = flaky.get(n, 0) + 1
        s["flaky_round"] = {"round": s["round"], "tests": names}
        text = path.read_text(errors="replace")
        path.write_text("[orchestrator] RESULT: PASS. The failed test(s) listed below passed when "
                        "rerun alone, so they are treated as flaky: "
                        + "; ".join(names[:10]) + "\n\n" + text)
        proj.event(f"verify: PASS after rerun; flaky: {'; '.join(names[:5])}")
    return passed


def try_autofix(proj):
    """Run autofix_cmd after a failed verify; True if it changed anything (then verify again)."""
    cmd = proj.cfg.get("autofix_cmd")
    if not cmd:
        return False
    before = tree_fingerprint(proj)
    log(f"verify failed; running autofix: {cmd}")
    out, code = run_shell(proj, cmd, minutes=proj.cfg.get("check_timeout_minutes"), what="autofix")
    if tree_fingerprint(proj) == before:
        proj.event(f"autofix (`{cmd}`) changed nothing" + (f" (exit {code})" if code else ""))
        return False
    git_commit(proj, f"orchestrator: round {proj.state['round']} autofix")
    proj.event(f"autofix (`{cmd}`) changed files; verifying again")
    return True


def recover_verify(proj, path):
    """After a failed verify, the cheap, deterministic remedies before an LLM fix pass.
    Returns (passed, path)."""
    if rerun_failed(proj, path):
        return True, path
    if try_autofix(proj):
        first = path.with_name(path.stem + "-before-autofix.txt")
        shutil.copy(path, first)
        passed, path = run_verify(proj)
        if passed is False:
            passed = rerun_failed(proj, path)
        return passed, path
    return False, path


def git_commit(proj, message):
    if not proj.cfg.get("git_commit") or not in_git_repo(proj.root):
        return
    subprocess.run(["git", "add", "-A", "--", "."], cwd=proj.root, capture_output=True)
    r = subprocess.run(["git", "commit", "-q", "-m", message, "--no-verify"],
                       cwd=proj.root, capture_output=True, text=True)
    if r.returncode == 0:
        log(f"committed: {message}")


# ---------------------------------------------------------------- phases

def fingerprint(findings):
    keys = sorted(re.sub(r"\W+", " ", (f.get("title") or "").lower()).strip() for f in findings)
    return hashlib.sha1("\n".join(keys).encode()).hexdigest()


def answered_unapplied(proj):
    return [q for q in load_questions(proj) if q["status"] == "answered"]


def mark_applied(proj, ids):
    qs = load_questions(proj)
    for q in qs:
        if q["id"] in ids:
            q["status"] = "applied"
    write_questions(proj, qs)


def answers_block(qs):
    if not qs:
        return "(none)"
    return "\n\n".join(f"Q{q['id']}: {q['question']}\nANSWER: {q['answer']}" for q in qs)


def verify_block(proj, role):
    cmd, frozen = verify_cmd(proj), proj.state.get("verify_frozen")
    if role == "builder":
        if is_auto(proj) and not frozen:
            if cmd and proj.state.get("verify_passed") is False:
                cur = (f"\nCurrently proposed: `{cmd}`. It FAILED last round (see the verify "
                       "output): keep it if the failures are in the code, or propose a "
                       "corrected command if the command itself is wrong.")
            else:
                cur = (f"\nCurrently proposed: `{cmd}`. Keep it unless the review says it is "
                       "inadequate.") if cmd else ""
            return ("VERIFY COMMAND: the orchestrator decides pass/fail by running ONE shell "
                    "command that you choose. Set up the tests/checks so that a single "
                    "non-interactive command, run from the repo root, exits 0 only when every "
                    "verification criterion in orchestrator/SPEC.md passes (e.g. `python3 -m unittest "
                    "discover`, `npm test && npx tsc --noEmit`). It must really run the tests: "
                    "no `true`, no skipping, no watch mode, under "
                    f"{proj.cfg['verify_timeout_minutes']} minutes. Put it in your JSON report as "
                    f'an extra field "verify_cmd".{cur}')
        if cmd:
            return (f"VERIFY COMMAND: the orchestrator decides pass/fail by running `{cmd}` from "
                    "the repo root. Make sure your tests are picked up by exactly this command. "
                    "It is fixed; don't propose a different one. You don't need to run it "
                    "yourself; run the relevant subset instead.")
        return ""
    if is_auto(proj) and not frozen:
        shown = f"`{cmd}`" if cmd else "NOTHING (the builder did not propose one)"
        return ("VERIFY COMMAND CHECK: the builder chose " + shown + " as the command that "
                "decides pass/fail. Check that it really runs tests covering orchestrator/SPEC.md's "
                "verification criteria (not trivial, nothing important skipped, actually "
                "discovers the test files). Add a field \"verify_cmd_ok\": true or false to "
                "your JSON report. If false, also add a non-ambiguous finding titled "
                "\"Verify command inadequate\" that says what the command should run.")
    return ""


INADEQUATE = "Verify command inadequate"


def verify_input(proj, path):
    """The fix prompt's line about last round's verify output. When it passed there is
    nothing in it to fix, so the builder is told not to spend context reading it."""
    passed = proj.state.get("verify_passed")
    if proj.state.get("unverified"):
        return ("Verification output: none yet. The last build was reviewed before being "
                "verified; the orchestrator verifies once a review is clean.")
    if not path.exists() or passed is None:
        return "Verification output: none (no verify command ran last round)."
    if passed is False:
        return (f"`{proj.rel(path)}`: output of the project's verification command from the "
                "previous round. It FAILED; the failures are listed below when they could be "
                "parsed, so read the file only for detail you need.")
    return (f"`{proj.rel(path)}`: verification PASSED last round, so there is nothing in its "
            "output to fix. Don't read it unless a finding refers to it.")


def config_bytes(proj):
    path = proj.dir / "config.json"
    return path.read_bytes() if path.exists() else None


def guard_config(proj, before, label):
    """orchestrator/config.json holds the settings that keep agents in check (scrub_env,
    block_git_push, agent commands), and the reviewer's diff leaves orchestrator/ out. So a
    builder's edit to it is put back, and you're told. (Claude is also denied the edit.)"""
    path = proj.dir / "config.json"
    if config_bytes(proj) == before:
        return
    if before is None:
        path.unlink()
    else:
        path.write_bytes(before)
    msg = (f"the builder changed orchestrator/config.json during {label}; the change was "
           "undone. Agents must not edit the orchestrator's settings; check its log if this "
           "is unexpected")
    proj.event(msg)
    notify(proj, "builder edited orchestrator/config.json", msg + ".")


def phase_build(proj, kind):
    r = proj.state["round"]
    report_path = proj.out / f"{kind}-r{r:02d}.json"
    answered = answered_unapplied(proj)
    prev_review = proj.out / f"review-r{r - 1:02d}.json"
    prev_verify = proj.out / f"verify-r{r - 1:02d}.txt"
    last = proj.state.get("last_review")
    if prev_review.exists() and kind == "fix" and not previous_findings(proj, r - 1):
        review_ref = f"{proj.rel(prev_review)} (clean: no actionable findings, so don't read it)"
    elif prev_review.exists():
        review_ref = proj.rel(prev_review)
    elif kind == "fix" and proj.state.get("verify_passed") is False:
        older = proj.out / f"review-r{last['round']:02d}.json" if last else None
        review_ref = ("(none: verification failed last round, so there was no review; fix the "
                      "failures first" + (f". The latest review is `{proj.rel(older)}` from round "
                                          f"{last['round']}: finish any of its findings that are "
                                          "still open)" if older and older.exists() else ")"))
    else:
        review_ref = "(none)"
    prompt = render(f"{kind}.md", round=r, report_path=proj.rel(report_path),
                    review_path=review_ref,
                    verify_input=verify_input(proj, prev_verify),
                    answers=answers_block(answered), verify_block=verify_block(proj, "builder"),
                    standards_block=standards_block(proj, "builder", kind),
                    failures=failures_block(proj),
                    directive=proj.cfg.get("directive") or "")
    config_before = config_bytes(proj)
    report, _ = call_role(proj, "builder", prompt, kind, report_path)
    guard_config(proj, config_before, kind)
    if report is None:
        return False
    proposed = report.get("verify_cmd")
    if is_auto(proj) and isinstance(proposed, str) and proposed.strip():
        proposed = proposed.strip()
        if proj.state.get("verify_frozen"):
            if proposed != verify_cmd(proj):
                proj.event(f"ignored builder's attempt to change the frozen verify command "
                           f"to `{proposed}`")
        elif proposed != verify_cmd(proj):
            proj.state["verify_cmd"] = proposed
            proj.event(f"verify command proposed by builder: `{proposed}`")
    added = add_questions(proj, report.get("questions"), kind)
    approvals = [f"{APPROVAL_PREFIX} {a['action']}\nReason: {a.get('reason') or '(none given)'}"
                 for a in (report.get("approvals") or [])
                 if isinstance(a, dict) and a.get("action")]
    added += add_questions(proj, approvals, kind)
    if answered:
        mark_applied(proj, {q["id"] for q in answered})
    proj.event(f"{kind} done: {str(report.get('summary', ''))[:300]}"
               + (f" (+{len(added)} questions)" if added else ""))
    if added:
        notify_questions(proj, added)
    git_commit(proj, f"orchestrator: round {r} {kind}")
    return True


APPROVAL_PREFIX = "APPROVAL NEEDED:"
TOKEN_RE = re.compile(r"\[(t-[0-9a-f]{10})\]")
APPROVE_WORDS = {"approve", "approved", "yes", "y", "ok", "okay", "go", "lgtm"}
DENY_WORDS = {"deny", "denied", "no", "n", "reject", "rejected", "don't", "dont"}


def is_approval(q):
    return q["question"].startswith(APPROVAL_PREFIX)


def sha(text):
    return hashlib.sha256(text.encode(errors="replace")).hexdigest()


def new_token():
    return "t-" + secrets.token_hex(5)


def notify_questions(proj, added):
    """One email per question/approval so a plain reply answers exactly that item."""
    can_reply = bool(proj.cfg["notify"].get("reply_by_email"))
    tokens = proj.state.setdefault("reply_tokens", {})
    for q in added:
        token = new_token()
        tokens[sha(token)] = q["id"]  # only the hash is stored where agents can read it
        proj.save()
        if is_approval(q):
            action = q["question"][len(APPROVAL_PREFIX):].strip().splitlines()[0]
            subject = f"APPROVAL Q{q['id']}: {action[:70]} [{token}]"
            how = ("Reply APPROVE or DENY as the first word (you can add a note after it). "
                   "Nothing is done until you approve; anything other than an approval counts "
                   "as not approved.")
        else:
            subject = f"Q{q['id']} needs your answer [{token}]"
            how = "Reply with your answer above the quoted text."
        body = (f"{q['question']}\n\n{q['meta']}\n\n"
                + (f"{how}\nOr " if can_reply else "")
                + f"write the answer under Q{q['id']} in {proj.dir / 'QUESTIONS.md'}. "
                  f"Work continues on everything else meanwhile.")
        notify(proj, subject, body, redact=[token])


# ---------------------------------------------------------------- email replies

MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def fetch_messages(proj):
    """Raw messages whose subject mentions this project, from the IMAP mailbox."""
    n = proj.cfg["notify"]
    pw = os.environ.get(n.get("smtp_password_env") or "", "")
    if not pw:
        return []
    d = dt.date.fromtimestamp(proj.state.get("started", now())) - dt.timedelta(days=1)
    since = f"{d.day:02d}-{MONTHS[d.month - 1]}-{d.year}"
    out = []
    with imaplib.IMAP4_SSL(n.get("imap_host") or "imap.gmail.com", timeout=30) as M:
        M.login(n["smtp_user"], pw)
        typ, _ = M.select(f'"{n.get("imap_folder") or "INBOX"}"', readonly=True)
        if typ != "OK":
            M.select("INBOX", readonly=True)
        typ, data = M.search(None, "SINCE", since, "SUBJECT", f'"[orchestrator:{proj.root.name}]"')
        for i in (data[0].split() if data and data[0] else [])[-200:]:
            typ, msgdata = M.fetch(i, "(BODY.PEEK[])")
            if typ == "OK" and msgdata and isinstance(msgdata[0], tuple):
                out.append(msgdata[0][1])
    return out


def extract_reply(text):
    """The new text of a reply: everything above the quoted original / signature."""
    lines = text.replace("\r\n", "\n").split("\n")
    out = []
    for i, line in enumerate(lines):
        st = line.strip()
        if st.startswith(">") or st.startswith("-----Original") or st in ("--", "-- "):
            break
        if st.startswith("On ") and "wrote:" in " ".join(x.strip() for x in lines[i:i + 3]):
            break
        if re.match(r"^(From|Sent|Date): ", st) or st.startswith("Sent from my"):
            break
        out.append(line)
    return "\n".join(out).strip()


def normalize_approval(answer):
    parts = re.split(r"[\s,.:;!\-]+", answer.strip(), maxsplit=1)
    word, rest = parts[0].lower(), (parts[1].strip() if len(parts) > 1 else "")
    if word in APPROVE_WORDS:
        return "APPROVED" + (f" ({rest})" if rest else "")
    if word in DENY_WORDS:
        return "DENIED" + (f" ({rest})" if rest else "")
    return f"NOT APPROVED (unclear reply: {answer})"


def apply_reply(proj, raw, seen):
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    key = sha(str(msg.get("Message-ID") or raw[:2000]))
    if key in seen:
        return
    seen.add(key)
    proj.state.setdefault("seen_mail", []).append(key)
    proj.state["seen_mail"] = proj.state["seen_mail"][-1000:]
    subject = str(msg.get("Subject") or "")
    if msg.get("X-Orchestrator"):  # one of our own notifications
        return
    if not (msg.get("In-Reply-To") or subject.lower().startswith("re:")):
        return
    sender = parseaddr(str(msg.get("From") or ""))[1].lower()
    if sender != (proj.cfg["notify"].get("email_to") or "").lower():
        proj.event(f"ignored a reply from unexpected sender {sender!r}")
        return
    m = TOKEN_RE.search(subject)
    qid = proj.state.get("reply_tokens", {}).get(sha(m.group(1))) if m else None
    if qid is None:
        return
    part = msg.get_body(preferencelist=("plain", "html"))
    text = part.get_content() if part else ""
    if part is not None and part.get_content_type() == "text/html":
        text = re.split(r"(?is)<blockquote|<div[^>]*gmail_quote", text)[0]
        text = html.unescape(re.sub(r"(?i)<br\s*/?>|</(div|p)>", "\n", text))
        text = re.sub(r"<[^>]+>", "", text)
    answer = extract_reply(text)
    if not answer:
        return
    qs = load_questions(proj)
    q = next((x for x in qs if x["id"] == qid), None)
    if q is None or q["status"] != "open":
        proj.event(f"email reply for Q{qid} ignored: it is already {q and q['status']}")
        return
    q["answer"] = normalize_approval(answer) if is_approval(q) else answer
    q["status"] = "answered"
    write_questions(proj, qs)
    proj.event(f"Q{qid} answered by email: {q['answer'][:120]}")
    notify(proj, f"got your answer to Q{qid}", f"Recorded for Q{qid}:\n\n{q['answer']}\n\n"
                                             f"It is applied on the next fix pass.")


def check_mail(proj, force=False):
    n = proj.cfg["notify"]
    if not (n.get("reply_by_email") and n.get("email_to") and n.get("smtp_user")):
        return
    if not proj.state.get("reply_tokens"):
        return
    if not force and now() - proj.state.get("last_mail_check", 0) < n.get("mail_poll_minutes", 5) * 60:
        return
    proj.state["last_mail_check"] = now()
    proj.save()
    try:
        raws = fetch_messages(proj)
    except Exception as e:  # mail trouble must never stop the loop
        log(f"checking email failed: {e}")
        return
    seen = set(proj.state.get("seen_mail", []))
    for raw in raws:
        try:
            apply_reply(proj, raw, seen)
        except Exception as e:
            log(f"could not process an email reply: {e!r}")
    proj.save()


def file_digest(f):
    """A short fingerprint of one path: content, executable bit, link target; for a folder
    (a submodule or nested repository), its commit and status."""
    try:
        if f.is_symlink():
            return "link:" + os.readlink(f)
        if f.is_dir():
            return "dir:" + sha((head_commit(f) or "") + git(f, "status", "--porcelain").stdout)
        if not f.exists():
            return "deleted"
        h = hashlib.sha1()
        with open(f, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return ("x:" if f.stat().st_mode & 0o111 else "") + h.hexdigest()
    except OSError as e:
        return f"unreadable:{e.errno}"


def work_state(proj, exclude=ORCH_DIR):
    """{path: status and fingerprint} for every uncommitted or untracked file outside exclude
    (paths relative to the project, also when it is a subfolder of its repository), plus the
    HEAD commit and branch: what changed in the working tree, and whether anything did."""
    out = git(proj.root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--",
              ".", f":(exclude){exclude}").stdout
    prefix = git(proj.root, "rev-parse", "--show-prefix").stdout.strip()
    entries, found, i = out.split("\0"), [], 0
    while i < len(entries):
        e = entries[i]
        if len(e) > 3:
            found.append((e[:2], e[3:]))
            if "R" in e[:2] or "C" in e[:2]:  # the old path follows
                i += 1
                if i < len(entries) and entries[i]:
                    found.append(("<-", entries[i]))
        i += 1
    branch = git(proj.root, "symbolic-ref", "-q", "HEAD").stdout.strip()
    state = {":head": f"{head_commit(proj.root) or ''} {branch or '(detached)'}"}
    for xy, rel in found:
        rel = rel[len(prefix):] if prefix and rel.startswith(prefix) else rel
        # the status code too: staging or unstaging a change is a change
        state[rel] = xy + " " + file_digest(proj.root / rel.rstrip("/"))
    return state


def tree_fingerprint(proj):
    """Changes whenever the project's files do, committed or not (orchestrator/ aside)."""
    return sha(json.dumps(work_state(proj), sort_keys=True))


def head_commit(root):
    r = git(root, "rev-parse", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else None


def base_commit(proj):
    """The commit the run started from (recorded at start; for older runs, the parent of the
    first round-1 commit)."""
    if proj.state.get("base_commit"):
        return proj.state["base_commit"]
    log_ = git(proj.root, "log", "--format=%H %s").stdout.splitlines()
    first = [l.split(" ", 1)[0] for l in log_ if l.endswith(" orchestrator: round 1 implement")]
    if first:
        r = git(proj.root, "rev-parse", "--verify", "-q", first[0] + "^")
        if r.returncode == 0:
            proj.state["base_commit"] = r.stdout.strip()
    return proj.state.get("base_commit")


def previous_findings(proj, review_round):
    path = proj.out / f"review-r{review_round:02d}.json"
    try:
        found = loads_lenient(path.read_text()).get("findings") or []
    except (OSError, json.JSONDecodeError, AttributeError):
        return []
    return [f for f in found if isinstance(f, dict) and not f.get("ambiguous")]


def decisions_text(proj):
    first = proj.state.get("first_qid", 1)
    done = [q for q in load_questions(proj)
            if q["status"] in ("answered", "applied") and q["id"] >= first]
    return "\n".join(f"- Q{q['id']}: {q['question'][:300]}\n  ANSWER: {q['answer'][:300]}"
                     for q in done)


def builder_summaries(proj, after_round):
    out = []
    for r in range(after_round + 1, proj.state["round"] + 1):
        for kind in ("implement", "fix"):
            path = proj.out / f"{kind}-r{r:02d}.json"
            try:
                summary = loads_lenient(path.read_text()).get("summary")
            except (OSError, json.JSONDecodeError, AttributeError):
                continue
            if summary:
                out.append(f"- round {r} {kind}: {str(summary)[:600]}")
    return "\n".join(out)


def changes_block(proj):
    """What the reviewer needs to know about what changed, so it doesn't have to dig for it
    (a Claude reviewer has no terminal at all)."""
    root, base = proj.root, base_commit(proj)
    decisions = decisions_text(proj)
    decided = (f"\n\nDecisions the human made (they override the spec where they "
               f"conflict):\n{decisions}") if decisions else ""
    if not base:
        return ("WHAT CHANGED: unknown (no starting commit recorded). Review the repository "
                "against orchestrator/SPEC.md as a whole." + decided)
    paths = ["--", ".", f":(exclude){ORCH_DIR}"]
    stat = git(root, "diff", "--relative", "--stat=150", base, *paths).stdout.strip() or "(none)"
    new = git(root, "ls-files", "--others", "--exclude-standard", *paths).stdout.split()
    if new:
        stat += ("\nNew files not committed yet, so not in any diff below; read them: "
                 + ", ".join(new[:50]))
    last = proj.state.get("last_review") if proj.cfg.get("git_commit") else None
    focused = bool(last and last.get("commit"))
    since = last["commit"] if focused else base
    diff = git(root, "diff", "--relative", since, *paths).stdout
    n = diff.count("\n")
    max_lines = int(proj.cfg.get("review_diff_max_lines") or 0)
    max_chars = int(proj.cfg.get("review_diff_max_chars") or 0)
    if not diff.strip():
        shown = "(no changes in this range)"
    elif n <= max_lines and len(diff) <= max_chars:
        shown = f"<<<DIFF\n{diff.rstrip()}\nDIFF>>>"
    else:
        shown = (f"(the diff is {n} lines / {len(diff)} characters, too long to include; "
                 "read the changed files listed above)")
    if not focused:
        return (f"WHAT CHANGED: the run started from commit {base[:12]}. Files changed since "
                f"then:\n{stat}\n\nThe diff since {base[:12]}:\n{shown}\n\nReview these "
                "changes against orchestrator/SPEC.md. Read any other code you need to judge "
                "them." + decided)
    prev = previous_findings(proj, last["round"])
    listed = "\n".join(f"- {f.get('title')}: {f.get('detail', '')}" for f in prev) or "- (none)"
    said = builder_summaries(proj, last["round"])
    said = f"\n\nWhat the builder reported since then:\n{said}" if said else ""
    return (f"FOLLOW-UP REVIEW: round {last['round']} was reviewed at commit {since[:12]}. Its "
            f"actionable findings were:\n{listed}{said}\n\nThe diff since that review:\n"
            f"{shown}\n\nFiles changed over the whole run (since {base[:12]}):\n{stat}"
            f"{decided}\n\nFocus on: (1) whether each finding above is resolved; report any "
            "that is not, with the same title. If the builder rejected one with a reason (see "
            "its report above and orchestrator/STATUS.md), judge the reason and drop the "
            "finding if it convinces you. (2) Whether the human's decisions are applied. (3) "
            "Bugs, regressions and spec problems in the diff above, including callers, "
            "consumers and tests affected by any interface or behaviour change in it. The "
            "earlier review covered the rest; still report anything you're confident is a "
            "serious problem.")


STANDARDS_PATHS = [".standards", "eslint.config.*", ".eslintrc", ".eslintrc.*", ".jscpd.json",
                   ".dependency-cruiser.*", "knip.json", ".prettierrc", ".prettierrc.*",
                   ".prettierignore"]
LOCKFILE_AUDITS = [  # (lockfile, tool on PATH, command)
    ("package-lock.json", "npm", "npm audit --omit=dev --audit-level=high"),
    ("pnpm-lock.yaml", "pnpm", "pnpm audit --prod --audit-level high"),
    ("Cargo.lock", "cargo-audit", "cargo audit"),
]
SEMGREP_CONFIGS = [".semgrep.yml", ".semgrep.yaml", "semgrep.yml", "semgrep.yaml", ".semgrep"]


def cap(text, limit):
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... ({len(text) - limit} more characters cut)"


def protected_paths(proj):
    paths = list(STANDARDS_PATHS) if (standards_enforced(proj) or protect_standards_active(proj)) else []
    return paths + list(proj.cfg.get("protected_paths") or [])


def protected_changes(proj, base):
    paths = protected_paths(proj)
    if not paths:
        return None
    spec = ["--"] + paths
    stat = git(proj.root, "diff", "--relative", "--stat=150", base, *spec).stdout.strip()
    if not stat:
        return f"No changes since {base[:12]} to: {', '.join(paths)}."
    diff = git(proj.root, "diff", "--relative", base, *spec).stdout
    return (f"Changed since {base[:12]}:\n{stat}\n\n<<<DIFF\n"
            f"{cap(diff, proj.cfg['check_output_max_chars'])}\nDIFF>>>")


def growth_text(proj, base):
    rows = []
    out = git(proj.root, "diff", "--relative", "--numstat", base, "--", ".",
              f":(exclude){ORCH_DIR}").stdout
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue  # binary
        net = int(parts[0]) - int(parts[1])
        if net > 0:
            f = parts[2]
            try:
                total = len((proj.root / f).read_text(errors="replace").splitlines())
                rows.append((net, f"- {f}: +{net} net lines (now {total})"))
            except OSError:
                rows.append((net, f"- {f}: +{net} net lines"))
    if not rows:
        return f"No file grew since {base[:12]}."
    rows.sort(key=lambda r: -r[0])
    more = f"\n- ... and {len(rows) - 25} more" if len(rows) > 25 else ""
    return (f"Files that grew since {base[:12]} (lines added minus removed; new files "
            "included):\n" + "\n".join(r[1] for r in rows[:25]) + more)


def coverage_text(proj, base):
    setting = proj.cfg.get("coverage_report", "auto")
    if setting is False:
        return None
    since = proj.state.get("verify_started") or 0
    if proj.state.get("unverified") and not proj.cfg.get("coverage_cmd"):
        return ("Coverage of the changed lines: not available yet; verify, which writes the "
                "coverage report, runs after this review.")
    if proj.cfg.get("coverage_cmd"):
        since = now()
        log(f"coverage: {proj.cfg['coverage_cmd']}")
        out, code = run_shell(proj, proj.cfg["coverage_cmd"], what="coverage")
        if code != 0:
            return f"coverage_cmd failed (exit {code}):\n{cap(out[-2000:], 2000)}"
    configured = None if setting == "auto" else ([setting] if isinstance(setting, str) else setting)
    reports = checks.find_coverage(proj.root, since, configured)
    if not reports:
        return ("No coverage report was written during verify, so coverage of the changed "
                "lines is unknown. (To enable: have verify write lcov, istanbul JSON, Cobertura "
                "XML, coverage.py JSON or a Go coverprofile; see README.)")
    cov = {}
    for r in reports:
        try:
            got = checks.parse_coverage(r, proj.root)
        except (OSError, ValueError):
            got = None
        for f, (ins, hit) in (got or {}).items():
            a, b = cov.setdefault(f, (set(), set()))
            a |= ins
            b |= hit
    if not cov:
        return "A coverage report was found but couldn't be read: " + ", ".join(
            proj.rel(r) for r in reports)
    diff = git(proj.root, "diff", "--relative", "-U0", base, "--", ".", f":(exclude){ORCH_DIR}").stdout
    return (f"From {', '.join(proj.rel(r) for r in reports[:3])}: "
            + checks.coverage_summary(cov, checks.changed_lines(diff)))


def auto_checks(proj, base):
    """gitleaks, semgrep and dependency audits, when installed and relevant."""
    if not proj.cfg.get("review_auto_checks"):
        return []
    out, limit, minutes = [], proj.cfg["check_output_max_chars"], proj.cfg["check_timeout_minutes"]
    if shutil.which("gitleaks"):
        text, code = run_shell(proj, f"gitleaks detect --source . --log-opts={base}..HEAD "
                                     "--redact --no-banner --no-color -v", minutes, "gitleaks")
        out.append(("gitleaks (secrets in this run's commits; values redacted)",
                    "No leaks found." if code == 0 else
                    cap(text, limit) if code == 1 else f"gitleaks failed (exit {code}): {cap(text, 500)}"))
    cfg_file = next((c for c in SEMGREP_CONFIGS if (proj.root / c).exists()), None)
    if cfg_file and shutil.which("semgrep"):
        text, code = run_shell(proj, f"semgrep scan --config {cfg_file} --metrics=off --error "
                                     f"--quiet --baseline-commit {base}", minutes, "semgrep")
        out.append((f"semgrep ({cfg_file}; findings new in this run)",
                    "No findings." if code == 0 else cap(text, limit)))
    changed = set(git(proj.root, "diff", "--relative", "--name-only", base).stdout.split())
    for lockfile, tool, cmd in LOCKFILE_AUDITS:
        if lockfile in changed and shutil.which(tool):
            text, code = run_shell(proj, cmd, minutes, "audit")
            out.append((f"`{cmd}` ({lockfile} changed in this run)",
                        "No advisories at this level." if code == 0 else cap(text, limit)))
    return out


def review_check_results(proj):
    out = []
    for i, entry in enumerate(proj.cfg.get("review_checks") or []):
        cmd = entry.get("cmd") if isinstance(entry, dict) else entry
        name = (entry.get("name") if isinstance(entry, dict) else None) or cmd
        if not cmd:
            continue
        log(f"review check: {cmd}")
        text, code = run_shell(proj, cmd, proj.cfg["check_timeout_minutes"], "check")
        out.append((f"{name} (exit {code})", cap(text, proj.cfg["check_output_max_chars"]) or "(no output)"))
    return out


def checks_block(proj):
    """Facts the orchestrator gathers for the reviewer, so it doesn't have to (a Claude
    reviewer has no terminal at all, and every agent tool call re-sends the whole context)."""
    base = base_commit(proj)
    parts = []
    flaky = proj.state.get("flaky_round")
    if flaky and flaky.get("round") == proj.state["round"]:
        parts.append(("Flaky tests", "These failed in verify this round but passed when rerun "
                      "alone, so the round counts as passed: " + "; ".join(flaky["tests"])
                      + ". Treat it as a finding only if the test or the code under it is wrong."))
    if base:
        for title, fn in (("Protected config", protected_changes), ("Growth", growth_text),
                          ("Coverage of the changed lines", coverage_text)):
            text = fn(proj, base)
            if text:
                parts.append((title, text))
        parts += auto_checks(proj, base)
    parts += review_check_results(proj)
    if not parts:
        return ""
    body = "\n\n".join(f"### {t}\n{b}" for t, b in parts)
    return ("PRECOMPUTED CHECKS: the orchestrator ran these just now. Use the results; don't try "
            "to run them yourself.\n\n" + body)


def failures_block(proj):
    """The failed tests, for a fix pass after a failed verify."""
    fails = proj.state.get("verify_failures") or []
    if proj.state.get("verify_passed") is not False or not fails or proj.state.get("unverified"):
        return ""  # (unverified: those failures predate the last build, which may fix them)
    return ("FAILED TESTS last round (parsed; the full output is in the verify file):\n"
            + checks.failure_list(fails))


def review_verify_line(proj, path):
    if proj.state.get("unverified"):
        vc = verify_cmd(proj)
        return (f"- verification (`{vc}`) hasn't run on this code yet: the orchestrator runs it "
                "once a review is clean, and any failures go straight back to the builder. "
                "Don't run the tests or the verification yourself, and don't guess at test "
                "results. Check that the tests the spec asks for exist, test the right things, "
                f"aren't skipped, and will be picked up by `{vc}` (file names, folders, any "
                "filters in its config)")
    passed = proj.state.get("verify_passed")
    if passed is None:
        return "- no verification command ran, so check that the tests the spec asks for exist"
    if passed is False:
        return f"- verification failures: see `{proj.rel(path)}`"
    return (f"- verification passed; `{proj.rel(path)}` has its output if you need to check "
            "which tests ran (e.g. that new tests were picked up)")


def phase_review(proj):
    r = proj.state["round"]
    tree = tree_fingerprint(proj)  # before any check or agent could touch a file
    report_path = proj.out / f"review-r{r:02d}.json"
    verify_path = proj.out / f"verify-r{r:02d}.txt"
    prompt = render("review.md", round=r, report_path=proj.rel(report_path),
                    verify_line=review_verify_line(proj, verify_path),
                    verify_block=verify_block(proj, "reviewer"),
                    standards_block=standards_block(proj, "reviewer"),
                    changes=changes_block(proj), checks=checks_block(proj),
                    directive=proj.cfg.get("directive") or "")
    report, _ = call_role(proj, "reviewer", prompt, "review", report_path)
    if report is None:
        return None
    proj.state["last_review"] = {"round": r, "commit": head_commit(proj.root)}
    proj.state["reviewed_tree"] = tree
    findings = report.get("findings") or []
    if is_auto(proj) and not proj.state.get("verify_frozen"):
        cmd = verify_cmd(proj)
        if cmd and report.get("verify_cmd_ok") is True:
            proj.state["verify_frozen"] = True
            proj.event(f"verify command accepted by reviewer and frozen: `{cmd}`")
            notify(proj, "verify command set",
                   f"The builder chose, and the reviewer accepted, this pass/fail command:\n\n"
                   f"    {cmd}\n\nIt is now frozen for the rest of the run. To override it, "
                   f"put a command in verify_cmd in {ORCH_DIR}/config.json and rerun.")
        elif not any(f.get("title") == INADEQUATE for f in findings):
            # Never converge without an accepted verify command.
            findings.append({"title": INADEQUATE, "severity": "high", "ambiguous": False,
                             "detail": "No verify command has been accepted yet. "
                                       + ("Builder proposed none: propose one."
                                          if not cmd else f"Reviewer did not accept `{cmd}`.")})
            report_path.write_text(json.dumps({**report, "findings": findings}, indent=2))
    ambiguous = [f for f in findings if f.get("ambiguous")]
    actionable = [f for f in findings if not f.get("ambiguous")]
    added = add_questions(proj, [
        (f.get("question") or f"{f.get('title')}: {f.get('detail', '')}") for f in ambiguous
    ], "review")
    if added:
        notify_questions(proj, added)
    proj.event(f"review: {len(actionable)} actionable, {len(ambiguous)} ambiguous; "
               f"{str(report.get('summary', ''))[:200]}")
    return actionable


def converged_message(proj):
    open_ids = [f"Q{q['id']}" for q in load_questions(proj) if q["status"] == "open"]
    if open_ids:
        return f"converged in round {proj.state['round']}, waiting on {', '.join(open_ids)}"
    return f"converged in round {proj.state['round']}: review found nothing actionable"


def run_final_checks(proj):
    """final_checks, once per finished run (expensive tools such as mutation testing)."""
    entries = proj.cfg.get("final_checks") or []
    if not entries:
        return ""
    results = []
    for entry in entries:
        cmd = entry.get("cmd") if isinstance(entry, dict) else entry
        name = (entry.get("name") if isinstance(entry, dict) else None) or cmd
        log(f"final check: {cmd}")
        text, code = run_shell(proj, cmd, proj.cfg.get("final_check_timeout_minutes") or 60, "final check")
        results.append(f"### {name} (exit {code})\n{text[-20000:]}")
    path = proj.out / "final-checks.txt"
    path.write_text("\n\n".join(results) + "\n")
    shown = "\n\n".join(cap(r, 3000) for r in results)
    return f"Final checks (full output in {proj.rel(path)}):\n{shown}"


def flaky_summary(proj):
    flaky = proj.state.get("flaky") or {}
    if not flaky:
        return ""
    rows = sorted(flaky.items(), key=lambda kv: -kv[1])
    return ("Flaky tests this run (failed, then passed when rerun alone; worth fixing, "
            "especially any that repeat):\n" + "\n".join(f"- {k}: {n}x" for k, n in rows[:20]))


def finish(proj, status, msg):
    proj.state["status"] = status
    if status != "failed":  # a failed phase stays current, so `run` retries it
        proj.state["phase"] = "done"
    proj.state["done_at"] = now()
    proj.state["waiting_logged"] = False
    proj.event(msg)
    open_q = [q for q in load_questions(proj) if q["status"] == "open"]
    extra = f"\n\n{len(open_q)} question(s) still open in orchestrator/QUESTIONS.md." if open_q else ""
    if status == "done" and proj.state.get("final_checks_round") != proj.state["round"]:
        proj.state["final_checks_round"] = proj.state["round"]
        final = run_final_checks(proj)
        if final:
            extra += "\n\n" + final
    for part in (flaky_summary(proj), usage_summary(proj)):
        if part:
            extra += "\n\n" + part
    notify(proj, f"{status}: {msg}", msg + extra + "\n\n" + digest_text(proj))


def run_loop(proj):
    s = proj.state
    if s["status"] == "new":
        s["status"] = "running"
        s["base_commit"] = head_commit(proj.root)
        # QUESTIONS.md is committed and outlives runs; this run's questions start here
        s["first_qid"] = max([q["id"] for q in load_questions(proj)] + [0]) + 1
        proj.event("started")
        report = doctor_text(proj)
        log("checks for this project:\n" + report)
        notify(proj, "started", f"Orchestrator started on {proj.root}.\n\n{report}")
    elif s["status"] == "failed":
        s["status"] = "running"
        proj.event("resuming after an earlier failure" if s["phase"] == "done"
                   else f"resuming: retrying the {s['phase']} phase that failed")
    first = True
    while True:
        housekeeping(proj, force_mail=first)
        first = False
        phase = s["phase"]
        if phase == "done":
            answered = answered_unapplied(proj)
            if answered:
                s["round"] += 1
                s["phase"] = "fix"
                s["status"] = "running"
                proj.event(f"{len(answered)} answered question(s) found; resuming")
                continue
            open_q = [q for q in load_questions(proj) if q["status"] == "open"]
            wait_h = proj.cfg.get("wait_for_answers_hours") or 0
            if open_q and wait_h and now() - (s.get("done_at") or now()) < wait_h * 3600:
                if not s.get("waiting_logged"):
                    s["waiting_logged"] = True
                    proj.event(f"waiting up to {wait_h}h for answers to {len(open_q)} open "
                               f"question(s); Ctrl-C is safe, `run` again later resumes")
                sleep_until(proj, now() + proj.cfg["answer_poll_minutes"] * 60, "answers")
                continue
            log(f"finished with status {s['status']}")
            return

        if phase in ("implement", "fix"):
            if not phase_build(proj, phase):
                return finish(proj, "failed", f"{phase} failed repeatedly; see logs")
            s["clean_review_tree"] = None
            if (phase == "fix" and s.get("failed_tree") and not answered_unapplied(proj)
                    and not proj.cfg.get("review_when_verify_fails")
                    and s["failed_tree"] == tree_fingerprint(proj)):
                finish(proj, "stalled", "verification keeps failing and the last fix pass "
                                        "changed nothing")
                continue
            if review_first(proj):
                s["unverified"] = True
                s["phase"] = "review"
                proj.event(f"reviewing before verify: {review_first_desc(proj)}")
            else:
                s["phase"] = "verify"
        elif phase == "verify":
            s.pop("flaky_round", None)
            passed, path = run_verify(proj)
            if passed is False:
                passed, path = recover_verify(proj, path)
            s["verify_passed"] = passed
            s["unverified"] = False
            s["verify_fail_streak"] = s.get("verify_fail_streak", 0) + 1 if passed is False else 0
            proj.event(f"verify: {'no command' if passed is None else ('PASS' if passed else 'FAIL')}")
            s["phase"] = "review"
            clean_tree = s.pop("clean_review_tree", None)
            if passed is True and clean_tree:
                if clean_tree != tree_fingerprint(proj):
                    proj.event("files changed during verify; reviewing them before finishing")
                elif not answered_unapplied(proj):
                    # the review before verify found nothing, and verify changed nothing
                    finish(proj, "done", converged_message(proj))
                    continue
                elif s["round"] >= proj.cfg["max_rounds"]:
                    finish(proj, "capped", f"hit max_rounds={proj.cfg['max_rounds']} with "
                                           "answered questions not yet applied")
                    continue
                else:  # reviewed and verified: only the answers are left, no second review
                    s["round"] += 1
                    s["phase"] = "fix"
                    proj.save()
                    continue
            tree = tree_fingerprint(proj)
            unchanged = passed is False and s.get("failed_tree") == tree
            s["failed_tree"] = tree if passed is False else None
            if passed is False and not proj.cfg.get("review_when_verify_fails"):
                # the failures are the builder's next job; a review now mostly repeats them
                if unchanged:
                    finish(proj, "stalled", "verification keeps failing and the last fix pass "
                                            "changed nothing")
                    continue
                if s["round"] >= proj.cfg["max_rounds"]:
                    finish(proj, "capped", f"hit max_rounds={proj.cfg['max_rounds']} with "
                                           "verification still failing")
                    continue
                s["round"] += 1
                s["phase"] = "fix"
                proj.event("verify failed; skipping the review, straight to a fix pass")
        elif phase == "review":
            actionable = phase_review(proj)
            if actionable is None:
                return finish(proj, "failed", "review failed repeatedly; see logs")
            if not actionable and s.get("unverified") and not answered_unapplied(proj):
                s["clean_review_tree"] = s.get("reviewed_tree")
                s["phase"] = "verify"
                proj.save()
                continue
            verify_ok = s.get("verify_passed") is not False
            if not actionable and verify_ok and not answered_unapplied(proj):
                finish(proj, "done", converged_message(proj))
                continue  # the "done" branch waits for open questions before exiting
            fp = fingerprint(actionable)
            if actionable and fp in s["fingerprints"]:
                finish(proj, "stalled", "review repeated an earlier set of findings; "
                                        "the loop is not making progress")
                continue
            s["fingerprints"].append(fp)
            if s["round"] >= proj.cfg["max_rounds"]:
                finish(proj, "capped", f"hit max_rounds={proj.cfg['max_rounds']} with "
                                       f"{len(actionable)} finding(s) outstanding")
                continue
            s["round"] += 1
            s["phase"] = "fix"
        proj.save()


# ---------------------------------------------------------------- commands

def running_pid(sd):
    """The pid of a live `run` on the project whose state folder is sd, or None."""
    try:
        pid = int((sd / "run.pid").read_text())
        if pid <= 0:
            return None
        os.kill(pid, 0)
        return pid
    except PermissionError:  # alive, but another user's (a dedicated orchestrator user)
        return pid
    except (OSError, ValueError):
        return None


class Lock:
    def __init__(self, proj):
        self.path = proj.sd / "run.pid"

    def __enter__(self):
        self.path.parent.mkdir(exist_ok=True)
        pid = running_pid(self.path.parent)
        if pid:
            sys.exit(f"another orchestrator (pid {pid}) is running on this project")
        self.path.write_text(str(os.getpid()))
        return self

    def __exit__(self, *a):
        self.path.unlink(missing_ok=True)


def cmd_init(args):
    root = Path(args.project).resolve()
    root.mkdir(parents=True, exist_ok=True)
    (root / ORCH_DIR).mkdir(exist_ok=True)
    for name in PROJECT_FILES:
        dst = root / ORCH_DIR / name
        if dst.exists():
            print(f"exists, kept: {dst}")
        else:
            shutil.copy(TEMPLATES / name, dst)
            print(f"created: {dst}")
    builder, reviewer = getattr(args, "builder", None), getattr(args, "reviewer", None)
    if builder or reviewer:
        cfg_path = root / ORCH_DIR / "config.json"
        cfg = json.loads(cfg_path.read_text())
        known = set(deep_merge(DEFAULT_CONFIG, cfg)["agents"])
        roles = cfg.setdefault("roles", dict(DEFAULT_CONFIG["roles"]))
        for role, agent in (("builder", builder), ("reviewer", reviewer)):
            if agent:
                if agent not in known:
                    sys.exit(f"unknown agent {agent!r}; known: {', '.join(sorted(known))}")
                roles[role] = agent
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n")
    print(f"roles: {deep_merge(DEFAULT_CONFIG, load_json(root / ORCH_DIR / 'config.json'))['roles']}")
    if not in_git_repo(root):
        subprocess.run(["git", "init", "-q"], cwd=root)
        print("initialised git repo (each phase gets a commit, so you can roll back)")
    exclude_local_files(root)
    cfg = deep_merge(deep_merge(DEFAULT_CONFIG, load_json(user_config_path())),
                     load_json(root / ORCH_DIR / "config.json"))
    init_code_standards(root, cfg, skip=getattr(args, "no_standards", False))
    if not user_config_path().exists():
        print(f"\nNo personal config yet: put your email settings in {user_config_path()}\n"
              f"(see README: 'Personal config'). Until then notifications go to {STATE_DIR}/outbox.log.")
    print(f"\nNext: edit {ORCH_DIR}/SPEC.md (and {ORCH_DIR}/config.json for project settings), "
          f"commit them, then:\n"
          f"  caffeinate -i python3 {Path(__file__).resolve()} run {root}")


LOCAL_ONLY = [STATE_DIR + "/", ".claude/settings.local.json"]


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                          errors="replace")


def in_git_repo(root):
    return git(root, "rev-parse", "--is-inside-work-tree").stdout.strip() == "true"


def exclude_local_files(root):
    """Keep the orchestrator's local files out of git via .git/info/exclude (per clone,
    never shared), leaving the project's own .gitignore untouched."""
    path = git(root, "rev-parse", "--git-path", "info/exclude").stdout.strip()
    prefix = git(root, "rev-parse", "--show-prefix").stdout.strip()
    if not path:
        return
    path = Path(path) if os.path.isabs(path) else Path(root) / path
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text().splitlines() if path.exists() else []
    want = [f"/{prefix}{entry}" for entry in LOCAL_ONLY]
    missing = [w for w in want if w not in lines]
    if missing:
        path.write_text("\n".join(lines + ["# dev-orchestrator (local only)"] + missing) + "\n")


def uncommitted_changes(root):
    return [l for l in git(root, "status", "--porcelain").stdout.splitlines() if l.strip()]


def archive_run(proj):
    """Move the previous run's state, reports and logs aside (into local/previous/<time>/), so a
    new run never reads them by mistake: reports are looked up by round number."""
    dest = proj.sd / "previous" / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest.mkdir(parents=True, exist_ok=True)
    for path in (proj.state_path, proj.out, proj.logs, proj.sd / "outbox.log"):
        if path.exists():
            shutil.move(str(path), str(dest / path.name))
    log(f"previous run moved to {proj.rel(dest)}")


def cmd_run(args):
    load_secrets()
    proj = Project(args.project)
    if not (proj.dir / "SPEC.md").exists():
        old = [n for n in ("SPEC.md", "orchestrator.json", ".orchestrator") if (proj.root / n).exists()]
        hint = (f" (found the old layout: {', '.join(old)}; move SPEC.md, STATUS.md, QUESTIONS.md "
                f"into {ORCH_DIR}/ and orchestrator.json to {ORCH_DIR}/config.json)") if old else ""
        sys.exit(f"no {ORCH_DIR}/SPEC.md in {proj.root}; run `init` first{hint}")
    if args.reset and proj.state_path.exists():
        archive_run(proj)
        proj = Project(args.project)
    if not in_git_repo(proj.root):
        sys.exit(f"{proj.root} is not a git repository; the orchestrator commits each step so "
                 f"you can review and roll back. Run `git init` (or `init`) first.")
    exclude_local_files(proj.root)
    if proj.state["status"] == "new":
        # A fresh run must start from a clean tree: its commits should contain only its own
        # work, never your uncommitted changes. (Resuming an interrupted run skips this,
        # since the interrupted step may have left work in progress.)
        dirty = uncommitted_changes(proj.root)
        if dirty:
            sys.exit("uncommitted changes; commit or stash them first (including orchestrator/SPEC.md), "
                     "on the branch you want the work on:\n  " + "\n  ".join(dirty[:20]))
    check_standards_at_start(proj)
    if proj.state["status"] == "new":
        line, suggest = critique_status(proj)
        if suggest:
            log(f"spec critique: {line}. An adversarial read of SPEC.md before a run catches "
                f"wrong paths and hidden traps: `orchestrate.py critique {proj.root}` "
                "(README \"Spec critique\"). Starting anyway.")
    proj.out.mkdir(parents=True, exist_ok=True)

    def on_term(signum, frame):
        proj.event(f"stopped by signal {signum}; rerun `run` to resume")
        sys.exit(1)
    signal.signal(signal.SIGTERM, on_term)

    with Lock(proj):
        try:
            run_loop(proj)
        except KeyboardInterrupt:
            proj.event("interrupted; rerun `run` to resume from this phase")
        except SystemExit:
            raise
        except Exception as e:
            proj.event(f"crashed: {e!r}")
            notify(proj, "crashed", f"{e!r}\n\nRerun `run` to resume.\n\n{digest_text(proj)}")
            raise


def check_standards_at_start(proj):
    setting = tristate(proj.cfg.get("code_standards", "auto"))
    if setting is False:
        return
    state, reasons = inspect_code_standards(proj.root)
    if setting is True and state not in ("adopted", "greenfield"):
        sys.exit(f"code_standards is true but {CS_PACKAGE} is not set up here ({state}: "
                 + "; ".join(reasons) + "). Run `init` to adopt it, adopt it by hand, or set "
                 f"\"code_standards\" to \"auto\" or false in {ORCH_DIR}/config.json.")
    if state == "conflict":
        proj.event(f"{CS_PACKAGE} not enforced: existing tooling could clash ("
                   + "; ".join(reasons) + "). Adopt it by hand or set code_standards: false.")
    elif state == "adopted":
        log(f"{CS_PACKAGE} is enforced: `{standards_cmd(proj)}` runs as part of verify")


# ---------------------------------------------------------------- spec critique

CRITIQUE_SETTINGS = json.dumps({"permissions": {"allow": ["command(*)"]},
                                "enableTerminalSandbox": True})
SANDBOX_FAILED = re.compile(r"sandbox[^\n]{0,80}\b(unavailable|not available|not supported|"
                            r"disabled|failed|could not|cannot)\b|\bbwrap:|sandbox-exec:", re.I)
FINDING_RE = re.compile(r"(?im)^(?:#{1,6}|[-*]|\d+\.)\s*\**C-(\d+)\b[^\n]*?\b(blocker|major|minor)\b")
VERDICT_RE = re.compile(r"(?im)^\s*(?:#{1,6}\s*|\*\*)verdict\b")
SANDBOX_TERMINAL = (
    "TERMINAL: your terminal runs in a sandbox without network access. You may run read-only "
    "terminal commands, pipes included (git, ls, grep, find without -exec or -delete, wc, ...), "
    "to search and measure the code. Don't run anything that writes, installs or builds, and "
    "no git command that changes the working tree, the index or any branch.")
NO_TERMINAL = ("TERMINAL: you have no terminal in this session. Use your file-reading and "
               "search tools, which also search the whole repository.")


def os_sandbox_present():
    """Whether the OS facility a terminal sandbox needs exists (macOS sandbox-exec, Linux
    bubblewrap). Without it, a sandboxed agent may run commands unconfined."""
    if sys.platform == "darwin":
        return Path("/usr/bin/sandbox-exec").exists()
    if sys.platform.startswith("linux"):
        return shutil.which("bwrap") is not None
    return False


def sandbox_unusable(proj):
    """Why critique_cmd (any command, in agy's sandbox) can't be used here, or None."""
    if not proj.cfg.get("critique_sandbox", True):
        return "critique_sandbox is false"
    if proj.cfg.get("read_dirs"):
        # --add-dir would add folders to the sandbox's workspace that the backup doesn't cover
        return "read_dirs are set, and the sandbox could write to them"
    if not os_sandbox_present():
        return "no OS sandbox found (sandbox-exec / bwrap)"
    return None


def critique_plan(proj, agent, sandbox=True):
    """(base command, settings, terminal text, note) for a critique by agent, or
    (None, reason, None, None). sandbox=False skips critique_cmd."""
    spec = proj.cfg["agents"].get(agent) or {}
    crit, note = spec.get("critique_cmd"), None
    for key, c in (("critique_cmd", crit), ("review_cmd", spec.get("review_cmd"))):
        joined = " ".join(c or [])
        if c and ("--dangerously-skip-permissions" in c or (
                ("{critique_settings}" in joined or "command(*)" in joined) and "--sandbox" not in c)):
            return None, f"its {key} allows every command without --sandbox", None, None
    if crit and "--sandbox" in crit:  # any command, confined to the sandbox
        why = "a sandbox failed earlier" if not sandbox else sandbox_unusable(proj)
        if not why:
            return crit, CRITIQUE_SETTINGS, SANDBOX_TERMINAL, None
        crit, note = None, f"{agent}: allow list instead of the sandbox ({why})"
    cmd = crit or spec.get("review_cmd")  # a critique_cmd without --sandbox: read-only, like review_cmd
    if not cmd:
        return None, "it has no read-only critique_cmd or review_cmd", None, None
    if any("{review_settings}" in c for c in cmd):
        cmds = list(proj.cfg.get("review_allow_commands") or [])  # never the verify command
        return cmd, allow_settings(cmds), allowlist_terminal(cmds), note
    return cmd, None, NO_TERMINAL, note


BACKUP_MAX_BYTES = 20 * 1024 * 1024  # per file; bigger untracked files aren't backed up
BACKUPS_KEPT = 5


def backup_uncommitted(proj, state, dest):
    """Copy the uncommitted and untracked files (state from work_state) into dest. Returns
    what wasn't copied: files over BACKUP_MAX_BYTES, and nested repositories."""
    skipped = []
    for rel in state:
        f = proj.root / rel.rstrip("/")
        if rel.startswith(":") or not (f.is_symlink() or f.exists()):
            continue
        if f.is_dir() and not f.is_symlink():
            skipped.append(rel)
            continue
        try:
            if not f.is_symlink() and f.stat().st_size > BACKUP_MAX_BYTES:
                skipped.append(rel)
                continue
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dest / rel, follow_symlinks=False)
        except OSError:
            skipped.append(rel)
    return skipped


def prune_backups(folder):
    old = sorted(p for p in folder.iterdir() if p.is_dir())[:-BACKUPS_KEPT] if folder.is_dir() else []
    for p in old:
        shutil.rmtree(p, ignore_errors=True)


def guarded_extras(proj):
    """Files outside git status that a command in the project could change to effect: Claude's
    local settings, the repository's git config, and its hooks (run by later git commands)."""
    out = {}
    paths = [proj.root / ".claude" / "settings.local.json"]
    for name in ("config", "hooks"):
        g = git(proj.root, "rev-parse", "--git-path", name).stdout.strip()
        if g:
            paths.append(Path(g) if os.path.isabs(g) else proj.root / g)
    for p in paths:
        files = sorted(x for x in p.rglob("*") if x.is_file()) if p.is_dir() else [p]
        for f in files:
            out[f":{proj.rel(f)}"] = file_digest(f)
    return out


def critique_state(proj):
    return {**work_state(proj, exclude=STATE_DIR), **guarded_extras(proj)}


def changed_paths(before, after):
    return sorted(("HEAD (the current commit or branch)" if k == ":head" else k.lstrip(":"))
                  for k in set(before) | set(after) if before.get(k) != after.get(k))


def critique_result(proj, output, code, meta):
    """(critique text, None) or (None, why it failed)."""
    text = (meta.get("response") if meta else output) or ""
    diag = diagnostics(output, meta)
    if code == -9:  # stopped by the orchestrator, whatever the last output mentions
        return None, "timed out" if TIMEOUT_MARK in output else "stopped: no activity"
    if meta.get("denied"):
        return None, denied_text(meta)
    if was_refused(diag):
        return None, "a command was refused (headless mode cannot prompt for permission)"
    kind = classify_failure(proj, diag, code)
    if kind == "limit":
        return None, "usage limit reached"
    if kind == "auth":
        return None, "not logged in"
    if not text.strip():
        return None, f"empty response (exit {code})"
    if kind == "error":
        return None, f"exit {code}"
    if not VERDICT_RE.search(text):
        return None, "no verdict: the critique looks unfinished"
    return text.strip() + "\n", None


def count_findings(text):
    found = {}
    for num, sev in FINDING_RE.findall(text):
        found.setdefault(int(num), sev.lower())
    return {sev: list(found.values()).count(sev) for sev in ("blocker", "major", "minor")}


def critique_agents(proj, first):
    """first, then its stand-ins; "@other" is the other role's agent from first's point of view."""
    roles = proj.cfg["roles"]
    role = "builder" if first == roles.get("builder") and first != roles.get("reviewer") else "reviewer"
    chain = [first] + fallback_chain(proj, first, role)
    return [a for a in dict.fromkeys(chain) if a in proj.cfg["agents"]]


RETRY_NOTE = ("NOTE: your previous attempt at this critique failed ({why}). {advice} Finish with "
              "the full critique in the shape asked for.\n\n")
RETRY_ADVICE = {
    "allow": ("Run one simple terminal command at a time, only those allowed above, with glob "
              "paths in single quotes; use your file-reading and search tools for everything else."),
    "sandbox": "Run read-only commands only, and keep within this folder.",
    "none": "Use only your file-reading and search tools.",
}
FATAL = ("usage limit reached", "not logged in")


def cmd_critique(args):
    load_secrets()  # so child_env also removes the orchestrator's own secrets
    proj = Project(args.project)
    if not (proj.dir / "SPEC.md").exists():
        sys.exit(f"no {ORCH_DIR}/SPEC.md in {proj.root}")
    if not in_git_repo(proj.root):
        sys.exit(f"{proj.root} is not a git repository")
    pid = running_pid(proj.sd)
    if pid:
        sys.exit(f"a run (pid {pid}) is in progress on this project; critique the spec "
                 "before starting a run, not during one")
    first = args.agent or proj.cfg.get("critique_agent") or proj.cfg["roles"]["reviewer"]
    if first not in proj.cfg["agents"]:
        sys.exit(f"unknown agent {first!r}; agents: {', '.join(proj.cfg['agents'])}")
    failed = [f"{a}: not installed" for a in critique_agents(proj, first) if not agent_installed(proj, a)]
    agents = [a for a in critique_agents(proj, first) if agent_installed(proj, a)]
    if not agents:
        sys.exit("critique: no agent installed (" + "; ".join(failed) + ")")
    standards = ""
    if standards_enforced(proj):
        standards = (f"CODE STANDARDS: this project enforces {CS_PACKAGE} (rules and configs "
                     f"under .standards/ and {PROTECTED_CONFIGS}; `{standards_cmd(proj)}` must "
                     "pass). Requirements that would need those rules weakened are a finding.")
    prompt = render("critique.md", directive=proj.cfg.get("directive") or "", standards=standards)
    exclude_local_files(proj.root)  # the reports and logs below stay out of git
    proj.logs.mkdir(parents=True, exist_ok=True)
    ensure_claude_settings(proj, record=False)
    digest = spec_sha(proj)  # the spec as critiqued, before any agent could touch it
    before = critique_state(proj)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = proj.sd / "critique-backup" / stamp
    skipped = backup_uncommitted(proj, before, backup)
    done, changed = False, []
    try:
        for agent in agents:
            sandbox, why, logged = True, None, set()
            for attempt in (1, 2):
                base, settings, terminal, plan_note = critique_plan(proj, agent, sandbox)
                if base is None:
                    failed.append(f"{agent}: skipped, {settings}")
                    break
                if plan_note and plan_note not in logged:
                    log(plan_note)
                    logged.add(plan_note)
                mode = ("sandbox" if settings == CRITIQUE_SETTINGS else "allow" if settings else "none")
                note = RETRY_NOTE.format(why=why, advice=RETRY_ADVICE[mode]) if why else ""
                text, why = critique_attempt(proj, agent, base, settings,
                                             note + prompt.replace(TERMINAL_SLOT, terminal), stamp)
                if text:
                    finish_critique(proj, agent, text, failed, digest, stamp)
                    done = True
                    break
                failed.append(f"{agent} (attempt {attempt}): {why}")
                log(f"{agent} critique failed: {why}")
                changed = changed_paths(before, critique_state(proj))
                if changed or why in FATAL:
                    break  # a changed project isn't critiqued again; see the warning
                if why == SANDBOX_BROKEN:
                    sandbox = False  # retry with the allow list, never unconfined
            if done or changed:
                break
    finally:
        changed = changed_paths(before, critique_state(proj))
        if not changed:
            shutil.rmtree(backup, ignore_errors=True)
        prune_backups(backup.parent)
    if changed:
        kept = backup.exists()
        sys.exit("WARNING: the project changed during the critique: " + ", ".join(changed[:20])
                 + (f" (+{len(changed) - 20} more)" if len(changed) > 20 else "") + ".\n"
                 + (f"Your uncommitted files as they were before it are in {proj.rel(backup)}. "
                    if kept else "No uncommitted files were backed up. " if skipped else
                    "There were no uncommitted files to back up. ")
                 + (f"Too large or not files, so not backed up: {', '.join(skipped)}. "
                    if skipped else "")
                 + "Check `git status` and `git diff`."
                 + ("" if done else "\nNo critique was written: " + "; ".join(failed)))
    if not done:
        sys.exit("critique failed; no agent produced one:\n  " + "\n  ".join(failed))


SANDBOX_BROKEN = "the agent reported its sandbox unusable"


def critique_attempt(proj, agent, base, settings, prompt, stamp):
    if settings != CRITIQUE_SETTINGS:
        base = with_read_dirs(proj, agent, base)  # never into the any-command sandbox
    cmd = [c.replace("{critique_settings}", settings or "").replace(
        "{review_settings}", settings or "").replace("{prompt}", prompt) for c in base]
    use_stdin = not any("{prompt}" in c for c in base)
    logfile = proj.logs / f"critique-{agent}-{stamp}-{dt.datetime.now():%H%M%S-%f}.log"
    log(f"critiquing the spec with {agent} (log: {proj.rel(logfile)})")
    output, code, _ = exec_agent(proj, agent, base, cmd, prompt, use_stdin, logfile, proj.root)
    output, meta = unwrap_output(output)
    if meta:
        with open(logfile, "a") as lf:
            lf.write(f"\n--- RESULT (from the JSON output) ---\n{output}\n")
        if meta.get("is_error") and code == 0:
            code = 1
    if settings == CRITIQUE_SETTINGS and (meta.get("sandbox_failed")
                                          or SANDBOX_FAILED.search(diagnostics(output, meta))):
        return None, SANDBOX_BROKEN
    return critique_result(proj, output, code, meta)


def spec_sha(proj):
    return hashlib.sha256((proj.dir / "SPEC.md").read_bytes()).hexdigest()


def critique_record_path(proj):
    return proj.sd / "critique-last.json"


def critique_status(proj):
    """One line on the spec's last critique, and whether the spec changed since; and whether
    a critique would be worth suggesting (never critiqued, or changed since)."""
    try:
        rec = json.loads(critique_record_path(proj).read_text())
        when, report, digest = ts(float(rec["t"])), rec["report"], rec["spec_sha"]
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return "never run on this project (`critique` before a run)", True
    try:
        current = spec_sha(proj)
    except OSError:
        return f"last {when} ({report})", False
    if current != digest:
        return f"last {when} ({report}); SPEC.md has changed since", True
    return f"last {when} ({report}); SPEC.md unchanged since", False


def finish_critique(proj, agent, text, failed, digest, stamp):
    out = proj.sd / f"spec-critique-{agent}-{stamp}.md"
    note = (f"_Critique by {agent}, after: {'; '.join(failed)}._\n\n" if failed else "")
    out.write_text(note + text)
    critique_record_path(proj).write_text(json.dumps(
        {"t": now(), "report": proj.rel(out), "agent": agent, "spec_sha": digest}))
    counts = count_findings(text)
    print(f"spec critique by {agent}: {proj.rel(out)}")
    if failed:
        print("  (after: " + "; ".join(failed) + ")")
    print("  findings: " + ", ".join(f"{n} {sev}" for sev, n in counts.items()))


def cmd_status(args):
    proj = Project(args.project)
    print(digest_text(proj))
    usage = usage_summary(proj)
    if usage:
        print("\n" + usage)


def critique_line(proj):
    first = proj.cfg.get("critique_agent") or proj.cfg["roles"]["reviewer"]
    bits = []
    for a in critique_agents(proj, first):
        if not agent_installed(proj, a):
            continue
        base, settings, _, note = critique_plan(proj, a)
        if base is None:
            how = "skipped: " + settings
        elif settings == CRITIQUE_SETTINGS:
            how = "terminal sandbox, any command"
        elif settings:
            how = "allow list" + (f": {sandbox_unusable(proj)}" if note else "")
        else:
            how = "read-only tools"
        bits.append(f"{a} ({how})")
    return "spec critique (`critique`): " + (" -> ".join(bits) or "no agent installed")


def doctor_text(proj):
    """What the orchestrator will do for this project, so nothing is silently missing."""
    cfg, root, lines = proj.cfg, proj.root, []
    lim = proj.state.get("limited_until") or {}

    def agent_line(role):
        a = cfg["roles"][role]
        bits = [a + ("" if agent_installed(proj, a) else " (NOT INSTALLED)")]
        if lim.get(a, 0) > now():
            bits.append(f"limited until {ts(lim[a])}")
        chain = fallback_chain(proj, a, role) if cfg.get("fallback_on_limit") else []
        bits.append("stand-ins: " + (" -> ".join(chain) if chain else "none"))
        spec = cfg["agents"].get(a, {})
        light = "fix_cmd" if role == "builder" else "followup_review_cmd"
        if spec.get(light):
            bits.append("lighter model for " + ("fix passes" if role == "builder" else "follow-up reviews"))
        if spec.get("progress_output") and cfg.get("agent_idle_minutes"):
            bits.append(f"stopped after {cfg['agent_idle_minutes']} min without output")
            cmds = [spec.get(k) for k in ("cmd", "review_cmd", "fix_cmd", "followup_review_cmd",
                                          "critique_cmd")]
            if any(c and c[0] == "agy" and "stream-json" not in c for c in cmds):
                bits.append("WARNING: an agy command lacks --output-format stream-json, so tool "
                            "calls print nothing and a busy agent can look idle")
        return f"{role}: " + "; ".join(bits)

    lines += [agent_line("builder"), agent_line("reviewer"), critique_line(proj),
              "spec critique: " + critique_status(proj)[0]]
    if cfg.get("resume_builder_session"):
        lines.append("fix passes resume the builder's session (agents with resume_args)")
    vc = verify_cmd(proj)
    lines.append(f"verify: {verify_desc(proj)}")
    runners = checks.runners_in(checks.expand_scripts(vc, root)) if vc else []
    lines.append("test runners seen in verify: " + (", ".join(runners) or
                 ("none recognised" if vc else "(verify command not chosen yet)")))
    tr = cfg.get("test_reports", "auto")
    lines.append("failed-test list: " + ("verify's text output only" if tr is False else
                 f"reports matching {tr}, else the text output" if tr != "auto" else
                 "test reports written during verify (JUnit XML, jest/vitest or Playwright "
                 "JSON) if any, else the text output"))
    rr = cfg.get("rerun_failed_cmd", "auto")
    if not rr:
        lines.append("rerun of failed tests: off")
    elif rr == "auto":
        ok = [r for r in runners if r in ("playwright", "vitest", "jest", "pytest")]
        no = [r for r in runners if r not in ok]
        lines.append(f"rerun of failed tests (up to {cfg.get('rerun_max_failures')}): "
                     + (f"automatic for {', '.join(ok)}" if ok else "no supported runner seen")
                     + (f"; not for {', '.join(no)} (set rerun_failed_cmd)" if no else ""))
    else:
        lines.append(f"rerun of failed tests: `{rr}`")
    lines.append("autofix after a failed verify: " + (f"`{cfg['autofix_cmd']}`" if cfg.get("autofix_cmd") else "off"))
    lines.append("review before verify: " + review_first_desc(proj))
    cs = tristate(cfg.get("code_standards", "auto"))
    lines.append(f"code standards: {'off' if cs is False else inspect_code_standards(root)[0]}")
    lines.append("reviewer gets: the diff, protected-config changes"
                 + (f" ({len(protected_paths(proj))} paths)" if protected_paths(proj) else " (none configured)")
                 + ", files that grew")
    covset = cfg.get("coverage_report", "auto")
    if covset is False:
        lines.append("coverage of changed lines: off")
    else:
        configured = None if covset == "auto" else ([covset] if isinstance(covset, str) else covset)
        found = checks.find_coverage(root, 0, configured)
        lines.append("coverage of changed lines: " + (
            f"report found ({', '.join(proj.rel(f) for f in found[:2])}); used when verify rewrites it"
            if found else "no coverage report found; have verify write one (lcov, istanbul JSON, "
                          "Cobertura, coverage.py JSON, Go coverprofile)")
            + (f"; produced by `{cfg['coverage_cmd']}`" if cfg.get("coverage_cmd") else "")
            + ("; reviews before verify don't see it (set coverage_cmd for that)"
               if review_first(proj) and not cfg.get("coverage_cmd") else ""))
    if cfg.get("review_auto_checks"):
        lines.append("gitleaks: " + ("on" if shutil.which("gitleaks") else "not installed"))
        sg = next((c for c in SEMGREP_CONFIGS if (root / c).exists()), None)
        lines.append("semgrep: " + ("on (" + sg + ")" if sg and shutil.which("semgrep") else
                                    "no project config" if shutil.which("semgrep") else "not installed"))
        audits = [cmd for lockfile, tool, cmd in LOCKFILE_AUDITS
                  if (root / lockfile).exists() and shutil.which(tool)]
        lines.append("dependency audit when the lockfile changes: " + (", ".join(audits) or "none applicable"))
    else:
        lines.append("gitleaks / semgrep / audit: off (review_auto_checks)")
    rc = cfg.get("review_checks") or []
    lines.append(f"review_checks: {len(rc)} configured" if rc else "review_checks: none")
    fc = cfg.get("final_checks") or []
    lines.append(f"final_checks: {len(fc)} configured" if fc else "final_checks: none")
    lines += security_lines(proj)
    return "\n".join("  " + l for l in lines)


# Where credentials commonly live in a home folder: (path, what to look for). None means the
# file existing is enough; a string means it must contain that text; "dir" means a non-empty
# folder; "ssh" means files that start like a private key.
CREDENTIAL_FILES = [
    (".ssh", "ssh"), (".aws/credentials", None), (".aws/sso/cache", "dir"),
    (".config/gh/hosts.yml", "oauth_token"), (".netrc", None), (".git-credentials", None),
    (".npmrc", ("_authToken", "_auth=", "_password=")), (".yarnrc.yml", "npmAuthToken"),
    (".docker/config.json", ('"auth"', "identitytoken", "registrytoken")),
    (".kube/config", None), (".config/gcloud/application_default_credentials.json", None),
    (".config/gcloud/credentials.db", None), (".azure/msal_token_cache.json", None),
    (".pypirc", "password"), (".cargo/credentials.toml", None), (".gem/credentials", None),
    (".gnupg/private-keys-v1.d", "dir"), (".pgpass", None), (".my.cnf", "password"),
    (".terraform.d/credentials.tfrc.json", None), (".composer/auth.json", None),
    (".config/glab-cli/config.yml", "token"), (".fly/config.yml", "access_token"),
    (".supabase/access-token", None),
]
BROWSER_PROFILES = ["Library/Application Support/Google/Chrome", "Library/Application Support/Arc",
                    "Library/Application Support/BraveSoftware", "Library/Application Support/Firefox",
                    "Library/Application Support/Microsoft Edge", "Library/Safari",
                    ".config/google-chrome", ".mozilla/firefox"]


def holds_credentials(p, what):
    try:
        if what is None:
            return p.is_file()
        if what == "dir":
            return p.is_dir() and any(p.iterdir())
        if what == "ssh":
            n = 0
            for f in p.iterdir():
                if f.is_file() and not f.name.endswith(".pub"):
                    with open(f, "rb") as fh:
                        n += fh.read(64).startswith(b"-----BEGIN ")
            return n
        text = p.read_text(errors="replace")
        return any(m in text for m in ((what,) if isinstance(what, str) else what))
    except OSError:
        return False


def readable_credentials(home):
    found = []
    for rel_path, what in CREDENTIAL_FILES:
        p = home / rel_path
        if not p.exists() or not os.access(p, os.R_OK):
            continue
        hit = holds_credentials(p, what)
        if hit:
            found.append(f"~/{rel_path}" + (f" ({hit} private key(s))" if what == "ssh" else ""))
    browsers = [b.split("/")[-1] for b in BROWSER_PROFILES
                if (home / b).is_dir() and os.access(home / b, os.R_OK)]
    if browsers:
        found.append("browser profiles (cookies, sessions): " + ", ".join(browsers))
    return found


def project_secrets(root):
    """.env files in the project, and credentials written into its git remote URLs."""
    found = [f.name for f in sorted(root.glob(".env*")) if f.is_file()
             and not f.name.endswith((".example", ".sample", ".template"))]
    try:
        if re.search(r"://[^/@\s:]+:[^/@\s]+@", (root / ".git" / "config").read_text()):
            found.append(".git/config (a remote URL with a password or token)")
    except OSError:
        pass
    return found


def readable_other_homes(home, base=None):
    """Other users' home folders this user can open (macOS gives every standard user the
    'staff' group, and homes are group-readable by default)."""
    out = []
    base = base or (Path("/Users") if sys.platform == "darwin" else home.parent)
    try:
        users = [d for d in base.iterdir() if d.is_dir() and d.resolve() != home.resolve()
                 and d.name not in ("Shared", "Guest") and not d.name.startswith(".")]
    except OSError:
        return out
    for d in users:
        try:
            next(iter(d.iterdir()), None)
            out.append(str(d))
        except OSError:
            if os.access(d, os.X_OK):  # can't list it, but known paths inside still open
                out.append(f"{d} (enter only)")
    return out


def current_user():
    try:
        import pwd
        e = pwd.getpwuid(os.getuid())
        return e.pw_name, Path(e.pw_dir)
    except (ImportError, KeyError):
        return os.environ.get("USER") or "?", Path.home()


def security_lines(proj, home=None, users_dir=None):
    """What an agent running for this project could reach. Agents run as this user, so
    whatever is listed here is readable by them, and by anything that injects instructions
    into what they read."""
    cfg = proj.cfg
    user, real_home = current_user()
    home = home or real_home
    lines = [f"security (agents run as user {user}; README 'Security'):"]
    creds = readable_credentials(home)
    lines.append("  credentials agents can read: " + ("; ".join(creds) if creds else "none found"))
    if sys.platform == "darwin":
        lines.append("  (not checked: the login Keychain, where git and gh may keep tokens; "
                     "agents can ask it for them)")
    if SECRETS_FILE.exists():
        lines.append(f"  orchestrator mail secret: {SECRETS_FILE} is readable by agents (Claude's "
                     "deny rule covers only its Read tool); use a dedicated bot mail account")
    local = project_secrets(proj.root)
    if local:
        lines.append("  secrets in the project: " + ", ".join(local))
    others = readable_other_homes(home, users_dir)
    if others:
        lines.append("  other users' home folders agents can open: " + ", ".join(others))
    try:
        repos = sum(1 for d in proj.root.parent.iterdir()
                    if d != proj.root and (d / ".git").exists() and os.access(d, os.R_OK))
    except OSError:
        repos = 0
    if repos:
        lines.append(f"  other git repos next to this one that agents can read and change: {repos}")
    if cfg.get("scrub_env", True):
        gone = scrubbed_names(proj)
        lines.append("  secret-looking environment variables removed (each agent keeps its own "
                     "auth_env; verify gets none): "
                     + (", ".join(gone) if gone else "none present")
                     + (f"; passed through: {', '.join(cfg['env_passthrough'])}"
                        if cfg.get("env_passthrough") else ""))
    else:
        lines.append("  WARNING: environment passed to agents unfiltered (scrub_env is off)")
    lines.append("  git push from agents and verify: " + (
        "blocked (gh's stored login hidden too)" if cfg.get("block_git_push", True) else
        "WARNING: allowed (block_git_push is off)"))
    used = {cfg["roles"].get("builder"), cfg["roles"].get("reviewer")}
    if any(cfg["agents"].get(a, {}).get("cmd", [""])[0] == "claude" for a in used if a):
        lines.append(f"  Claude deny rules: {len(cfg.get('deny_rules') or [])} (they cover "
                     "Claude's own tools, not commands it runs in a shell); agy has none")
    exposed = bool(creds or others or repos or local)
    lines.append("  isolation: " + (
        "none. Agents can reach what is listed above; consider a dedicated user "
        "(README 'Security')" if exposed else
        "nothing sensitive found for this user, which is what a dedicated user should look like"))
    return lines


def cmd_doctor(args):
    proj = Project(args.project)
    print(f"dev-orchestrator for {proj.root}:\n{doctor_text(proj)}")


def cmd_digest(args):
    load_secrets()
    maybe_digest(Project(args.project), force=True)


def cmd_notify_test(args):
    load_secrets()
    proj = Project(args.project)
    notify(proj, "test notification", "If you can read this, notifications work.")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("init", cmd_init), ("run", cmd_run), ("status", cmd_status),
                     ("doctor", cmd_doctor), ("digest", cmd_digest),
                     ("notify-test", cmd_notify_test), ("critique", cmd_critique)):
        p = sub.add_parser(name)
        p.add_argument("project")
        if name == "init":
            p.add_argument("--builder", help="agent that implements and fixes (default: claude)")
            p.add_argument("--reviewer", help="agent that does the adversarial review (default: agy)")
            p.add_argument("--no-standards", action="store_true",
                           help=f"don't adopt {CS_PACKAGE} in a JS/TS project")
        if name == "critique":
            p.add_argument("--agent", help="agent to critique with (default: critique_agent, "
                           "else the reviewer); others stand in if it fails")
        if name == "run":
            p.add_argument("--reset", action="store_true", help="discard state and start over")
        p.set_defaults(fn=fn)
    args = ap.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
