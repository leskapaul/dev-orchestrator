# dev-orchestrator

A small driver that takes a spec and runs **build → verify → adversarial review → fix** until it
converges, with Claude Code as the builder and Antigravity (`agy`) as the reviewer by default.
Everything passes between agents as files. Ambiguous items go to you as questions; everything
else is fixed automatically. It emails you when limits hit, when it needs you, and on a schedule.

Standard library Python 3.9+, one file (`orchestrate.py`).

## How a run goes

```
round 1:  implement (builder) → verify (verify_cmd) → review (reviewer)
round n:  fix (builder, reads review + verify output + your answers) → verify → review
          (a failed verify skips the review: straight to the next fix pass)
stop when: review finds nothing actionable AND verify passes      → done
           review repeats an earlier set of findings              → stalled
           max_rounds reached                                     → capped
           an agent fails repeatedly                              → failed
```

The full verification runs once per round, in the verify step. Builders are told to run only
the tests and checks relevant to what they changed, and not the whole verify command (or the
code-standards gate) over and over: that duplicated the verify step and made long suites hit
`agent_timeout_minutes`. Whatever fails comes back to them in the next round. In the `auto`
round where the builder first sets up the verify command, it must still get that command
working.

Reviews are kept cheap in two more ways:
- **The reviewer is told what changed.** The first review gets the commit the run started from,
  the changed files and the diff (within `review_diff_max_lines` / `review_diff_max_chars`;
  otherwise just the file list). Later reviews are follow-ups: they get the previous review's
  findings, what the builder reported since (including findings it rejected, and why), your
  answers to questions, and only the diff since that review. They check each finding is
  resolved and look for problems the fixes introduced, including in callers of changed code,
  instead of re-reviewing the whole project. `orchestrator/` itself is left out of the diffs.
