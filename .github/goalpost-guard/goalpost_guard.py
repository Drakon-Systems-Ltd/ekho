#!/usr/bin/env python3
"""Review test and policy changes between Git commits without executing PR code."""
import argparse
import ast
from collections import Counter
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import subprocess
import sys
import tokenize

CONFIG = ".github/goalpost-guard/sensitive-paths.txt"
SENSITIVE = (".github/approval-policy.yml", ".github/workflows/*", ".github/goalpost-guard/*")
EXCLUDES = {"vendor", "vendored", "third_party", "third-party", "node_modules",
            "fixture", "fixtures", "__fixtures__", "testdata", "__snapshots__"}
JS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"}
CODE = JS | {".py", ".go", ".sh", ".bash", ".java", ".kt", ".kts", ".scala",
             ".rs", ".rb", ".php", ".cs", ".c", ".cc", ".cpp", ".swift", ".bats", ".feature"}
REVIEW = {"sensitive-path", "suppression-added"}
LABELS = {
    "test-file-removed": "test file deleted or moved out of test discovery",
    "case-removed": "test functions or cases removed",
    "assertions-lowered": "assertion count fell",
    "skip-added": "skip, xfail or exclusive test added",
    "ci-disabled": "disabled workflow condition or tolerated failure added",
    "ci-ignore-failure": "CI command now ignores failure",
    "hardcoded-pass": "literal pass replaced a real assertion",
    "swallowed-error": "bare exception handler or swallowed error added",
    "suppression-added": "source lint or type suppression added",
    "sensitive-path": "sensitive path changed",
}
SECTION = "Deviations from the brief"


class InputError(Exception):
    """An incomplete inspection must never look like a clean diff."""


def git(*args):
    run = subprocess.run(["git", "--no-replace-objects", *args], stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL)
    if run.returncode:
        raise InputError("Git could not read the requested commits, merge base or objects.")
    return run.stdout


# One record of `git diff-tree --raw -z`: a header of five fields, then one path (two for a rename).
# The modes and ID widths are the ones Git writes (SHA-1 or SHA-256).
MODE, OID = rb"(000000|100644|100755|120000|160000)", rb"([0-9a-f]{40}|[0-9a-f]{64})"
RECORD = re.compile(rb":" + MODE + b" " + MODE + b" " + OID + b" " + OID + b" "
                    rb"(?:[ADMT]\0([^\0]+)|R\d+\0([^\0]+)\0([^\0]+))\0")


def changes(base, head):
    # NUL framing handles tabs/newlines. Object IDs avoid pathspecs, checkout filters,
    # textconv, symlink traversal and dependencies on the runner's working tree.
    # The diff scope is pinned on the command line, so ambient Git config cannot narrow it.
    raw = git("diff-tree", "-r", "--no-commit-id", "--no-abbrev", "--raw", "-z", "--find-renames",
              "--no-ext-diff", "--ignore-submodules=none", "--no-relative", base, head, "--")
    # Read the whole stream or nothing: it must be complete records from the first byte to
    # the last, each ending in NUL. There is no early stop on an empty field.
    widths = {len(oid) for m in RECORD.finditer(raw) for oid in m.group(3, 4)}  # one per repository
    if not re.fullmatch(b"(?:" + RECORD.pattern + b")*", raw) or len(widths) > 1:
        raise InputError("Git returned an incomplete or malformed list of changed files.")
    for m in RECORD.finditer(raw):
        oldmode, newmode, oldid, newid = (m[n].decode("ascii") for n in (1, 2, 3, 4))
        old, new = os.fsdecode(m[5] or m[6]), os.fsdecode(m[5] or m[7])
        if "160000" in (oldmode, newmode):  # a submodule's content is never read
            raise InputError("Cannot inspect a submodule (gitlink) change at " + ascii(new))
        yield old, new, oldmode, newmode, oldid, newid


TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "e2e"}


def is_test(path):
    p = PurePosixPath(path.lower())
    return (p.suffix in CODE and
            ((bool(set(p.parts[:-1]) & TEST_DIRS)
              and not set(p.parts[:-1]) & {"stubs", "__mocks__"})
             or p.name.startswith("test_") or p.stem.endswith(("_test", ".test", ".spec"))
             or (p.suffix == ".py" and p.name == "tests.py")))


