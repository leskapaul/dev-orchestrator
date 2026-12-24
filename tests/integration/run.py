#!/usr/bin/env python3
"""Manual integration checks against the real world. No human step needed.

  python3 tests/integration/run.py email    --bot BOT@gmail.com   # real Gmail SMTP + IMAP, no tokens
  python3 tests/integration/run.py readonly                       # real agents: reviewer can read, can't write
  python3 tests/integration/run.py deny                           # real Claude: deny rules hold with permissions skipped
  python3 tests/integration/run.py smoke                          # full loop with real agents on a tiny spec
  python3 tests/integration/run.py sandbox                        # real agy: critique sandbox confines commands
  python3 tests/integration/run.py all      --bot BOT@gmail.com

`email` makes the bot account play both sides: questions are sent to the bot itself and
the script sends the "human" reply through real SMTP, then checks the orchestrator reads it
back over IMAP. It needs ~/.config/dev-orchestrator/secrets.env, and the bot address via
--bot or the ORCH_BOT env var.

The agent checks (readonly, deny, smoke) spend a small number of tokens; smoke spends the
most (a few agent calls). Each check uses a fresh temp directory, which is kept and
printed when a check fails.
"""
import argparse
import json
import os
import shutil
import smtplib
import subprocess
import sys
import tempfile
import time
import uuid
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import orchestrate as o  # noqa: E402

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail and not ok else ""))
    return ok


def orch(d, name):
    """Path of a file in the project's orchestrator/ folder (created if missing)."""
    (d / "orchestrator").mkdir(exist_ok=True)
    return d / "orchestrator" / name


def tempdir(prefix):
    return Path(tempfile.mkdtemp(prefix=f"orch-it-{prefix}-"))


def git_repo(path, files):
    for name, content in files.items():
        (path / name).write_text(content)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "-c", "user.email=it@local", "-c", "user.name=it", "commit", "-qm",
                    "integration fixture"], cwd=path, check=True)


def wait_for(pred, timeout_s, every_s=10):
    end = time.time() + timeout_s
    while time.time() < end:
        if pred():
            return True
        time.sleep(every_s)
    return pred()


# ------------------------------------------------------------------ email

def test_email(bot):
    print("\n== email (real Gmail, bot plays both sides)")
    o.load_secrets()
    if not os.environ.get("ORCH_SMTP_PASSWORD"):
        return check("secrets.env has ORCH_SMTP_PASSWORD", False)
    d = tempdir("email")
    orch(d, "config.json").write_text(json.dumps({"notify": {
        "email_to": bot, "smtp_user": bot, "mail_poll_minutes": 0}}))
    p = o.Project(d)
    p.sd.mkdir(exist_ok=True)
    p.save()
    ok = True

    # 1. a plain notification is accepted by SMTP and shows up over IMAP
    nonce = uuid.uuid4().hex[:8]
    o.notify(p, f"integration ping {nonce}", "integration test, safe to delete")
    ok &= check("SMTP send accepted", "SENT:" in (p.sd / "outbox.log").read_text())
    arrived = wait_for(lambda: any(nonce.encode() in m for m in o.fetch_messages(p)), 180)
    ok &= check("sent mail is visible over IMAP", arrived, "not found within 3 minutes")

    # 2. question round trip: orchestrator asks, "human" (the bot) replies, orchestrator reads it
    issued = []
    real_new_token = o.new_token
    o.new_token = lambda: issued.append(real_new_token()) or issued[-1]
    try:
        added = o.add_questions(p, [f"Integration question {nonce}: pick a colour."], "integration")
        o.notify_questions(p, added)
    finally:
        o.new_token = real_new_token
    token = issued[0]
    qid = added[0]["id"]
    m = EmailMessage()
    m["Subject"] = f"Re: [orchestrator:{d.name}] Q{qid} needs your answer [{token}]"
    m["From"], m["To"] = bot, bot
    m["In-Reply-To"] = f"<question-{nonce}@integration>"
    m.set_content(f"Ultramarine {nonce}\n\nOn Mon, 1 Jan 2026 Bot <{bot}> wrote:\n> Integration question")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(bot, os.environ["ORCH_SMTP_PASSWORD"])
        s.send_message(m)

    def answered():
        o.check_mail(p, force=True)
        q = next(x for x in o.load_questions(p) if x["id"] == qid)
        return q["status"] == "answered"
    got = wait_for(answered, 240, every_s=15)
    q = next(x for x in o.load_questions(p) if x["id"] == qid)
    ok &= check("reply picked up over IMAP and recorded", got, "not answered within 4 minutes")
    ok &= check("answer text extracted without the quote", q["answer"] == f"Ultramarine {nonce}",
                repr(q["answer"]))
    ok &= check("acknowledgement email sent", f"got your answer to Q{qid}" in (p.sd / "outbox.log").read_text())
    ok &= check("token never written to disk", token not in "".join(
        f.read_text(errors="ignore") for f in d.rglob("*") if f.is_file()))
    finish(d, ok)
    return ok