- **No review while verify fails.** The failures are the builder's next job anyway, so the
  run goes straight to a fix pass (pointed at the latest review's findings too) and reviews
  once verify passes. If a fix pass changes nothing and verify still fails, the run stops as
  `stalled` instead of using up its rounds. Set `review_when_verify_fails: true` to review
  every round regardless.

Everything the orchestrator keeps in your project (the git repo's working folder, or a
subfolder of it) lives in **one `orchestrator/` folder**, so it never mixes with the
project's own files, such as an existing `SPECIFICATION.md`:

| File | Owner | In git? | Purpose |
|---|---|---|---|
| `orchestrator/SPEC.md` | you | yes | goal, constraints, **verification criteria** |
| `orchestrator/config.json` | you | yes | project settings shared with collaborators: `verify_cmd`, caps, roles |
| `orchestrator/STATUS.md` | builder | yes | task board, assumptions, test results |
| `orchestrator/QUESTIONS.md` | driver | yes | ambiguous items; you write answers under **Answer:** |
| `orchestrator/local/` | driver | no | `state.json` (resume point), `out/` (reports, verify output), `logs/` (every agent call), `outbox.log` (every notification) |
| `.claude/settings.local.json` | driver | no | Claude deny rules (see Guardrails); Claude Code only reads them here |

The two local-only entries are listed in the clone's `.git/info/exclude`, so they never reach
the shared repo, and the project's own `.gitignore` is left alone.

Personal settings live outside every project, in `~/.config/dev-orchestrator/`:
`config.json` holds your email settings and anything else that is yours rather than the
project's, and `secrets.env` holds the app password. See "Personal config".

The driver commits after each phase (`orchestrator: round 3 fix`) **to whatever branch is
checked out**. It never creates or switches branches; that's your call. `git log` shows the
whole history, and you can roll back any step.

## Setup

```bash
python3 orchestrate.py init ~/dev/myproject     # scaffolds files; git init only if not already a repo
python3 orchestrate.py init ~/dev/other --builder agy --reviewer claude   # pick roles per project
python3 orchestrate.py init ~/dev/webapp --no-standards   # don't adopt @paul/code-standards
# edit orchestrator/SPEC.md (and orchestrator/config.json for project settings), then commit them
```

`run` refuses to **start** a new run while the repo has uncommitted changes (commit or stash
them, `orchestrator/SPEC.md` included), so the orchestrator's commits contain only its own work. Resuming
an interrupted run skips this check, because the interrupted step may have left work in progress.

**Email** (Gmail): create an app password (Google account → Security → App passwords), then:

```bash
mkdir -p ~/.config/dev-orchestrator
echo 'ORCH_SMTP_PASSWORD=xxxx xxxx xxxx xxxx' > ~/.config/dev-orchestrator/secrets.env
chmod 600 ~/.config/dev-orchestrator/secrets.env
python3 orchestrate.py notify-test ~/dev/myproject
```

### Personal config

Settings are layered: **built-in defaults < `~/.config/dev-orchestrator/config.json` (yours,
for every project) < the project's `orchestrator/config.json`**. Nested settings merge key by key;
lists are replaced as a whole. Put your email settings in the personal file once:

```json
{
  "notify": {
    "email_to": "you@example.com",
    "smtp_user": "your-bot-account@gmail.com"
  }
}
```

For phone push notifications, also set `notify.ntfy_topic` to an unguessable string and
subscribe to it in the ntfy app. Both can be on. Keep personal settings out of a project's
`orchestrator/config.json`, because that file is committed and shared.

## Running

```bash
# keep the Mac awake and survive closing the terminal:
tmux new -s orch 'caffeinate -i python3 ~/dev/dev-orchestrator/orchestrate.py run ~/dev/myproject'

python3 orchestrate.py status ~/dev/myproject   # anytime
tail -f "$(ls -t ~/dev/myproject/orchestrator/local/logs/*.log | head -1)"   # live output of the current agent call
```

It is resumable: Ctrl-C, a crash or a reboot leaves `state.json` at the current phase, and
`run` picks up from there. `run --reset` starts over, e.g. for the next iteration with a new
`orchestrator/SPEC.md`: the previous run's state, reports and logs move to
`orchestrator/local/previous/<time>/`, so the new run can't mistake them for its own. Earlier
answers in `QUESTIONS.md` aren't treated as decisions for the new run.

**Answering questions:** edit `orchestrator/QUESTIONS.md` while it runs, or after it finishes. With
`wait_for_answers_hours` (default 24) it keeps polling after it finishes. Otherwise just
rerun `run`, which notices answered questions and does a fix pass + review.

## Using it on an existing project

1. **Choose the branch yourself.** The orchestrator commits to whatever is checked out, e.g.
   `git switch -c next-version`. Then review the result as one diff (`git diff main...`) and
   merge it, or throw it away.
2. **Start clean and green.** Commit or stash your changes (`run` refuses to start otherwise),
   and make sure the existing test suite passes. Otherwise the loop spends rounds fixing
   failures that were already there.
3. **`init` the project folder**, the repo root or a subfolder of it: `python3
   ~/dev/dev-orchestrator/orchestrate.py init .`. It keeps any of its files that already exist.
   Everything goes in an `orchestrator/` folder, so it can't collide with the project's own
   files, e.g. an existing `SPEC.md` or `SPECIFICATION.md`.
   On a JS/TS project it also adopts `@paul/code-standards` unless existing lint/format tooling
   could clash (see "Code standards"); then run `npm run format` once and commit the result.
4. **Write `orchestrator/SPEC.md` as a change request, not a product description:**
   - *Context*: the docs to read first (README, existing specs, architecture notes). Point
     to them; don't copy them.
   - *Goal* and *Requirements*: what this version adds or changes, and why.
   - *Must not change*: behaviour, APIs, data and files that must stay as they are. This matters
     more on an existing project, where a reviewer flags anything that looks improvable.
   - *Verification*: "the existing suite still passes" plus the new tests you expect. Golden
     examples (inputs with expected outputs) work well.
   - *Out of scope*.
5. **Project settings** in `orchestrator/config.json`:
   - set `verify_cmd` to the project's real test command (e.g. `npm test -- --run`) instead
     of `auto`;
   - if the tests need a service (a database container, say), start it before the run;
     otherwise expect an approval request to start it;
   - add `read_dirs` if the spec points at another repo;
   - keep `max_rounds` modest (4–6) at first.
6. **Secrets in the project** (e.g. a `.env` with real keys): the agents can read them, and so
   can the services that run them. Add `"Read(./.env)"` to `deny_rules` (Claude only; agy has
   no deny rules), and where possible keep only development values there.
7. **Commit `orchestrator/SPEC.md` and `orchestrator/config.json`, then run** (see Running). Pick a small,
   well-defined change for the first try.

When you merge, `orchestrator/SPEC.md`, `orchestrator/STATUS.md` and `orchestrator/QUESTIONS.md` are a record of what was asked and
decided. Keep them, or delete them before merging.

## The verify command

`verify_cmd` is the shell command whose exit code decides pass/fail. The driver runs it itself,
so it's the one check the agents can't argue with.

- `"auto"` (the default): the builder sets up the tests and proposes the command in its round-1
  report. The reviewer checks that it really exercises orchestrator/SPEC.md's verification criteria, then it is
  **frozen** and emailed to you. If the reviewer rejects it, that becomes a normal finding and the
  builder must fix it. The run can't finish as "done" until a command has been accepted.
- an explicit command, e.g. `"pytest -q && ruff check ."`: used as is, and the builder is told to
  make its tests run under exactly that command.
- `null`: no command; "done" rests only on the reviewer.

With `fail_on_zero_tests` (the default), a command that exits 0 but ran zero tests counts as a
FAIL. This recognises unittest, pytest, cargo, jest/vitest, node --test/TAP and go test output.

The orchestrator's secrets (anything in `secrets.env`, and the SMTP password variable) are
removed from the environment of the agents and of the verify command.

## Code standards (JS/TS projects)

On JavaScript/TypeScript projects the orchestrator uses
[`@paul/code-standards`](https://github.com/leskapaul/code-standards), a ratcheting lint,
duplication, architecture, dead-code and formatting gate, by default. Each phase it looks at the
project and puts it in one of these states:

| state | what it means | what happens |
|---|---|---|
| `adopted` | `@paul/code-standards` is in `package.json` (or `.standards/baseline.json` plus a `standards` script exist) | enforced: see below |
| `adoptable` | a `package.json` with none of the tooling below | `init` installs it |
| `conflict` | a `package.json` plus existing tooling it could clash with: `eslint.config.*`, `.eslintrc*`, `.prettierrc*`, `prettier.config.*`, `biome.json(c)`, `.jscpd.json`, `.dependency-cruiser.*`, `knip.json`, `knip.config.*`, inline `eslintConfig`/`prettier` in `package.json`, or a TypeScript outside `>=5.0.0 <6.1.0` | nothing is installed or changed; `init` and `run` list exactly what was found |
| `greenfield` | no `package.json` and only docs/metadata (`README*`, `LICENSE*`, `DESIGN*`, `*.md`, `orchestrator/`, dot-files) | the builder is told to install and initialise it if it scaffolds a JS/TS project; from then on it's `adopted` |
| `non_js` | Python, Go, Rust, ... (manifests or source files), like dev-orchestrator itself | skipped quietly |

**Adopting it in a project** (needs Node.js 24+):
1. From the project folder, run `python3 ~/dev/dev-orchestrator/orchestrate.py init .`. This is
   safe to rerun on a project that already has an `orchestrator/` folder: existing files are kept.
   On an `adoptable` project it runs `npm install --save-dev <code_standards_spec>` and
   `npx --no-install standards init --package-spec <code_standards_spec>`. If either fails
   (offline, Node.js too old, ...), `package.json` and `package-lock.json` are put back and any other
   files it touched are listed. `npm install` also writes to npm's cache in your home folder, so
   an agent following the directive may ask for approval first. Skip adoption with
   `init --no-standards`.
2. Run `npm run format` once (Prettier drift is never baselined), then check that
   `npm run standards` passes.
3. Commit everything (`package.json`, lock file, configs, `.standards/baseline.json`, the
   formatting, `AGENTS.md`/`CLAUDE.md`) before `run`.

On a `conflict` project, adopt it by hand following the
[code-standards README](https://github.com/leskapaul/code-standards#adopting-in-a-project),
reconciling the existing configs, or set `"code_standards": false`. Adopting by hand works on
any project: once the package is in `package.json`, `run` enforces it.

**While enforced (`adopted`):**
- **verify** runs `npm run standards` after `verify_cmd` passes, unless `verify_cmd` already runs
  `standards`. Its output is appended to `verify-rNN.txt`, and a failure fails verify. The
  zero-tests check only looks at the test command's output.
- agy's read-only reviewer may also run `npm run standards`.
- **prompts**: builders are told the gate is enforced, to use `npm run format` and
  `npx standards check --update` (which only ever tightens the baseline), and to request any
  rule/config change under `approvals` instead of making it. The reviewer must report any
  baseline entry that grew, and any config weakening you didn't approve, as a high finding.
- **Claude deny rules** (`protect_standards`) block edits to `.standards/**`, `eslint.config.*`,
  `.jscpd.json`, `.dependency-cruiser.*`, `knip.json`, `.prettierrc*` and `.prettierignore`, and
  any `standards baseline` command. These are Claude-only: an agy builder isn't blocked, and a
  script can still write the files, so the reviewer's check is the backstop. Set
  `"protect_standards": false` while you deliberately adopt or upgrade rules.

The orchestrator never tells the agents to read the project's `AGENTS.md`; the gate stays
`orchestrator/SPEC.md` + tests + `standards check`. (Note that `standards init` also adds a
`CLAUDE.md`, which Claude Code reads on its own.)

| key | default | |
|---|---|---|
| `code_standards` | `"auto"` | `true`: `run` refuses to start unless the project is `adopted` or `greenfield`. `false`: off |
| `code_standards_spec` | `git+https://github.com/leskapaul/code-standards.git#v0.1.0` | the version `init` (and a greenfield builder) installs; bump it in your personal config |
| `protect_standards` | `"auto"` | `"auto"`: on while enforced; `true`: always; `false`: off |

## Usage limits and auth

When an agent's output matches `limit_patterns` (usage limit, 429, quota, ...), the driver:
1. emails you once,
2. if `fallback_on_limit` is on (the default), hands the role to the first agent in its
   `fallbacks` list that isn't limited. By default `claude` and `agy` both fall back to
   `agy-claude` (agy running a Claude model, which Google meters separately from Gemini)
   first, then to the other role's agent (`"@other"`). Agents whose CLI isn't installed are
   skipped, a stand-in that keeps failing is dropped for the next one, and `[]` means no
   stand-in. Note that Claude's deny rules don't apply to `agy-claude`, as with `agy`,
3. otherwise sleeps until the reset time the agent reported (e.g. Claude's "resets 11:50am
   (America/New_York)"), or every `limit_retry_minutes` if none, and keeps sending digests meanwhile.

Auth failures (401, expired OAuth token, "please login") email you and retry every
`auth_retry_minutes`. Log in again in a terminal and it carries on by itself. This matters
because headless `claude -p` doesn't refresh an expired token.

Detection is pattern-based. If an agent's limit message isn't caught, the call is logged as a
failure. Check `orchestrator/local/logs/` for the real text and add a pattern to `limit_patterns`.

## Notifications you get

- started / done / stalled / capped / failed / crashed (with a full digest)
- new questions (with the question text)
- agent hit a usage limit; agent needs login
- a digest every `digest_hours` (default 12). For a fixed time of day instead, set `digest_hours: 0` and use cron:
  `0 8 * * * /usr/bin/python3 ~/dev/dev-orchestrator/orchestrate.py digest ~/dev/myproject`

## Config reference (defaults in `DEFAULT_CONFIG` in orchestrate.py)

| key | default | notes |
|---|---|---|
| `agents.<name>.cmd` | see below | argv list; `{prompt}` is replaced with the prompt (omit it to pipe via stdin) |
| `roles` | builder `claude`, reviewer `agy` | swap them, or add more agents (e.g. `codex`) |
| `verify_cmd` | `"auto"` | see "The verify command" |
| `fail_on_zero_tests` | true | exit 0 with zero tests run counts as a fail |
| `max_rounds` | 6 | hard budget cap |
| `agent_timeout_minutes` | 60 | per agent call; a timed-out call counts as a failure, and the retry is told to avoid long full-suite runs |
| `agent_poll_seconds` | 30 | during an agent call, how often email replies and digests are checked |
| `max_agent_failures` | 2 | consecutive non-limit failures before giving up a phase |
| `fallback_on_limit` | true | borrow another agent when one is limited |
| `fallbacks` | claude, agy → agy-claude, then `@other` | stand-ins per agent, in order; `@other` is the other role's agent; `[]`: none; agents not listed fall back to `@other` |
| `agents.<name>.fix_cmd` | none | used instead of `cmd` for fix passes once there has been a review, e.g. the same CLI with a lighter `--model`; when a review repeats an earlier finding, the full `cmd` takes over |
| `review_when_verify_fails` | false | false: a failed verify goes straight to a fix pass |
| `review_diff_max_lines`, `review_diff_max_chars` | 1500, 60000 | the review prompt includes the diff up to this size |
| `wait_for_answers_hours` | 24 | keep polling `orchestrator/QUESTIONS.md` and email after finishing |
| `directive` | your sentence | included in every prompt |
| `readonly_reviewer` | true | reviewer uses the agent's `review_cmd` |
| `review_allow_commands` | git diff/log/show/status, ls, cat, grep, … | read-only commands agy's reviewer may run |
| `deny_rules` | sudo + secrets folder | Claude Code deny rules for the project |
| `code_standards`, `code_standards_spec`, `protect_standards` | `"auto"`, v0.1.0, `"auto"` | see "Code standards" |
| `notify.reply_by_email` | true | read email replies over IMAP |
| `notify.imap_folder` | `[Gmail]/All Mail` | folder searched for replies |

Default agent commands:
```json
"claude": {"cmd": ["claude", "-p", "{prompt}", "--dangerously-skip-permissions"]},
"agy":    {"cmd": ["agy", "--dangerously-skip-permissions", "-p", "{prompt}"]},
"agy-claude": {"cmd": ["agy", "--model", "claude-opus-5-5-high", "--dangerously-skip-permissions", "-p", "{prompt}"]}
```
(each also has a read-only `review_cmd`). `agy models` lists the models agy offers. You can add
`"--model", "..."` to any command. A lighter model fits fix passes best, since they're narrow:
```json
"agents": {"claude": {"fix_cmd": ["claude", "-p", "{prompt}", "--dangerously-skip-permissions", "--model", "sonnet"]}}
```
Keep the reviewer on a strong model: it's the only check on what the tests can't judge.
`agy-claude` can be a main role too, e.g. `"roles": {"builder": "agy-claude", ...}`.

## Answering by email

Every question and approval request arrives as its own email, with a reply token in the subject.
**Just reply**: the text above the quoted original becomes the answer. For approvals, start the
reply with APPROVE or DENY (you can add a note after it). Anything else counts as not approved.
You get a short "got your answer" confirmation, and the answer is applied on the next fix pass.
You can still answer in `orchestrator/QUESTIONS.md` instead.

The driver polls the mailbox over IMAP, using the same Gmail app password, every
`mail_poll_minutes` (default 5) while it runs or waits. A reply is accepted only if:
- it comes from `notify.email_to`;
- it is a reply (has `In-Reply-To` or starts with "Re:"), not one of the orchestrator's own emails;
- its subject carries a token the driver issued for that exact question.

Only a hash of each token is stored in `state.json`, and tokens are redacted from
`outbox.log`, so an agent can't learn them from the project folder.

Gmail folders: by default it searches `[Gmail]/All Mail`, so replies are found even if they
skip the inbox. If your Gmail is in another language or region (e.g. `[Google Mail]/All Mail`),
set `notify.imap_folder`. If the folder doesn't exist, it falls back to `INBOX`.

## Guardrails

- **Your directive** (`directive` in the config) is included in every builder and reviewer prompt.
  Builders are told that anything outside the project directory (global installs, system or user
  config, other repos, git push, deploys, state-changing external calls) needs approval. They list
  those actions under `approvals` in their report and carry on with other work. You approve by
  email, and the builder does exactly the approved action on the next pass. This is an
  instruction to the agents, not technical enforcement.
- **Read-only reviewer** (`readonly_reviewer: true`): the reviewer runs with `review_cmd`. For
  Claude that is `--tools Read,Grep,Glob --permission-mode dontAsk`, so no write tools exist at all.
  For agy it is `--mode plan` with a one-session allow list of read-only commands (`review_allow_commands`, plus the verify command), passed via `--settings`. Headless agy aborts its whole run if it tries any command outside that list, so the review prompt spells the list out. It also refuses allowed commands whose paths contain unquoted glob characters (`src/app/[id]/page.tsx`), so the prompt tells it to single-quote them, and a review that ends this way is retried once with a reminder. If the reviewer still fails twice, the other agent takes over that review and you get an email. Both setups were checked against the real CLIs: they could read files and run allowed commands, but couldn't create files. If the
  reviewer agent stands in as builder during a usage limit, it uses its normal `cmd`.
- **Deny rules for Claude** (`deny_rules`): written to `<project>/.claude/settings.local.json` (local, never committed) before every
  Claude call, and restored (and logged) if an agent removes them. Checked: Claude Code enforces
  deny rules even with `--dangerously-skip-permissions`. They don't apply to agy. Defaults are
  `Bash(sudo:*)` plus no reading or editing `~/.config/dev-orchestrator/` (your SMTP app password).
  Add only what you'd never want run, using
  [Claude Code permission rule syntax](https://code.claude.com/docs/en/settings#permission-settings).

## Safety

Unattended runs need the agents to skip permission prompts, so they can run any command in the
project directory. Use a dedicated project directory, keep secrets out of it, and ideally run
it in a VM, a container or a separate macOS user. `git` commits per phase are the undo button.

Prompts live in `prompts/` and are plain markdown. Tune them to match how you like
adversarial passes done.

## Tests

**Automatic, offline** (run anytime; no network, no tokens, about 10 seconds):
```bash
python3 -m unittest discover -s tests
```
- `tests/test_orchestrate.py` covers the loop logic: convergence, verify gating, the automatic
  verify command, stall and cap detection, limit fallback, auth recovery, approvals, the question
  round trip, waiting for answers, resume and guardrails. It drives `tests/fake_agent.py`, a
  scripted stand-in for the agent CLIs.
- `tests/test_transport.py` covers the code that talks to the outside world, with in-memory
  stand-ins for SMTP, IMAP and ntfy: SSL and STARTTLS sending, reply parsing (plain and HTML),
  token redaction, folder fallback, duplicate and late replies, network errors, poll interval,
  agent and verify timeouts, missing binaries, and the CLI commands.

**Manual integration** (real Gmail and real agents, no human step):
```bash
python3 tests/integration/run.py email --bot <bot>@gmail.com   # real SMTP+IMAP round trip, no tokens
python3 tests/integration/run.py readonly    # reviewer can read but not write (claude + agy)
python3 tests/integration/run.py deny        # Claude deny rules hold with permissions skipped
python3 tests/integration/run.py smoke       # full loop on a tiny spec (a few agent calls)
python3 tests/integration/run.py all --bot <bot>@gmail.com
```
For `email`, the bot account plays both sides: the question goes to the bot itself, and the
script sends the "human" reply through real SMTP. Run these after changing agent commands,
upgrading a CLI, or touching the email code.

## License

Apache-2.0, see [LICENSE](./LICENSE).
