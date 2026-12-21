"""Deterministic helpers for dev-orchestrator: no LLM involved.

- Which test runners a verify command uses (following npm/yarn/pnpm scripts).
- A short list of failed tests, from machine-readable reports (JUnit XML, the jest/vitest
  and Playwright JSON reporters) or, failing that, the runners' usual text output.
- Commands that rerun only the failed tests, and how many tests a run passed.
- Coverage reports (lcov, istanbul JSON, Cobertura XML, coverage.py JSON, Go coverprofile)
  intersected with the lines a diff changed.

Everything here works on text and paths; orchestrate.py does the git and process work.
"""
import json
import os
import re
import shlex
import xml.etree.ElementTree as ET
from pathlib import Path

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "env", "__pycache__", ".next", ".nuxt",
             "target", "vendor", ".tox", ".mypy_cache", ".pytest_cache", "local", ".fake",
             "bower_components", ".turbo", ".cache"}

# ---------------------------------------------------------------- runners

RUNNER_PATTERNS = {
    "playwright": r"\bplaywright\s+test\b",
    "vitest": r"\bvitest\b",
    "jest": r"\bjest\b",
    "pytest": r"\bpytest\b",
    "go": r"\bgo\s+test\b",
    "cargo": r"\bcargo\s+(?:test|nextest)\b",
    "unittest": r"\bunittest\b",
    "node": r"\bnode\s+(?:\S+\s+)*--test\b",
}


def package_scripts(root):
    try:
        return json.loads((Path(root) / "package.json").read_text()).get("scripts") or {}
    except (OSError, ValueError, AttributeError):
        return {}


SCRIPT_RE = re.compile(r"^\s*(?:npm|pnpm|yarn|bun)\s+(?:run(?:-script)?\s+)?([\w:.-]+)")


def expand_scripts(cmd, root, depth=0):
    """The command with npm/pnpm/yarn script names replaced by the scripts' text, so the
    runners they call can be seen (`npm run test:e2e` -> `playwright test`)."""
    scripts = package_scripts(root)
    if not scripts or depth > 3:
        return cmd
    out = []
    for part in re.split(r"(&&|\|\||;)", cmd):
        m = SCRIPT_RE.match(part)
        name = m.group(1) if m else None
        if name == "t":
            name = "test"
        if name in scripts and name not in ("install", "ci"):
            out.append(f"{part} [{expand_scripts(scripts[name], root, depth + 1)}]")
        else:
            out.append(part)
    return "".join(out)


def runners_in(text):
    return [name for name, pat in RUNNER_PATTERNS.items() if re.search(pat, text or "")]


def split_and(cmd):
    """The steps of a plain `a && b && c` command, or None when it is anything more involved
    (quotes, subshells, ||, ;), where the split could be wrong."""
    if not cmd or re.search(r"[\"'`()|;\\]|\$\(", cmd.replace("&&", "")):
        return None
    steps = [s.strip() for s in cmd.split("&&")]
    return steps if all(steps) else None


def last_step_runners(cmd, root):
    """Runners used by the last step of a plain && chain (None when it can't be told).
    Failures only from these mean every earlier step had already passed."""
    steps = split_and(cmd)
    return set(runners_in(expand_scripts(steps[-1], root))) if steps else None


# ---------------------------------------------------------------- failures

def failure(runner, test, file=None, line=None, message=None, project=None):
    return {"runner": runner, "test": test.strip(), "file": file, "line": line,
            "message": (message or "").strip()[:400], "project": project}


def _first_lines(text, n=3):
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    return "\n".join(lines[:n])


ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def parse_junit(text):
    root = ET.fromstring(text)
    out = []
    for case in root.iter("testcase"):
        bad = case.find("failure")
        if bad is None:
            bad = case.find("error")
        if bad is None:
            continue
        msg = bad.get("message") or _first_lines(bad.text)
        line = case.get("line")
        out.append(failure("junit", " > ".join(x for x in (case.get("classname"), case.get("name")) if x),
                           case.get("file"), int(line) if line and line.isdigit() else None, msg))
    return out