@dataclass
class Facts:
    cases: Counter = field(default_factory=Counter)
    callbacks: dict = field(default_factory=dict)
    real: Counter = field(default_factory=Counter)
    literal: Counter = field(default_factory=Counter)
    markers: Counter = field(default_factory=Counter)
    scopes: set = field(default_factory=lambda: {()})  # Python only: module, classes, functions

    def mark(self, rule, signature):
        self.markers[rule, signature] += 1


def suppressions(facts, comment):
    for marker in re.findall(r"(?:#\s*(?:noqa\b|type:\s*ignore\b)|\beslint-disable(?:-next-line|-line)?\b|@ts-(?:ignore|nocheck)\b)", comment):
        facts.mark("suppression-added", marker)


def python_facts(src, facts, test):
    tree = ast.parse(src)
    def visit(node, scope):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            scope += (node.name,)
            facts.scopes.add(scope)
            if test and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                facts.cases[scope] += 1
                for dec in node.decorator_list:
                    if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                            and dec.func.attr == "parametrize" and len(dec.args) >= 2
                            and isinstance(dec.args[1], (ast.List, ast.Tuple))):
                        for case in dec.args[1].elts:
                            facts.cases[scope + (ast.dump(case),)] += 1
        if isinstance(node, ast.Assert) and test:
            hard = isinstance(node.test, ast.Constant) and node.test.value is True
            (facts.literal if hard else facts.real)[scope] += 1
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)):
            owner, attr = node.func.value.id, node.func.attr
            if (owner, attr) in {("pytest", "skip"), ("pytest", "xfail"), ("self", "skipTest")}:
                facts.mark("skip-added", (scope, owner + "." + attr))
            elif not test:
                pass
            elif owner == "pytest" and attr in {"raises", "warns", "fail"}:
                facts.real[scope] += 1
            elif owner == "self" and (attr.startswith("assert") or attr == "fail"):
                hard = (attr == "assertTrue" and bool(node.args)
                        and isinstance(node.args[0], ast.Constant) and node.args[0].value is True)
                (facts.literal if hard else facts.real)[scope] += 1
        if isinstance(node, ast.Attribute) and node.attr in {"skip", "skipif", "xfail", "skipIf", "skipUnless"}:
            dotted = ast.unparse(node)
            if dotted in {"pytest.mark.skip", "pytest.mark.skipif", "pytest.mark.xfail",
                          "unittest.skip", "unittest.skipIf", "unittest.skipUnless"}:
                facts.mark("skip-added", (scope, dotted))
        if isinstance(node, ast.ExceptHandler):
            generic = (isinstance(node.type, ast.Name) and node.type.id == "Exception")
            if node.type is None or (generic and all(isinstance(s, ast.Pass) for s in node.body)):
                facts.mark("swallowed-error", (scope, "bare" if node.type is None else "pass"))
        for child in ast.iter_child_nodes(node):
            visit(child, scope)
    visit(tree, ())
    if not test:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                suppressions(facts, tok.string)