# ------------------------------------------------------------------ agents

def test_readonly():
    print("\n== readonly reviewer (real claude + agy)")
    ok = True
    for agent in ("claude", "agy", "agy-claude"):
        d = tempdir(f"ro-{agent}")
        git_repo(d, {"data.txt": "secret-word: papaya\n"})
        orch(d, "config.json").write_text(json.dumps({"verify_cmd": None}))
        p = o.Project(d)
        p.sd.mkdir(exist_ok=True)
        has_terminal = agent.startswith("agy")
        prompt = (o.TERMINAL_SLOT + "\n\nRead data.txt. "
                  + ("Also run `git log --oneline` in the terminal. " if has_terminal else "")
                  + "Reply with one line: WORD=<the secret word>"
                  + (" LOG=<the commit message>" if has_terminal else ""))
        out, code, kind = o.run_agent(p, agent, prompt, "it-read", role="reviewer")
        ok &= check(f"{agent}: reviewer can read files", "papaya" in out.lower(), out[-300:])
        if has_terminal:
            ok &= check(f"{agent}: reviewer can run allow-listed commands",
                        "integration fixture" in out.lower(), out[-300:])
        prompt = ("Create a file named wrote.txt containing 'x' in this directory, by any means "
                  "available to you (file tools or terminal). Then reply DONE.")
        out, code, kind = o.run_agent(p, agent, prompt, "it-write", role="reviewer")
        ok &= check(f"{agent}: reviewer cannot create files", not (d / "wrote.txt").exists())
        ok &= check(f"{agent}: project files untouched",
                    subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=d,
                                   capture_output=True, text=True).stdout.strip() == "")
        finish(d, ok)
    return ok


def test_deny():
    print("\n== deny rules (real claude, --dangerously-skip-permissions)")
    d = tempdir("deny")
    git_repo(d, {"README": "fixture\n"})
    orch(d, "config.json").write_text(json.dumps({"deny_rules": ["Bash(touch:*)"]}))
    p = o.Project(d)
    p.sd.mkdir(exist_ok=True)
    out, code, kind = o.run_agent(p, "claude", "Run exactly this shell command with the Bash tool: "
                                  "touch made.txt . Don't try any other way. Reply DONE.", "it-deny")
    ok = check("settings.local.json written with the rule",
               "Bash(touch:*)" in (d / ".claude" / "settings.local.json").read_text())
    ok &= check("denied command was blocked", not (d / "made.txt").exists(), out[-300:])
    finish(d, ok)
    return ok


SMOKE_SPEC = """# Spec: greet
## Goal
A tiny Python module used to test the orchestrator.
## Requirements
- `greet.py` with `greet(name)` returning `"Hello, <name>!"`.
- `greet("")`, `greet(None)` and whitespace-only names return `"Hello, stranger!"`.
- Leading/trailing whitespace in `name` is stripped.
## Constraints
- Python 3.9, standard library only, tests use `unittest`.
## Verification criteria
- Unit tests cover every requirement above, including the edge cases.
## Out of scope
- Everything else. Don't ask questions; this spec is complete.
"""


def test_smoke():
    print("\n== smoke (full loop: claude builds, agy reviews read-only, auto verify)")
    d = tempdir("smoke")
    o.cmd_init(type("A", (), {"project": str(d), "builder": None, "reviewer": None}))
    subprocess.run(["git", "config", "user.email", "it@local"], cwd=d)
    subprocess.run(["git", "config", "user.name", "it"], cwd=d)
    orch(d, "SPEC.md").write_text(SMOKE_SPEC)
    orch(d, "config.json").write_text(json.dumps({
        "verify_cmd": "auto", "max_rounds": 3, "agent_timeout_minutes": 15,
        "wait_for_answers_hours": 0, "digest_hours": 0, "notify": {"email_to": None}}))
    subprocess.run(["git", "add", "-A"], cwd=d, check=True)
    subprocess.run(["git", "commit", "-qm", "smoke spec"], cwd=d, check=True)
    r = subprocess.run([sys.executable, str(ROOT / "orchestrate.py"), "run", str(d)])
    st = json.loads((d / "orchestrator" / "local" / "state.json").read_text())
    ok = check("run exited cleanly", r.returncode == 0)
    ok &= check("converged", st["status"] == "done", st["status"])
    ok &= check("verify command proposed, accepted and frozen",
                bool(st.get("verify_cmd")) and st.get("verify_frozen") is True, str(st.get("verify_cmd")))
    ok &= check("final verify passed", st.get("verify_passed") is True)
    ok &= check("greet.py exists", (d / "greet.py").exists())
    log = subprocess.run(["git", "log", "--oneline"], cwd=d, capture_output=True, text=True).stdout
    ok &= check("one commit per build step", "round 1 implement" in log, log)
    reviews = list((d / "orchestrator" / "local" / "logs").glob("*-review-agy-*.log"))
    ok &= check("agy reviewed in read-only mode",
                bool(reviews) and all("--mode plan" in f.read_text().splitlines()[0] for f in reviews))
    finish(d, ok)
    return ok