def parse_jest_json(data, root):
    """jest --json, and vitest's json reporter (same shape)."""
    out = []
    for suite in data.get("testResults") or []:
        file = rel(suite.get("name") or suite.get("testFilePath") or "", root)
        failed = [a for a in suite.get("assertionResults") or [] if a.get("status") == "failed"]
        for a in failed:
            loc = a.get("location") or {}
            out.append(failure("vitest/jest", a.get("fullName") or a.get("title") or "?", file,
                               loc.get("line"), ANSI.sub("", _first_lines(
                                   "\n".join(a.get("failureMessages") or []), 2))))
        if not failed and suite.get("status") == "failed":
            out.append(failure("vitest/jest", "(test file failed to run)", file, None,
                               ANSI.sub("", _first_lines(suite.get("message"), 3))))
    return out


def parse_playwright_json(data, root):
    out = []

    def walk(suite, file=None):
        file = suite.get("file") or file
        for spec in suite.get("specs") or []:
            for test in spec.get("tests") or []:
                if test.get("status") not in ("unexpected",):
                    continue
                errors = [e.get("message") or "" for r in test.get("results") or []
                          for e in (r.get("errors") or ([r["error"]] if r.get("error") else []))]
                out.append(failure("playwright", spec.get("title") or "?",
                                   rel(spec.get("file") or file or "", root), spec.get("line"),
                                   ANSI.sub("", _first_lines(errors[0] if errors else "", 2)),
                                   test.get("projectName")))
        for child in suite.get("suites") or []:
            walk(child, file)

    for s in data.get("suites") or []:
        walk(s)
    return out


def parse_report(path, root):
    """Failures in one report file, or None if it isn't a test report we know."""
    try:
        text = Path(path).read_text(errors="replace")
    except OSError:
        return None
    head = text[:4000]
    if "<testsuite" in head:
        try:
            return parse_junit(text)
        except ET.ParseError:
            return None
    if not head.lstrip().startswith("{"):
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if "testResults" in data and ("numTotalTests" in data or "numFailedTests" in data):
        return parse_jest_json(data, root)
    if "suites" in data and "config" in data:
        return parse_playwright_json(data, root)
    return None


REPORT_NAME = re.compile(r"(junit|TEST-|test-?results?|results?|report|vitest|jest|playwright)"
                         r"[\w.-]*\.(xml|json)$", re.I)


def walk_files(root, max_depth=4):
    root = Path(root)
    for dirpath, dirnames, filenames in os.walk(root):
        depth = len(Path(dirpath).relative_to(root).parts)
        dirnames[:] = [] if depth >= max_depth else [
            d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".git")]
        for f in filenames:
            yield Path(dirpath) / f


def find_reports(root, since, globs=None):
    """Test reports written at or after `since` (epoch seconds): the configured globs, or
    likely-named files anywhere in the repo."""
    root = Path(root)
    if globs:
        found = [p for g in globs for p in root.glob(g) if p.is_file()
                 and not SKIP_DIRS & set(p.relative_to(root).parts[:-1])]
    else:
        found = [p for p in walk_files(root) if REPORT_NAME.search(p.name)]
    fresh = []
    for p in found:
        try:
            if p.stat().st_mtime >= since - 2 and p.stat().st_size < 50_000_000:
                fresh.append(p)
        except OSError:
            pass
    return sorted(set(fresh))