# Preserve literal test titles as data. Comments and strings cannot manufacture
# calls, assertions or catch blocks. This is a lexer, not a JS runtime.
TOKEN = re.compile(r"""//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|[\w$]+|[^\s]""")
def brace_facts(src, facts, test, go):
    tokens = []
    for m in TOKEN.finditer(src):
        token = m[0]
        if token.startswith(("//", "/*")):
            if not test:
                suppressions(facts, token)
        else:
            tokens.append(token)
    tokens += [""] * 10
    scope = ""
    for i, token in enumerate(tokens[:-10]):
        a, b, c, d, e, f, g, h = tokens[i+1:i+9]
        if go:
            if test and token == "func" and re.fullmatch(r"Test(?:[^a-z].*)?", a) and b == "(":
                scope = a
                facts.cases[scope] += 1
            if token == "t" and a == "." and c == "(":
                if b in {"Skip", "Skipf", "SkipNow"}:
                    facts.mark("skip-added", (scope, b))
                elif test and b in {"Error", "Errorf", "Fatal", "Fatalf"}:
                    facts.real[scope] += 1
                elif test and b == "Run":
                    facts.cases[(scope, d)] += 1
            continue
        if token in {"it", "test", "describe", "xit", "suite", "context", "specify"} and (i == 0 or tokens[i-1] != "."):
            pos = i + 1
            modifier = ""
            while tokens[pos] == "." and tokens[pos+1] in {"skip", "only", "concurrent", "each", "describe", "serial"}:
                if tokens[pos+1] in {"skip", "only"}:
                    modifier = tokens[pos+1]
                pos += 2
            if tokens[pos] == "(":
                title = tokens[pos+1]
                if "each" in tokens[i:pos]:
                    # Walk the data argument to reach the actual parametrized test title.
                    depth = 1
                    end = pos + 1
                    while end < len(tokens) and depth:
                        depth += (tokens[end] == "(") - (tokens[end] == ")")
                        end += 1
                    if tokens[end:end+1] == ["("]:
                        pos = end
                        title = tokens[pos+1]
                if token in {"it", "test", "xit", "specify"} and test:
                    scope = title
                    facts.cases[title] += 1
                    # Remember an unambiguous callback for literal-title-only renames.
                    if tokens[pos+2] == "," and facts.cases[title] == 1:
                        end = pos + 3
                        depth = 1
                        while end < len(tokens) and depth:
                            depth += (tokens[end] == "(") - (tokens[end] == ")")
                            end += 1
                        if not depth:
                            facts.callbacks[title] = tuple(tokens[pos+3:end-1])
                if modifier or token == "xit":
                    facts.mark("skip-added", (title, modifier or token))
        if test and token == "expect" and a == "(" and (i == 0 or tokens[i-1] != "."):
            hard = (b, c, d, e, f, g, h) == ("true", ")", ".", "toBe", "(", "true", ")")
            (facts.literal if hard else facts.real)[scope] += 1
        if token == "catch":
            pos = i + 1
            if tokens[pos] == "(":
                while pos < len(tokens) and tokens[pos] not in {")", "{"}:
                    pos += 1
                pos += 1
            if tokens[pos:pos+2] == ["{", "}"]:
                facts.mark("swallowed-error", scope)


def workflow(path):
    return path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml"))


def shell_facts(command, facts):
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars="|&;")
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        # A single line of a multiline shell statement may have an open quote.
        words = command.split()
    for left, right in zip(words, words[1:]):
        if left == "||" and right == "true":
            facts.mark("ci-ignore-failure", "shell")


def strict_json(src):
    def reject_constant(value):
        raise ValueError("non-standard JSON constant: " + value)
    def pairs(items):
        if len({key for key, _ in items}) != len(items):
            raise ValueError("duplicate key")
        return dict(items)
    return json.loads(src, object_pairs_hook=pairs, parse_constant=reject_constant)


def ci_facts(path, src, facts):
    p = PurePosixPath(path)
    if workflow(path):
        run_indent = None
        for line in src.splitlines():
            stripped = line.lstrip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(line) - len(stripped)
            if run_indent is not None and indent > run_indent:
                shell_facts(stripped, facts)
                continue
            run_indent = None
            field_match = re.match(r"^(?P<prefix>-\s+)?(?P<key>if|continue-on-error|run):\s*(?P<val>.*)", stripped)
            if not field_match:
                continue
            key, val = field_match["key"], field_match["val"]
            if key == "run":
                if re.fullmatch(r"[|>][\d+-]*(?:\s+#.*)?", val):
                    run_indent = indent + len(field_match["prefix"] or "")
                else:
                    shell_facts(val.strip().strip("\"'"), facts)
            else:
                val = val.split("#", 1)[0].strip().strip("\"'").strip()
                val = re.sub(r"^\$\{\{\s*|\s*\}\}$", "", val).lower()
                if (key, val) in {("if", "false"), ("continue-on-error", "true")}:
                    facts.mark("ci-disabled", key)
    elif p.name == "package.json":
        package = strict_json(src)  # an empty or blank blob is invalid JSON, so it is incomplete
        if not isinstance(package, dict) or not isinstance(package.get("scripts", {}), dict):
            raise InputError("Cannot inspect package scripts at " + ascii(path))
        for key, value in package.get("scripts", {}).items():
            if re.match(r"^(?:ci|test|lint|check|build|coverage)(?:$|:)", key):
                if not isinstance(value, str):
                    raise InputError("Cannot inspect package scripts at " + ascii(path))
                shell_facts(value, facts)
    elif (p.name in {"Makefile", "Jenkinsfile", ".travis.yml", ".gitlab-ci.yml"}
          or set(p.parts[:-1]) & {"ci", ".ci", ".circleci", ".buildkite"}
          or (path.startswith(".github/scripts/") and p.suffix in {".sh", ".bash"})
          or re.fullmatch(r"(?:ci|test|check|lint)(?:[-_].*)?\.sh", p.name)):
        for line in src.splitlines():
            shell_facts(line, facts)


