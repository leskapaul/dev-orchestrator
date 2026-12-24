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
          (a failed verify first gets the cheap remedies: rerun just the failed tests,
           then autofix_cmd; if it still fails, no review: straight to the next fix pass)
stop when: review finds nothing actionable AND verify passes      → done
           review repeats an earlier set of findings              → stalled
           max_rounds reached                                     → capped
           an agent fails repeatedly                              → failed

when verify is slow (review_before_verify), each build is reviewed before it is verified:
round 1:  implement → review → (findings? fix → review …) → verify
stop when: a review finds nothing actionable AND the verify after it passes → done
```

The full verification runs once per round, in the verify step. Builders are told to run only
the tests and checks relevant to what they changed, and not the whole verify command (or the
code-standards gate) over and over: that duplicated the verify step and made long suites hit
`agent_timeout_minutes`. Whatever fails comes back to them in the next round. In the `auto`
round where the builder first sets up the verify command, it must still get that command
working.

Reviews and rounds are kept cheap in more ways:
- **The reviewer is told what changed.** The first review gets the commit the run started from,
  the changed files and the diff (within `review_diff_max_lines` / `review_diff_max_chars`;
  otherwise just the file list). Later reviews are follow-ups: they get the previous review's
  findings, what the builder reported since (including findings it rejected, and why), your
  answers to questions, and only the diff since that review. They check each finding is
  resolved and look for problems the fixes introduced, including in callers of changed code,
  instead of re-reviewing the whole project. `orchestrator/` itself is left out of the diffs.
- **The reviewer gets facts, not chores.** Before each review the orchestrator runs the
  checks a reviewer would otherwise ask for (or, without a terminal, report it couldn't do)
  and pastes the results in: see "Checks the orchestrator runs".
- **Follow-up reviews and fix passes use a lighter model** where the agent defines one
  (`followup_review_cmd`, `fix_cmd`; Sonnet for `claude` and `agy-claude` by default). The
  full model takes over when a review repeats an earlier finding, or verify fails twice running.
- **Review before verify when verify is slow.** With `review_before_verify: "auto"` (the
  default), once a run has seen verify take at least `review_before_verify_minutes` (5), each
  build is reviewed first and verified only once a review comes back clean; a passing verify
  then ends the run without another review. A finding is fixed before the slow step instead of
  costing a verify of its own: a run whose first review has one finding needs one verify, not
  two. Failures still go straight back to the builder, and that fix is reviewed, then verified.
  The cost is that these reviews can't see test results or coverage: they're told verify
  hasn't run yet, must not run it themselves, and check that the tests the spec asks for
  exist, look right and will be picked up by the verify command. If files change during verify
  (e.g. `autofix_cmd`), those changes are reviewed before the run can finish. A fix pass that
  changes nothing after a failed verify stops the run as `stalled` straight away. The time is
  kept in `orchestrator/local/verify-time.json`, so later runs start this way from round 1; a
  full pass sets it, while a failure (often an early one) can only raise it.
  `true` / `false` force it on or off. It stays off while the reviewer still has to accept a
  builder-chosen (`auto`) verify command.
- **Builders check their own work first.** Before reporting, they read their own diff as a
  reviewer would: copied rules, tests at the wrong layer, unfinished work
  (`prompts/self-check.md`). Each finding caught there saves a whole round.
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

python3 orchestrate.py status ~/dev/myproject   # anytime (includes usage per agent)
python3 orchestrate.py doctor ~/dev/myproject   # which checks, reruns and stand-ins apply here
python3 orchestrate.py critique ~/dev/myproject # adversarial critique of SPEC.md before a run (README "Spec critique")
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
     examples (inputs with expected outputs) work well. Name the test layer that proves each
     requirement (unit, integration or end-to-end), and justify any new end-to-end test or
     say "no new E2E". The builder prompts tell agents to use the cheapest layer that proves
     a requirement (`prompts/test-layers.md`), and the reviewer flags unjustified end-to-end
     tests; a project's own test conventions (runners, helpers, how slow
     the suite is) belong in its `AGENTS.md`.
   - *File size and structure*: if the work touches a file near or over an enforced file-size limit, don't let
     "this file must not grow" force a hasty extraction mid-feature. Plan a split by
     responsibility as its own task or run, or name the cohesive pieces to extract, and say
     what each new file is responsible for. Builders are told to give each new file one
     responsibility and to keep each rule in one place (`prompts/structure.md`); the
     reviewer flags grab-bag files, one feature split across "types", "helpers" and "shared" files,
     splits made only to meet a size limit, and the same rule or calculation copied into
     several places.
   - *Background documents* (earlier reviews, critiques, plans): fold what matters into the
     spec rather than pointing at them. Builders read the documents the spec tells them to
     read, and documents it only cites as history only for a missing detail; everything an agent reads stays in its
     context, and is paid for again on every later step.
   - *Out of scope*.
5. **Project settings** in `orchestrator/config.json`:
   - set `verify_cmd` to the project's real test command (e.g. `npm test -- --run`) instead
     of `auto`;
   - if the tests need a service (a database container, say), start it before the run;
     otherwise expect an approval request to start it;
   - add `read_dirs` if the spec points at another repo;
   - keep `max_rounds` modest (4–6) at first.
6. **Secrets in the project** (e.g. a `.env` with real keys): the agents can read them, and so
   can the services that run them. `"Read(./.env)"` in `deny_rules` keeps Claude's Read tool
   off it (not its shell, and agy has no deny rules), so keep only development values there. Run `doctor` to see
   what else on the machine agents could read, and see "Security" for running them as a
   separate user.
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

## Checks the orchestrator runs (no LLM)

The orchestrator does whatever a tool can do, so the agents' quota goes on the work only they
can do. Everything here works for any project: it detects what's there, and quietly does
less when it can't tell. `doctor` (also printed at the start of each run, and in the "started"
email) lists what's active for a project and what to install or configure for the rest.

**Every verify file** (`orchestrator/local/out/verify-rNN.txt`, which the agents read) is
condensed: colour codes stripped, and runs of repeated log lines (a database notice printed
per migration, say) collapsed into a count. Lines mentioning errors or failures collapse only
into exact copies. After a failed verify, runs of passed-test lines collapse too, since they
say nothing about what to fix. When that saves a lot, the raw output is kept as
`orchestrator/local/logs/verify-rNN-raw.txt` for you; agents aren't pointed at it, because
reading both doubled what a fix pass carried.

**After a failed verify, before any LLM:**
- **A short list of the failed tests**: test, file:line and the first error line, from test
  reports written during verify (JUnit XML, which most runners can write, or the jest/vitest
  and Playwright JSON reporters), else from the usual text output of Playwright, vitest,
  jest, pytest, go test, cargo test, unittest and node --test. It goes at the top of the
  verify file and into the fix prompt, so the fixer starts at the failure instead of a
  50k-character log. `test_reports` sets globs if yours are elsewhere.
- **Rerun just the failed tests once** (`rerun_failed_cmd: "auto"`, up to
  `rerun_max_failures`): Playwright by `file:line` and project, vitest/jest by file, pytest
  by test id. If they pass alone they're flaky, and the round passes without a fix pass. When
  the failures all came from the last step of a plain `a && b && c` verify command, the rerun
  is enough. Otherwise the whole verify runs once more, since the later steps never ran.
  Flaky tests are noted for the reviewer and listed, with counts, in the done email. For other
  runners, set a command (it must exit 0 only if the tests pass), or `false` to turn it off.
- **`autofix_cmd`** (off by default), e.g. `npm run format`, `ruff check --fix`, `cargo fmt`:
  if it changes anything, it's committed and verify runs again.

**Before each review**, pasted into the prompt:
- changes since the run's start to protected config: the code-standards files when they
  apply, plus your `protected_paths` globs (as a diff);
- the files that grew, with net lines added;
- **coverage of the changed lines**: if verify writes a coverage report (lcov, istanbul
  `coverage-final.json`, Cobertura XML, coverage.py JSON or a Go coverprofile), the changed
  lines no test ran, by file. Turn it on in the project, e.g. vitest `coverage.enabled: true`
  with the `lcov` reporter, `pytest --cov --cov-report=xml`, `go test -coverprofile=cover.out`.
  Or set `coverage_cmd` to produce one just before the review. Without a report the reviewer is
  told coverage is unknown;
- when installed: **gitleaks** on this run's commits (values redacted), **semgrep** with the
  project's own rules (`.semgrep.yml` or `.semgrep/`; findings new in this run; metrics off),
  and `npm audit` / `pnpm audit` / `cargo audit` when the lockfile changed
  (`review_auto_checks: false` turns these off);
- the output of your `review_checks`, e.g. a script that lists requirements without a test:
  `"review_checks": [{"name": "traceability", "cmd": "node scripts/traceability.mjs --missing"}]`.

**When a run finishes `done`:** `final_checks` (e.g. mutation testing on the changed files,
too slow for every round) run once, and their output goes in the done email. That email also
has the usage summary.

**Usage:** every agent call is logged with its duration. Agents with JSON output add tokens
(`claude` also the API list-price equivalent; agy reports tokens through stream-json). Agents with a `usage_cmd` (agy: `agy usage`) get
their quota percentages recorded before and after each call, so you can see what each pass
cost. `status` and the done email summarise it per agent and per pass.

## Spec critique before a run

```bash
python3 orchestrate.py critique ~/dev/myproject               # the reviewer agent critiques
python3 orchestrate.py critique --agent agy ~/dev/myproject   # or pick one
```

An adversarial read of `orchestrator/SPEC.md` before you start a run. The critic checks every
claim the spec makes against the code (paths, names, line numbers, commands, tests and their
assertions) and reports factual errors, ambiguities, conflicts, hidden traps and missing
verification as findings `C-01`, `C-02`, … (blocker, major or minor), each with `file:line`
evidence and a concrete fix to the spec text, then a verdict. It is advisory: nothing changes
but the report, and you fold the findings into the spec by hand.

- **Output:** `orchestrator/local/spec-critique-<agent>-<time>.md`, with the raw agent log in
  `orchestrator/local/logs/critique-*.log`. It prints the path, the agent, and the number of
  findings by severity. It doesn't touch the run state or git, and it refuses to start while
  a `run` is going on the same project.
- **Where it runs:** in the project itself, so your draft spec and uncommitted changes are what
  get critiqued. Unlike `run`, it doesn't need a clean tree, so git alone wouldn't cover a
  draft that a stray command overwrote. Before the critique, the orchestrator copies your
  uncommitted and new files (only what `git status` lists, up to 20 MB a file) to
  `orchestrator/local/critique-backup/<time>/`. Afterwards, and after every failed attempt, it
  compares them with how they were: each file's content, executable bit and staged state, the
  current commit and branch, and files outside `git status` that later commands would act on
  (`.claude/settings.local.json`, the repository's git config and hooks). If nothing changed,
  the backup is deleted. If anything did, no further attempt runs; it says what changed, points
  you to the backup, and exits non-zero (a critique already written is kept). The last 5
  backups are kept. Ignored files such as `.env` aren't backed up: keep your own backups
  of those (Time Machine, or a password manager for secrets).
- **agy** (`critique_cmd`): `--sandbox --mode plan` with every command allowed. Repo-wide
  questions ("every test that matches this label") always reach for some command nobody put
  on an allow list, and headless agy ends the whole session on the first refused one, so an
  allow list doesn't work here. Instead commands are confined: agy's terminal sandbox blocks the
  network and anything outside the workspace (the project), and the check above catches any
  change inside it. The orchestrator
  refuses a `critique_cmd` that allows every command without `--sandbox`. It uses the
  agent's `review_cmd` allow list (`review_allow_commands`, never the verify command) instead
  when `critique_sandbox` is false, when `read_dirs` are set (`--add-dir` would add those
  folders to the sandbox's workspace, and nothing checks or backs them up), when no OS sandbox is found (`sandbox-exec` on macOS,
  `bwrap` on Linux), and for the retry after agy reports its sandbox unusable. It never retries
  with every command allowed but unconfined. `tests/integration/run.py sandbox` checks the
  sandbox against the real agy.
- **Claude** (and agents without a `critique_cmd`): its read-only `review_cmd`. Claude's Grep and
  Glob search the whole repository without a shell.
- **Failure:** headless agy can exit 0 with an empty response after a refused command, which
  looks like "no findings". The critique counts as failed when the response is empty, the
  result lists `denied_actions`, it hit a limit or the timeout, or it has no `Verdict` heading.
  Only what the CLI says besides the answer counts here, so a critique that discusses 401s,
  quotas or sandboxes isn't mistaken for a failure. A failed
  agent is retried once with a note naming the refused command, then the stand-ins take over
  (`fallbacks`, as for the reviewer), and the report says who wrote it after whom. If every
  agent fails, it exits non-zero with each attempt's reason.

`doctor` shows which agents would critique, and how, plus when the last critique ran and
whether `SPEC.md` has changed since. A fresh `run` prints a one-line reminder when the spec
was never critiqued or has changed since its last critique; it doesn't wait or block.

## Sizing a spec

Each round re-verifies and re-reviews the whole change, and the first agent call does the
most work. A spec that's a slice the builder can finish and pass in one or two rounds uses
less quota than a large one that drags through five. Split big iterations into several specs
run one after another, each with its own verification criteria.

## Usage limits and auth

When an agent's output matches `limit_patterns` (usage limit, 429, quota, ...), the driver:
1. emails you once,
2. if `fallback_on_limit` is on (the default), hands the role to the first agent in its
   `fallbacks` list that isn't limited. By default `claude` and `agy` both fall back to
   `agy-claude` (agy running a Claude model, which Google meters separately from Gemini)
   first, then to the other role's agent (`"@other"`). Agents whose CLI isn't installed are
   skipped, a stand-in that keeps failing is dropped for the next one, and `[]` means no
   stand-in. Note that Claude's deny rules don't apply to `agy-claude`, as with `agy`,
3. otherwise sleeps until the reset time the agent reported (Claude's "resets 11:50am
   (America/New_York)", agy's "Resets in 2h14m15s"), or every `limit_retry_minutes` if
   none, and keeps sending digests meanwhile.

**Hung agents:** agents that print as they work (`progress_output`: agy, agy-claude) are
stopped after `agent_idle_minutes` (30) without printing anything, rather than running into
`agent_timeout_minutes`. agy runs with `--output-format stream-json`, which prints a line for
every step and tool call. Without it, agy prints only its occasional messages, and a builder
busy editing files looks idle; `doctor` warns if a project's agy command drops the flag. The
log's IDLE line says how long the agent had been quiet and what it was last doing (for
example `step 41: run_command (active)`). The retry is told to carry on from the work
already on disk, step by step, instead of waiting on subagents or background tasks. A single
foreground command that runs longer than `agent_idle_minutes` is also stopped, so keep the
setting above your longest test run. Claude prints nothing until it finishes, so for it only
the timeout applies.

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
| `agents.<name>.fix_cmd` | Sonnet for claude, agy-claude | used instead of `cmd` for fix passes once there has been a review; when a review repeats an earlier finding, or verify fails twice running, the full `cmd` takes over |
| `agents.<name>.critique_cmd` | agy, agy-claude: `--sandbox --mode plan`, any command | used by `critique` instead of `review_cmd` (README "Spec critique") |
| `agents.<name>.followup_review_cmd` | Sonnet for claude, agy-claude | used instead of `review_cmd` for follow-up reviews, with the same step back |
| `agents.<name>.progress_output` | agy, agy-claude | the CLI prints while working, tool calls included, so `agent_idle_minutes` applies |
| `agents.<name>.usage_cmd` | `agy usage` for agy, agy-claude | prints quota lines ending in `NN%`; recorded before and after each call |
| `agents.<name>.resume_args` | `--resume {session}` for claude | how to continue a session (see `resume_builder_session`) |
| `agents.<name>.env` | none | extra environment variables for that agent |
| `agent_idle_minutes` | 30 | stop an agent with `progress_output` that has printed nothing this long |
| `resume_builder_session` | false | experimental: fix passes continue the builder's previous session instead of starting cold. Compare the usage numbers before relying on it |
| `rerun_failed_cmd`, `rerun_max_failures` | `"auto"`, 5 | see "Checks the orchestrator runs"; `false` turns reruns off |
| `test_reports` | `"auto"` | globs for JUnit/JSON test reports, or `false` for text only |
| `autofix_cmd` | none | run after a failed verify; if it changes files, verify again before any LLM |
| `coverage_report`, `coverage_cmd` | `"auto"`, none | where to find coverage (paths or globs; `false`: off), and an optional command that produces it before each review |
| `review_checks` | `[]` | commands (or `{"name", "cmd"}`) whose output the reviewer gets |
| `review_auto_checks` | true | gitleaks, semgrep, dependency audit when installed |
| `protected_paths` | `[]` | globs whose changes the reviewer sees as a diff |
| `check_output_max_chars`, `check_timeout_minutes` | 4000, 10 | per check |
| `final_checks`, `final_check_timeout_minutes` | `[]`, 60 | run once when a run finishes `done` |
| `review_when_verify_fails` | false | false: a failed verify goes straight to a fix pass |
| `review_before_verify` | "auto" | review each build before verifying it: "auto" when verify last took at least `review_before_verify_minutes`; true / false |
| `review_before_verify_minutes` | 5 | the "auto" threshold |
| `review_diff_max_lines`, `review_diff_max_chars` | 1500, 60000 | the review prompt includes the diff up to this size |
| `wait_for_answers_hours` | 24 | keep polling `orchestrator/QUESTIONS.md` and email after finishing |
| `directive` | your sentence | included in every prompt |
| `readonly_reviewer` | true | reviewer uses the agent's `review_cmd` |
| `review_allow_commands` | git diff/log/show/status, ls, cat, grep, … | read-only commands agy's reviewer may run |
| `critique_agent` | null | who runs `critique` (null: the reviewer) |
| `critique_sandbox` | true | agents with a `critique_cmd` run it (sandbox, any command); false: their allow-listed `review_cmd` |
| `deny_rules` | sudo + secrets folder | Claude Code deny rules for the project |
| `scrub_env` | true | remove secret-looking environment variables before running agents and verify (README "Security") |
| `env_passthrough` | `[]` | variable names or globs to keep anyway (e.g. `"STRIPE_TEST_*"`) |
| `block_git_push` | true | make every `git push` from agents and verify fail; hide `gh`'s stored login |
| `code_standards`, `code_standards_spec`, `protect_standards` | `"auto"`, v0.1.0, `"auto"` | see "Code standards" |
| `notify.reply_by_email` | true | read email replies over IMAP |
| `notify.imap_folder` | `[Gmail]/All Mail` | folder searched for replies |

Default agent commands:
```json
"claude": {"cmd": ["claude", "-p", "{prompt}", "--dangerously-skip-permissions", "--output-format", "json"]},
"agy":    {"cmd": ["agy", "--dangerously-skip-permissions", "--output-format", "stream-json", "-p", "{prompt}"]},
"agy-claude": {"cmd": ["agy", "--model", "claude-opus-5-5-high", "--dangerously-skip-permissions", "--output-format", "stream-json", "-p", "{prompt}"]}
```
Each also has a read-only `review_cmd`. `claude` and `agy-claude` also have Sonnet versions
for fix passes and follow-up reviews (`fix_cmd`, `followup_review_cmd`). `agy` (Gemini) has
none by default; `agy models` lists what agy offers. A lighter model fits fix passes and
follow-ups, since they're narrow. The first review, which sees the whole change, stays on the
full model. To keep everything on the full model, set the lighter command to the full one:
```json
"agents": {"claude": {"fix_cmd": ["claude", "-p", "{prompt}", "--dangerously-skip-permissions", "--output-format", "json"]}}
```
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
  For agy it is `--mode plan` with a one-session allow list of read-only commands (`review_allow_commands`, plus the verify command), passed via `--settings`. Headless agy aborts its whole run if it tries any command outside that list, so the review prompt spells the list out. It also refuses allowed commands whose paths contain unquoted glob characters (`src/app/[id]/page.tsx`), so the prompt tells it to single-quote them, and a review that ends this way is retried once with a reminder. A refusal is spotted from the stderr message or from the result's `denied_actions` (agy can report `SUCCESS` with an empty response). If the reviewer still fails twice, the other agent takes over that review and you get an email. Both setups were checked against the real CLIs: they could read files and run allowed commands, but couldn't create files. If the
  reviewer agent stands in as builder during a usage limit, it uses its normal `cmd`.
- **Deny rules for Claude** (`deny_rules`): written to `<project>/.claude/settings.local.json` (local, never committed) before every
  Claude call, and restored (and logged) if an agent removes them. Checked: Claude Code enforces
  deny rules even with `--dangerously-skip-permissions`. They don't apply to agy. Defaults are
  `Bash(sudo:*)` plus no reading or editing `~/.config/dev-orchestrator/` (your SMTP app password).
  Add only what you'd never want run, using
  [Claude Code permission rule syntax](https://code.claude.com/docs/en/settings#permission-settings).

## Security

Unattended runs need the agents to skip permission prompts. Each agent, and the verify
command, runs as the user that started `orchestrate.py`, so it can do anything that user can.
What can go wrong:
1. **A mistake**: an agent deletes or rewrites something outside the project (another repo, a
   config folder).
2. **Prompt injection**: an agent reads something written to manipulate it (a dependency's
   README, a web page, a test fixture, an issue) and is talked into sending out whatever it
   can read: SSH keys, cloud credentials, tokens, browser data.
3. **A malicious package**: `npm install` (or pip, cargo, ...) runs install scripts with that
   user's rights.

Prompts and Claude's deny rules help with 1, but only the operating system can stop 2 and 3.

**Built in, on by default:**
- **Secret-looking environment variables are removed** (`scrub_env`) from what agents and verify
  get: names with a `_`-separated part such as TOKEN, SECRET, PASSWORD, KEY, CREDENTIALS, PAT,
  AUTH or COOKIE (`GITHUB_TOKEN`, `AWS_ACCESS_KEY_ID`, `STRIPE_KEY`, `SSH_AUTH_SOCK`, the SSH
  agent), but not `GIT_AUTHOR_NAME`, `NEXTAUTH_URL` or `AWS_REGION`. Each agent keeps the
  variables it logs in with (`auth_env`: `ANTHROPIC_*` and `CLAUDE_*` for claude, `GEMINI_*`
  and `GOOGLE_API_KEY` for agy; add `"AWS_*"` for Claude on Bedrock). Verify and other project
  commands get none of them. If a project's tests need one, list it in `env_passthrough`
  (globs like `"STRIPE_TEST_*"` work). Credentials inside values (`DATABASE_URL` with a
  password) are not removed, so keep those to development databases.
- **git push fails** (`block_git_push`) for agents and verify: they get an invalid
  `push.recurseSubmodules` setting, which only `git push` reads, so every push stops at once
  ("bad push.recursesubmodules argument") whatever your own git config or flags say, while
  fetch, pull, commit and the rest work as usual. `gh` is pointed at an empty config folder, so
  it sees no stored login. The orchestrator itself never pushes. A project whose own tests push
  to a temporary repo needs those tests to clear `GIT_CONFIG_*`, or `"block_git_push": false`.
- **`orchestrator/config.json` is off limits to agents**: Claude is denied editing it, and any
  builder's change to it (agy included) is undone after the pass, with an email. It holds the
  settings above, and the reviewer's diff leaves `orchestrator/` out.
- **`doctor` and the "started" email show what agents could reach**: the credential files this
  user can read (`~/.ssh` private keys, `~/.aws/credentials`, tokens in `~/.npmrc` and other
  CLI configs, browser profiles), `.env` files and credentials in the project's git remotes,
  other users' home folders it can open, the other repos next to the project, which variables
  were removed, and whether push is blocked. The macOS login Keychain isn't inspected; agents
  can ask it for passwords that git or gh keep there.

These are guardrails, not walls: an agent determined to (or tricked into) undoing them can
reset its own environment, run git without them, or read files directly. Claude's deny rules
are the same: `Read(...)` rules stop Claude's Read tool, not `cat` in its shell. For a wall,
run as a separate user.

### A dedicated macOS user (recommended)

The agents then run with an account that holds nothing of yours: no SSH keys, no cloud
credentials, no browser sessions, and no access to your files. It costs one more login for
each agent CLI.

1. **Create a standard (non-admin) user**, e.g. `orch`:
   ```bash
   sudo sysadminctl -addUser orch -fullName "Dev Orchestrator" -password -
   ```
2. **Close your own home folder to other users.** On macOS every standard user is in the
   `staff` group, and home folders are group-readable by default, so `orch` could read `~/dev`:
   ```bash
   chmod 700 ~
   ```
   (Other local users can no longer use your `~/Public` drop box.)
3. **Log in as `orch` once through the login window** (fast user switching is fine), open
   Terminal there and set it up:
   - install the agent CLIs for this user (`claude`, `agy`) and run each once to log in;
   - copy dev-orchestrator there (`git clone` it);
   - write `~/.config/dev-orchestrator/config.json` and `secrets.env` as in Setup. Use a
     dedicated bot mail account: its app password is the one secret this user holds, and
     agents can read the file (it's removed from their environment, but a shell can `cat` it);
   - if your tools come from Homebrew, add `eval "$(/opt/homebrew/bin/brew shellenv)"` to
     `~/.zprofile`, as a new user doesn't have it.
4. **Give it the project without credentials**, as a git bundle of one branch (not `--all`,
   which would include stashes and scratch branches). As you:
   ```bash
   git -C ~/dev/project bundle create /Users/Shared/project.bundle main
   ```
   Then as `orch`: `git clone /Users/Shared/project.bundle ~/dev/project`, and delete the
   bundle. Don't put a token in a clone URL: it's saved in `.git/config`, where agents read it.
5. **Check it**: as `orch`, `python3 ~/dev-orchestrator/orchestrate.py doctor ~/dev/project` should
   show "credentials agents can read: none found", no other users' home folders, and
   "isolation: nothing sensitive found". The mail secret is listed on its own line.
6. **Run there**, from `orch`'s own session. It keeps running when you switch back to your
   account. Note that `localhost` isn't separated between users: services you run there (a
   database container, a dev server, a debugging port) are reachable from `orch`'s agents too.
   Give them development data only.
7. **Bring the work back as a bundle too**, then review and push it yourself. As `orch`:
   ```bash
   git -C ~/dev/project bundle create /Users/Shared/project-out.bundle <branch>
   ```
   As you:
   ```bash
   git fetch /Users/Shared/project-out.bundle <branch>:orch-<branch>
   ```
   Don't fetch straight from `orch`'s repository or mark it `safe.directory`: git would then
   run settings from a `.git/config` that `orch`'s agents can write, as you.
8. **Close `orch`'s home folder** to other users as well: `chmod 700 /Users/orch` (run as
   `orch`).

### Containers and VMs

A container (Docker, OrbStack) with the project mounted, and a firewall that only allows the
agents' APIs and your package registries, is stronger still: it also limits where data can be
sent. Claude Code's reference devcontainer is a good starting point. Check that every agent
CLI you use runs on Linux first. A VM (UTM, Tart) gives the most separation and needs the most
setup. Both need each agent CLI logged in inside them.

### Other habits

Use a dedicated project directory and keep real secrets out of it: only development values
in `.env` and local config. `git` commits per phase are the
undo button.

Prompts live in `prompts/` and are plain markdown. Tune them to match how you like
adversarial passes done.

## Tests

**Automatic, offline** (run anytime; no network, no tokens, under a minute):
```bash
python3 -m unittest discover -s tests
```
- `tests/test_orchestrate.py` covers the loop logic: convergence, verify gating, the automatic
  verify command, stall and cap detection, limit fallback, auth recovery, approvals, the question
  round trip, waiting for answers, resume and guardrails. It drives `tests/fake_agent.py`, a
  scripted stand-in for the agent CLIs.
- `tests/test_checks.py` and `tests/test_loop_checks.py` cover the checks that need no LLM:
  runner detection, failed-test parsing (text and reports), reruns of flaky tests, autofix,
  coverage of changed lines, the reviewer's precomputed checks, final checks, usage records,
  the idle watchdog, lighter models for follow-ups, and session resume.
- `tests/test_critique.py` covers `critique`: the backup and the check for changes, sandbox and
  allow-list modes, failure detection, retries and stand-ins, and the run lock.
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
python3 tests/integration/run.py sandbox     # agy's critique sandbox: commands run, no writes outside
                                             #   (tries to write a probe under $HOME; removed after)
python3 tests/integration/run.py all --bot <bot>@gmail.com
```
For `email`, the bot account plays both sides: the question goes to the bot itself, and the
script sends the "human" reply through real SMTP. Run these after changing agent commands,
upgrading a CLI, or touching the email code.

## License

Apache-2.0, see [LICENSE](./LICENSE).