# text output of the usual runners, when there is no report file
TEXT_RULES = [
    # Playwright list/line reporter:  "  ✘  87 [proj] › e2e/a.spec.ts:400:3 › title (24.4s)"
    ("playwright", re.compile(r"^\s*(?:✘|×|x)\s+\d+\s+(?:\[(?P<project>[^\]]+)\]\s+›\s+)?"
                              r"(?P<file>[^\s:]+\.\w+):(?P<line>\d+):\d+\s+›\s+(?P<test>.+?)"
                              r"(?:\s+\(\d[\d.]*m?s\))?\s*$")),
    # Playwright end-of-run list: "  1) [proj] › e2e/a.spec.ts:400:3 › title ─────"
    ("playwright", re.compile(r"^\s{1,4}\d+\)\s+(?:\[(?P<project>[^\]]+)\]\s+›\s+)?"
                              r"(?P<file>[^\s:]+\.\w+):(?P<line>\d+):\d+\s+›\s+(?P<test>.+?)\s*─*\s*$")),
    # vitest: " FAIL  src/a.test.ts > suite > test"
    ("vitest", re.compile(r"^\s*FAIL\s+(?:\|\S+\|\s+)?(?P<file>\S+\.\w+)\s+>\s+(?P<test>.+?)\s*$")),
    # jest: "  ● suite › test"
    ("jest", re.compile(r"^\s{2}●\s+(?P<test>.+›.+?)\s*$")),
    # pytest short summary: "FAILED tests/test_a.py::test_x - AssertionError: ..."
    ("pytest", re.compile(r"^(?:FAILED|ERROR)\s+(?P<file>[^\s:]+\.py)::(?P<test>\S+)"
                          r"(?:\s+-\s+(?P<message>.*))?$")),
    # go: "--- FAIL: TestX (0.00s)"
    ("go", re.compile(r"^\s*--- FAIL:\s+(?P<test>\S+)")),
    # cargo: "test a::b ... FAILED"
    ("cargo", re.compile(r"^test\s+(?P<test>\S+)\s+\.\.\.\s+FAILED\s*$")),
    # python unittest: "FAIL: test_x (pkg.mod.Class.test_x)"
    ("unittest", re.compile(r"^(?:FAIL|ERROR):\s+(?P<test>\w+)\s+\((?P<file>[\w.]+)")),
    # node --test (TAP): "not ok 3 - name"
    ("node", re.compile(r"^\s*not ok \d+ - (?P<test>.+)$")),
]
ERROR_LINE = re.compile(r"\b(\w*Error|Exception|assert\w*|expected|panic)\b", re.I)


def parse_text(output):
    lines = ANSI.sub("", output or "").splitlines()
    out = []
    for i, line in enumerate(lines):
        for runner, rx in TEXT_RULES:
            m = rx.match(line)
            if not m:
                continue
            g = m.groupdict()
            msg = g.get("message") or ""
            if not msg:  # the first error-looking line soon after
                for nxt in lines[i + 1:i + 25]:
                    if any(r.match(nxt) for _, r in TEXT_RULES):
                        break
                    if ERROR_LINE.search(nxt):
                        msg = nxt.strip()
                        break
            ln = g.get("line")
            out.append(failure(runner, g["test"], g.get("file"), int(ln) if ln else None,
                               msg, g.get("project")))
            break
    # the same Playwright test from both of its lists: keep the entry with a message
    merged = {}
    for f in out:
        k = (f["runner"], f["file"], f["line"], f["test"], f["project"])
        if k not in merged or (f["message"] and not merged[k]["message"]):
            merged[k] = f
    return list(merged.values())


def collect_failures(root, output, since, globs=None):
    """(failures, source): from fresh report files if they list any, else from the text."""
    if globs is not False:
        found = []
        used = []
        for p in find_reports(root, since, globs or None):
            got = parse_report(p, root)
            if got:
                found += got
                used.append(rel(str(p), root))
        if found:
            return found, "reports: " + ", ".join(used[:5])
    found = parse_text(output)
    return found, ("verify output" if found else None)


def failure_list(failures, limit=20):
    rows = []
    for f in failures[:limit]:
        where = f["file"] or ""
        if where and f["line"]:
            where += f":{f['line']}"
        proj = f" [{f['project']}]" if f.get("project") else ""
        rows.append(f"- {f['test']}{proj}" + (f" ({where})" if where else "")
                    + (f"\n    {f['message'].splitlines()[0][:300]}" if f["message"] else ""))
    more = len(failures) - limit
    return "\n".join(rows) + (f"\n- ... and {more} more" if more > 0 else "")