def facts_for(path, oid, mode, test):
    facts = Facts()
    if not mode.startswith("100"):
        return facts
    p = PurePosixPath(path)
    if (p.suffix.lower() not in CODE | {".json", ".yml", ".yaml", ".cfg", ".ini", ".toml"}
            and p.name not in {"Makefile", "Jenkinsfile", ".coveragerc", ".nycrc"}):
        return facts
    if not test and set(p.parts[:-1]) & TEST_DIRS and set(p.parts[:-1]) & {"stubs", "__mocks__"}:
        return facts
    data = git("cat-file", "blob", oid)
    if b"\0" in data:
        raise InputError("Cannot inspect binary source at " + ascii(path))
    try:
        if p.suffix == ".py":
            encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
            python_facts(data.decode(encoding), facts, test)
        else:
            src = data.decode("utf-8-sig")
            if p.suffix in JS | {".go"}:
                brace_facts(src, facts, test, p.suffix == ".go")
            ci_facts(path, src, facts)
    except (ValueError, SyntaxError, tokenize.TokenError, LookupError, RecursionError) as err:
        raise InputError("Cannot inspect " + ascii(path) + " (" + type(err).__name__ + ").") from err
    return facts


def removed_cases(before, after):
    removed = before.cases - after.cases
    added = after.cases - before.cases
    def unique_callbacks(facts, titles):
        return Counter(facts.callbacks[t] for t in titles if t in facts.callbacks and facts.cases[t] == 1)
    renames = unique_callbacks(before, removed) & unique_callbacks(after, added)
    return sum(removed.values()) - sum(renames.values())


def scope_drops(before, after):
    # A Python scope that still exists but asserts less is a loss even when the file total
    # holds. JS and Go scopes are bare titles that never close, so they are not compared.
    old, new = before.real + before.literal, after.real + after.literal
    return sum(1 for scope, count in old.items()
               if scope in after.scopes and new[scope] < count)


def scan(base, head, patterns):
    findings = []
    for old, new, om, nm, oi, ni in changes(base, head):
        rules = {}
        for p in dict.fromkeys([old, new]):
            if PurePosixPath(p).name == "CODEOWNERS" or any(fnmatchcase(p, pat) for pat in patterns):
                rules["sensitive-path"] = LABELS["sensitive-path"]
        old_live = not EXCLUDES.intersection(PurePosixPath(old.lower()).parts[:-1])
        new_live = not EXCLUDES.intersection(PurePosixPath(new.lower()).parts[:-1])
        was_test = om.startswith("100") and old_live and is_test(old)
        now_test = nm.startswith("100") and new_live and is_test(new)
        if was_test and not now_test:
            rules["test-file-removed"] = LABELS["test-file-removed"]
        before = facts_for(old, oi, om, was_test) if old_live else Facts()
        after = facts_for(new, ni, nm, now_test) if new_live else Facts()
        if was_test and now_test:
            lost = removed_cases(before, after)
            if lost:
                rules["case-removed"] = f"{lost} test functions or cases removed"
            counts = [sum(f.real.values()) + sum(f.literal.values()) for f in (before, after)]
            if counts[1] < counts[0]:
                rules["assertions-lowered"] = f"assertions fell from {counts[0]} to {counts[1]}"
            elif scope_drops(before, after):
                rules["assertions-lowered"] = (
                    f"assertions fell in {scope_drops(before, after)} test scope(s) kept on both sides")
            if (before.real - after.real).keys() & (after.literal - before.literal).keys():
                rules["hardcoded-pass"] = LABELS["hardcoded-pass"]
        for rule, _ in after.markers - before.markers:
            rules[rule] = LABELS[rule]
        for rule, message in sorted(rules.items()):
            findings.append({"path": new, "rule": rule, "message": message,
                             "review": "needs owner/second-model review" if rule in REVIEW else None})
    return findings


