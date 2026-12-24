#!/usr/bin/env python3
"""Scripted stand-in for a coding agent CLI.
usage: fake_agent.py <name> <prompt>
Reads .fake/<name>.json (a list of steps) from the cwd, or from $FAKE_AGENT_DIR; each call
consumes the next step:
  {"exit": 0, "say": "text", "report": {...}, "write": {"path": "content"},
   "sleep": secs, "ticks": [every_secs, count],  (ticks print agy-style stream events)
   "read": ["path"],  (contents appended to .fake/<name>.reads)
   "agy_result": {...}}  (printed as an agy stream-json result event, after "say")
Every prompt is appended to .fake/<name>.prompts, and the cwd and arguments to
.fake/<name>.calls, for assertions.
"""
import json, os, re, sys
from pathlib import Path

name, prompt = sys.argv[1], sys.argv[2]
mode = sys.argv[3] if len(sys.argv) > 3 else "rw"
d = Path(os.environ.get("FAKE_AGENT_DIR") or ".fake")
plan = json.loads((d / f"{name}.json").read_text())
n_file = d / f"{name}.n"
n = int(n_file.read_text()) if n_file.exists() else 0
n_file.write_text(str(n + 1))
with open(d / f"{name}.prompts", "a") as f:
    f.write(f"\n=====CALL {n} MODE={mode}=====\n{prompt}")
step = plan[min(n, len(plan) - 1)]
with open(d / f"{name}.calls", "a") as f:
    f.write(json.dumps({"cwd": os.getcwd(), "argv": sys.argv[3:]}) + "\n")
for p in step.get("read", []):
    with open(d / f"{name}.reads", "a") as f:
        f.write(f"{p}: {Path(p).read_text() if Path(p).exists() else '(missing)'}\n")
for p, content in step.get("write", {}).items():
    Path(p).parent.mkdir(parents=True, exist_ok=True)
    Path(p).write_text(content)
if "sleep" in step:
    import time
    print("working...", flush=True)
    time.sleep(step["sleep"])
if "ticks" in step:
    import time
    every, count = step["ticks"]
    for i in range(count):
        print(json.dumps({"event": "step_update", "step_update": {
            "step_index": i, "state": "DONE", "step_type": "tool", "tool_name": "edit_file"}}),
            flush=True)
        time.sleep(every)
say = step.get("say", "ok")
if "report" in step:
    m = re.search(r"report to `(orchestrator/local/out/[^`]+\.json)`", prompt)
    if m:
        Path(m.group(1)).write_text(json.dumps(step["report"]))
    else:  # read-only reviewer: report goes to stdout
        say += "\n```json\n" + json.dumps(step["report"]) + "\n```"
print(say)
if "agy_result" in step:
    print(json.dumps({"event": "result", "result": step["agy_result"]}))
sys.exit(step.get("exit", 0))