# ---------------------------------------------------------------- reruns

def rerun_commands(failures, root):
    """Commands that rerun just these failed tests, or None when some can't be targeted."""
    by = {}
    for f in failures:
        by.setdefault(f["runner"], []).append(f)
    cmds = []
    for runner, fs in by.items():
        files = sorted({f["file"] for f in fs if f["file"]})
        if runner == "playwright":
            if not all(f["file"] and f["line"] for f in fs):
                return None
            targets = sorted({f"{f['file']}:{f['line']}" for f in fs})
            projects = sorted({f["project"] for f in fs if f.get("project")})
            cmds.append("npx playwright test " + " ".join(shlex.quote(t) for t in targets)
                        + "".join(f" --project={shlex.quote(p)}" for p in projects))
        elif runner in ("vitest", "jest", "vitest/jest"):
            if not all(f["file"] for f in fs):
                return None
            tool = runner if runner != "vitest/jest" else (
                "vitest" if "vitest" in json.dumps(package_scripts(root)) else "jest")
            cmds.append(("npx vitest run " if tool == "vitest" else "npx jest ")
                        + " ".join(shlex.quote(x) for x in files))
        elif runner == "pytest":
            ids = [f"{f['file']}::{f['test']}" for f in fs if f["file"]]
            if len(ids) != len(fs):
                return None
            cmds.append("python3 -m pytest " + " ".join(shlex.quote(i) for i in ids))
        else:
            return None  # go, cargo, unittest, node, junit: not targeted (yet)
    return cmds or None


PASS_PATTERNS = [
    r"^\s*(\d+) passed\b",                    # playwright, pytest summary
    r"\bTests\s+(?:\d+ \w+ \|\s+)*(\d+) passed",  # vitest
    r"\bTests:\s+(?:\d+ \w+, )*(\d+) passed",     # jest
    r"=+ (?:\d+ \w+, )*(\d+) passed",         # pytest "=== 3 passed in 0.1s ==="
]
FAIL_PATTERNS = [r"^\s*(\d+) failed\b", r"\b(\d+) failed\b"]


def passed_count(output):
    text = ANSI.sub("", output or "")
    best = 0
    for pat in PASS_PATTERNS:
        for m in re.finditer(pat, text, re.M):
            best = max(best, int(m.group(1)))
    return best


def failed_count(output):
    text = ANSI.sub("", output or "")
    return sum(int(m.group(1)) for m in re.finditer(r"^\s*(\d+) failed\b", text, re.M))


# ---------------------------------------------------------------- coverage

def rel(path, root):
    path = str(path)
    if not path:
        return path
    root = str(Path(root).resolve())
    if path.startswith("file://"):
        path = path[7:]
    if os.path.isabs(path):
        try:
            return os.path.relpath(os.path.realpath(path), root)
        except ValueError:
            return path
    return path[2:] if path.startswith("./") else path


COVERAGE_NAMES = ["coverage/lcov.info", "lcov.info", "coverage/coverage-final.json",
                  "coverage/cobertura-coverage.xml", "coverage.xml", "coverage.json",
                  "coverage/coverage.xml", "cover.out", "coverage.out", "coverage.txt"]


def find_coverage(root, since, configured=None):
    root = Path(root)
    names = configured if configured else COVERAGE_NAMES
    if configured is None:
        # monorepos: one level down too (packages/x/coverage/lcov.info)
        names = names + [f"*/{n}" for n in COVERAGE_NAMES[:4]] + [f"*/*/{n}" for n in COVERAGE_NAMES[:4]]
    found = []
    for n in names:
        for p in root.glob(n):
            if SKIP_DIRS & set(p.relative_to(root).parts[:-1]):
                continue
            try:
                if p.is_file() and p.stat().st_mtime >= since - 2:
                    found.append(p)
            except OSError:
                pass
    return sorted(set(found))