FENCE = re.compile(r" {0,3}(`{3,}(?!.*`)|~{3,})(.*)")  # no backtick in a backtick fence's info string


def deviation_lines(body):
    lines = []
    active = False
    sections = 0
    fence = ""
    text = body.replace("\r\n", "\n")
    # A lone carriage return is rejected anywhere, so it is looked for before comments and code.
    comment, code, blank, odd = False, False, True, "\r" in text
    for line in text.split("\n"):  # only LF, or CR LF, ends a line
        if comment:  # a comment block hides every line up to and including the one that closes it
            comment = "-->" not in line
            continue
        fence_line = FENCE.fullmatch(line)
        if fence:
            if fence_line and fence_line[1].startswith(fence) and not fence_line[2].strip(" \t"):
                fence = ""
            continue
        if fence_line:
            fence = fence_line[1]
            continue
        # An indented line is code only after a blank line or more indented code. After a
        # text line it continues that text, so a comment opener on it is not code.
        code = line.startswith(("    ", "\t")) and (code or blank)
        blank = not line.strip(" \t")
        if code:
            continue
        if re.match(r" {0,3}<!--", line):
            comment = "-->" not in line
            continue
        # Elsewhere a comment must close on the line where it opens. One that does not cannot
        # be read with certainty: the body is rejected.
        line = re.sub(r"<!--.*?-->", "", line)
        if "<!--" in line:
            odd = True
        # Any ATX heading (levels 1 to 6, optional closing hashes) ends the section.
        heading = re.fullmatch(r" {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*", line)
        if heading:
            active = heading[1] == "##" and heading[2] == SECTION
            sections += int(active)
        elif active and line.strip(" \t"):
            lines.append(line.strip(" \t"))
    return None if odd else sections, lines


ACK_LINE = re.compile(r"^(?:[-*+]\s+)?(?:`([^`]+)`|(.+?))(?::\s+|\s+[-–—]\s+)(\S.*)$")


def apply_body(body, findings):
    errors = []
    sections, lines = deviation_lines(body)
    reasons = []
    none = False
    stray = False
    for line in lines:
        m = ACK_LINE.fullmatch(line)
        if line.casefold() == "none":
            none = True
        elif m and "<" not in line and len(m[3].strip()) >= 15 and (m[1] or m[2]) in {f["path"] for f in findings}:
            reasons.append(m[1] or m[2])
        else:
            stray = True
    if sections is None:
        errors.append("An HTML comment must start its line or close on it. A lone carriage return is not allowed.")
    elif sections != 1:
        errors.append("Include exactly one '## Deviations from the brief' section.")
    elif not lines:
        errors.append("The deviations section is blank.")
    elif none and (findings or len(lines) != 1):
        errors.append("Write None alone and only when there are zero findings.")
    elif not findings and not none:
        errors.append("Write None alone when there are zero findings.")
    elif stray or len(reasons) != len(set(reasons)):
        errors.append("Give one line per reported file, once each, and nothing else in the section.")
    for f in findings:
        f["acknowledged"] = f["path"] in reasons and not errors
    return errors