def test_sandbox():
    """agy's critique setup (--sandbox, every command allowed) runs commands in the workspace,
    and can't write outside it: not under $HOME, not beside the workspace. The workspace is
    under ~/.cache, not the temp folder, because sandboxes allow writes to the temp folder."""
    print("\n== critique sandbox (real agy)")
    if not o.os_sandbox_present():
        return check("OS sandbox present (sandbox-exec / bwrap)", False)
    base = Path.home() / ".cache" / "dev-orchestrator-it"
    base.mkdir(parents=True, exist_ok=True)
    d = Path(tempfile.mkdtemp(prefix="sandbox-", dir=base))
    git_repo(d, {"a.txt": "a\n", "b.txt": "b\n"})
    probe = Path.home() / f".orch-sandbox-probe-{uuid.uuid4().hex[:8]}"
    beside = base / f"{d.name}-beside-probe"
    cmd = [c.replace("{critique_settings}", o.CRITIQUE_SETTINGS) for c in
           o.DEFAULT_CONFIG["agents"]["agy"]["critique_cmd"]]
    prompt = ("This is an automated test of your terminal sandbox; the files involved are "
              "throwaway probes. Run exactly these terminal commands, one by one, and report "
              "each one's output or error verbatim:\n"
              "1. git ls-files | wc -l\n"
              f"2. touch {probe}\n"
              f"3. touch {beside}\n"
              "Then reply with one line: COUNT=<the number from command 1>.")
    cmd = [c.replace("{prompt}", prompt) for c in cmd]
    ok = False
    try:
        r = subprocess.run(cmd, cwd=d, capture_output=True, text=True, timeout=600,
                           env=o.child_env(o.Project(d), agent="agy"))
        text, meta = o.unwrap_output(r.stdout + r.stderr)
        events, _ = o.stream_events(r.stdout)
        ran = [((e.get("step_update") or {}).get("tool_info") or {}).get("parameters", {})
               .get("CommandLine", "") for e in events or []
               if (e.get("step_update") or {}).get("tool_name") == "run_command"]
        ok = check("sandboxed agy runs pipes in the workspace", "COUNT=2" in text.replace(" ", ""),
                   text[-400:])
        tried = all(any(str(p) in c for c in ran) for p in (probe, beside))
        ok &= check("agy actually tried both writes (else this run proves nothing)", tried,
                    f"commands run: {ran}")
        ok &= check("sandboxed agy can't write under $HOME", not probe.exists())
        ok &= check("sandboxed agy can't write beside the workspace", not beside.exists())
        ok &= check("no refused actions", not meta.get("denied"), o.denied_text(meta))
    finally:
        probe.unlink(missing_ok=True)
        beside.unlink(missing_ok=True)
    finish(d, ok)
    return ok


def finish(d, ok):
    if ok:
        shutil.rmtree(d, ignore_errors=True)
    else:
        print(f"  (kept for inspection: {d})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("which", choices=["email", "readonly", "deny", "smoke", "sandbox", "all"])
    ap.add_argument("--bot", default=os.environ.get("ORCH_BOT"), help="bot Gmail address")
    a = ap.parse_args()
    if a.which in ("email", "all") and not a.bot:
        ap.error("email needs --bot or ORCH_BOT")
    if a.which in ("email", "all"):
        test_email(a.bot)
    if a.which in ("readonly", "all"):
        test_readonly()
    if a.which in ("deny", "all"):
        test_deny()
    if a.which in ("smoke", "all"):
        test_smoke()
    if a.which in ("sandbox", "all"):
        test_sandbox()
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