def parse_coverage(path, root):
    """{repo-relative path: (instrumented lines, covered lines)}, or None if unknown format."""
    text = Path(path).read_text(errors="replace")
    base = Path(path).parent
    cov = {}

    def add(file, line, hits):
        ins, hit = cov.setdefault(file, (set(), set()))
        ins.add(line)
        if hits:
            hit.add(line)

    if text.startswith(("TN:", "SF:")) or "\nSF:" in text[:2000]:
        cur = None
        for line in text.splitlines():
            if line.startswith("SF:"):
                p = line[3:].strip()
                if os.path.isabs(p):
                    cur = rel(p, root)
                else:  # relative to where the tool ran: the folder holding coverage/
                    tool_dir = base.parent if base.name == "coverage" else base
                    cur = rel(str(tool_dir / p), root)
            elif line.startswith("DA:") and cur:
                parts = line[3:].split(",")
                if len(parts) >= 2 and parts[0].isdigit():
                    add(cur, int(parts[0]), parts[1].strip() not in ("0", ""))
        return cov
    if text.startswith("mode:"):
        for line in text.splitlines()[1:]:
            m = re.match(r"^(.+?):(\d+)\.\d+,(\d+)\.\d+ \d+ (\d+)$", line)
            if m:
                for ln in range(int(m.group(2)), int(m.group(3)) + 1):
                    add(m.group(1), ln, int(m.group(4)) > 0)
        return cov
    if text.lstrip().startswith("<"):
        try:
            xml = ET.fromstring(text)
        except ET.ParseError:
            return None
        sources = [s.text.strip() for s in xml.iter("source") if s.text]
        for cls in xml.iter("class"):
            fn = cls.get("filename") or ""
            full = next((os.path.join(s, fn) for s in sources if os.path.exists(os.path.join(s, fn))), fn)
            f = rel(full, root)
            for ln in cls.iter("line"):
                n = ln.get("number")
                if n and n.isdigit():
                    add(f, int(n), (ln.get("hits") or "0") != "0")
        return cov or None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if isinstance(data, dict) and isinstance(data.get("files"), dict):  # coverage.py json
        for f, d in data["files"].items():
            for ln in d.get("executed_lines") or []:
                add(rel(f, root), ln, True)
            for ln in d.get("missing_lines") or []:
                add(rel(f, root), ln, False)
        return cov
    if isinstance(data, dict) and all(isinstance(v, dict) and "statementMap" in v
                                      for v in list(data.values())[:3]) and data:
        for f, d in data.items():  # istanbul coverage-final.json
            name = rel(d.get("path") or f, root)
            for sid, loc in (d.get("statementMap") or {}).items():
                line = (loc.get("start") or {}).get("line")
                if line:
                    add(name, line, (d.get("s") or {}).get(sid, 0) > 0)
        return cov
    return None


HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def changed_lines(diff_text):
    """{file: set of new-side line numbers} from `git diff -U0` output."""
    out, cur = {}, None
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            p = line[4:].strip()
            cur = None if p == "/dev/null" else (p[2:] if p.startswith("b/") else p)
        elif cur and line.startswith("@@"):
            m = HUNK.match(line)
            if m:
                start, count = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
                out.setdefault(cur, set()).update(range(start, start + count))
    return out


def ranges(lines):
    lines = sorted(lines)
    out, start, prev = [], None, None
    for n in lines:
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            out.append((start, prev))
            start = prev = n
    if start is not None:
        out.append((start, prev))
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in out)


CODE_EXT = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs", ".rb", ".java",
            ".kt", ".swift", ".vue", ".svelte", ".php", ".cs", ".c", ".cc", ".cpp", ".h"}
TEST_FILE = re.compile(r"(^|/)(tests?|__tests__|e2e|spec)/|[._-](test|spec)\.\w+$|_test\.go$|(^|/)test_[^/]+\.py$")