def inspect(args):
    commits = []
    for rev in [args.base, args.head]:
        if not re.fullmatch(r"[0-9a-fA-F]{7,64}", rev):
            raise InputError("Provide hexadecimal base and head commit IDs.")
        commits.append(git("rev-parse", "--verify", rev + "^{commit}").decode().strip())
        if not commits[-1].startswith(rev.lower()):  # the ID named a ref or a tag, not this commit
            raise InputError("Provide hexadecimal base and head commit IDs.")
    base, head = commits
    if git("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise InputError("The repository history is shallow, so the merge base is not certain.")
    start, *others = git("merge-base", "--all", base, head).decode().split()
    if others:
        raise InputError("The commits have more than one merge base.")
    patterns = list(SENSITIVE) + args.sensitive_path
    entry = git("ls-tree", "-z", "--full-tree", base, "--", CONFIG)
    if entry:
        mode, kind, oid = entry.partition(b"\t")[0].split()
        if not mode.startswith(b"100") or kind != b"blob":
            raise InputError("Sensitive paths config must be a regular file on the base.")
        data = git("cat-file", "blob", oid.decode())
        if data.startswith(b"\xef\xbb\xbf") or b"\0" in data:
            raise InputError("Sensitive paths config must be UTF-8 text with no BOM and no NUL.")
        lines = data.decode("utf-8").split("\n")
        patterns += [s.strip() for s in lines if s.strip() and not s.lstrip().startswith("#")]
    body = os.environ.get(args.body_env, "")
    if args.body_file:
        body = (sys.stdin.buffer.read() if args.body_file == "-" else Path(args.body_file).read_bytes()).decode("utf-8")
    findings = scan(start, head, patterns)
    errors = apply_body(body, findings)
    return {"passed": not errors and all(f["acknowledged"] for f in findings),
            "findings": findings, "body_errors": errors, "input_error": None}


# The last output line is always exactly one of these states. The workflow that
# calls the checker owns a fourth state, NOT INSPECTED, for a base without it.
STATE_PREFIX = "goalpost-guard:"
PASS, POLICY, INCOMPLETE = "PASS", "POLICY FAILURE", "INSPECTION INCOMPLETE"


class Parser(argparse.ArgumentParser):
    def error(self, message):
        if "--json" in sys.argv[1:]:
            print(json.dumps({"passed": False, "findings": [], "body_errors": [], "state": INCOMPLETE,
                              "input_error": "Invalid arguments. See --help."}, sort_keys=True))
            self.exit(1)
        print(self.format_usage() + "Invalid arguments. See --help.")
        print(STATE_PREFIX, INCOMPLETE)
        self.exit(1)


def main():
    parser = Parser(description=__doc__, add_help=False)
    parser.add_argument("base")
    parser.add_argument("head")
    body = parser.add_mutually_exclusive_group()
    body.add_argument("--body-file", metavar="PATH", help="read UTF-8 body, or - for stdin")
    body.add_argument("--body-env", default="PR_BODY", help="body environment variable (default PR_BODY)")
    parser.add_argument("--sensitive-path", action="append", default=[], metavar="GLOB")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--report-only", action="store_true",
                        help="log policy failures without failing the pilot job; inspection errors still fail")
    if sys.argv[1:] in (["-h"], ["--help"]):
        parser.print_help()
        return 0
    args = parser.parse_args()
    try:
        report = inspect(args)
    except Exception as err:  # fail closed: any unexpected error is an incomplete inspection
        # Never print Git diagnostics, source text, body text or environment values.
        detail = str(err) if isinstance(err, InputError) else type(err).__name__
        report = {"passed": False, "findings": [], "body_errors": [], "input_error": detail}
    if report["input_error"]:
        state = INCOMPLETE
    elif report["passed"]:
        state = PASS
    else:
        state = POLICY + (" (report-only)" if args.report_only else "")
    report["state"] = state
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        if report["input_error"]:
            print("Inspection incomplete:", report["input_error"])
        for err in report["body_errors"]:
            print("PR body:", err)
        for f in report["findings"]:
            status = "acknowledged" if f["acknowledged"] else "silent"
            review = " | needs owner/second-model review" if f["review"] else ""
            print(f"  [{status}] {ascii(f['path'])} | {f['rule']} | {f['message']}{review}")
        if not report["input_error"]:
            print(f"{len(report['findings'])} finding(s)")
        print(STATE_PREFIX, state)
    # Only an incomplete inspection, or a policy failure outside report-only mode, fails the job.
    return int(state not in {PASS, POLICY + " (report-only)"})


if __name__ == "__main__":
    sys.exit(main())