def coverage_summary(cov, changed, max_files=25):
    """Text: changed lines that the tests never ran, by file."""
    def match(f):
        if f in cov:
            return cov[f]
        hits = [k for k in cov if k.endswith("/" + f) or f.endswith("/" + k)]
        return cov[hits[0]] if len(hits) == 1 else None

    measured = uncovered_total = 0
    rows, absent = [], []
    for f in sorted(changed):
        if Path(f).suffix not in CODE_EXT or TEST_FILE.search(f):
            continue
        data = match(f)
        if data is None:
            absent.append(f)
            continue
        ins, hit = data
        relevant = changed[f] & ins
        miss = relevant - hit
        measured += len(relevant)
        uncovered_total += len(miss)
        if miss:
            rows.append((len(miss), f"- {f}: lines {ranges(miss)}"))
    rows.sort(key=lambda r: -r[0])
    head = (f"{measured} changed line(s) are measured by the coverage report; "
            f"{uncovered_total} of them were not run by any test.")
    body = "\n".join(r[1] for r in rows[:max_files])
    if len(rows) > max_files:
        body += f"\n- ... and {len(rows) - max_files} more file(s)"
    if absent:
        body += ("\nChanged source files that aren't in the coverage report at all (no test "
                 "loaded them, or they are only exercised by tests without coverage, such as "
                 "E2E): " + ", ".join(absent[:20]) + (" ..." if len(absent) > 20 else ""))
    return head + ("\n" + body if body.strip() else "")


# ---------------------------------------------------------------- condensing verify output

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
KEEP_WORDS = re.compile(r"error|fail|panic|exception|assert|traceback|timeout|✗|×|✘", re.I)


def shape(line):
    """A line with its quoted strings and numbers blanked, so similar lines compare equal."""
    line = re.sub(r"'[^']*'|\"[^\"]*\"|`[^`]*`", "S", line)
    return re.sub(r"\d+", "N", line).strip()


def condense_output(text, min_repeats=3, max_period=12):
    """Strip colour codes and collapse runs of repeated, similar lines or blocks (log noise
    such as a database NOTICE printed once per migration). Lines mentioning errors or
    failures collapse only into exact repeats, so no distinct failure is hidden. Returns
    (text, lines removed). Linear in practice: a run is skipped as a whole once collapsed."""
    lines = ANSI.sub("", text).replace("\r\n", "\n").split("\n")
    keep = [bool(KEEP_WORDS.search(l)) for l in lines]
    # lines mentioning failures only ever match exact copies of themselves
    shapes = [l.strip() if k else shape(l) for l, k in zip(lines, keep)]
    out, removed, i, n = [], 0, 0, len(lines)
    while i < n:
        best = None
        for k in range(1, max_period + 1):
            if i + k * min_repeats > n or not any(shapes[i:i + k]):
                continue
            block, reps = shapes[i:i + k], 1
            while shapes[i + reps * k:i + (reps + 1) * k] == block:
                reps += 1
            if reps >= min_repeats:
                best = (k, reps)
                break
        if best:
            k, reps = best
            out.extend(lines[i:i + k])
            out.append(f"[orchestrator] ... {reps - 1} more similar "
                       + (f"line(s)" if k == 1 else f"block(s) of {k} lines") + " omitted")
            removed += (reps - 1) * k
            i += reps * k
        else:
            out.append(lines[i])
            i += 1
    return "\n".join(out), removed


# A line reporting a passed test: vitest/jest/playwright ticks, pytest -v, go test, mocha.
PASS_LINE = re.compile(r"^\s*(?:[✓✔√]|PASS\b|--- PASS:|ok\s+\S|\S+::\S+\s+PASSED\b)")


def collapse_passing(text, min_run=3):
    """For a failed verify: runs of passed-test lines say nothing about what to fix, so each
    run becomes one count line. Returns (text, lines removed)."""
    out, run, removed = [], [], 0

    def flush():
        nonlocal removed
        if len(run) >= min_run:
            out.append(f"[orchestrator] ... {len(run)} passed-test line(s) omitted")
            removed += len(run)
        else:
            out.extend(run)
        run.clear()

    for line in text.split("\n"):
        if PASS_LINE.match(line):
            run.append(line)
        else:
            flush()
            out.append(line)
    flush()
    return "\n".join(out), removed
