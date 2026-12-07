# goalpost-guard

A report-only checker for pull requests. It compares two commits and lists changes that
can weaken a test suite or a CI gate, so that a reviewer sees them. Repository content is
read from Git objects only. It never checks out, imports or runs code from the pull request.
The pull request description is supplied separately (see "Inputs").

**Status: nothing runs this checker yet.** This directory holds the checker, its tests and
this contract. No workflow calls it. The workflow is a separate change with its own review.

## Inputs

- **Two commit IDs, base and head.** Each is 7 to 64 hexadecimal characters and must be the
  start of the ID of the commit it resolves to. An ID that Git resolves to something else (a
  branch or tag with a hexadecimal name, a tag object) is `INSPECTION INCOMPLETE`. The checker
  compares the merge base of the two commits with the head. The two commits must have exactly
  one merge base and the repository must hold full history (not a shallow clone). Otherwise
  the result is `INSPECTION INCOMPLETE`.
- **Sensitive-path config.** Extra sensitive globs can be listed one per line in
  `.github/goalpost-guard/sensitive-paths.txt`. The checker reads that file from the base commit
  it was given (not from the merge base and never from the head), at that path from the
  repository root, whatever the working directory. The file must be UTF-8 text
  with no byte-order mark and no NUL byte. Lines end at a line feed. Blank lines and lines that
  start with `#` are skipped. Globs use Python `fnmatchcase` syntax, so `*` also matches `/`.
- **The description.** It comes from the `PR_BODY` environment variable (or the one named by
  `--body-env`), from a file (`--body-file PATH`) or from standard input (`--body-file -`). A file
  and standard input are decoded as strict UTF-8. An environment variable is decoded by Python.
  A variable that is not set is read as an empty description, which is a body error.
- **The changed-file list.** It comes from `git diff-tree` with renames found by similarity. The
  list is checked as a whole: a truncated or malformed list is `INSPECTION INCOMPLETE`. A
  changed submodule entry (gitlink) is `INSPECTION INCOMPLETE`, because the checker never
  reads a submodule's content. Header fields are checked against the values Git writes (a known
  file mode, object IDs of 40 or 64 hex characters, one width per list), and the status letter is
  not cross-checked against the modes.

## What it reports

Every rule except `test-file-removed` and `sensitive-path` is a heuristic over lines and tokens.
A finding is a prompt for a reviewer. It is not a statement about what a test runner would do.

| Rule | Meaning |
| --- | --- |
| `test-file-removed` | A test file was deleted or moved out of test discovery. Discovery is by naming convention (see below), not by asking a test runner. |
| `case-removed` | Test functions or cases were removed (Python, JavaScript, TypeScript, Go). |
| `assertions-lowered` | The assertion count fell, for the file or (Python) for one scope that is kept on both sides: the module, a class, a test function or a helper function. |
| `skip-added` | A recognised skip, xfail or exclusive-test marker was added. |
| `ci-disabled` | A workflow gained `if: false` or `continue-on-error: true`. |
| `ci-ignore-failure` | A `\|\| true` token pair was added in one of the CI locations listed below. |
| `hardcoded-pass` | A heuristic: in one scope the count of real assertions fell and the count of literal passes rose. |
| `swallowed-error` | A bare or pass-only exception handler was added (Python), or an empty `catch` block (JavaScript, TypeScript). |
| `suppression-added` | A recognised lint or type suppression was added to non-test source (Python, JavaScript, TypeScript). |
| `sensitive-path` | A sensitive path changed (workflows, the approval policy, this directory, `CODEOWNERS`, extra globs). |

- **Test discovery is a naming convention.** A test file has a source-code suffix and either sits
  under a `test`, `tests`, `__tests__`, `spec`, `specs` or `e2e` directory (but not under `stubs` or
  `__mocks__`), or is named `test_*`, `*_test.*`, `*.test.*`, `*.spec.*` or `tests.py`. Paths under
  `vendor`, `vendored`, `third_party`, `third-party`, `node_modules`, `fixture`, `fixtures`,
  `__fixtures__`, `testdata` and `__snapshots__` are not read, except for the `sensitive-path` rule.
  Files under `stubs` or `__mocks__` inside a test directory are not read either.
- **Recognised markers.** Skips: `pytest.skip`, `pytest.xfail`, `self.skipTest`, `pytest.mark.skip`,
  `pytest.mark.skipif`, `pytest.mark.xfail`, `unittest.skip`, `unittest.skipIf`, `unittest.skipUnless`
  (Python, test and non-test files); `.skip`, `.only` and `xit` (JavaScript, TypeScript); `t.Skip`,
  `t.Skipf`, `t.SkipNow` (Go). Suppressions: `# noqa`, `# type: ignore`, `eslint-disable` (and its
  `-line` and `-next-line` forms), `@ts-ignore`, `@ts-nocheck`, in comments of non-test files only.
  No Go marker (such as `//nolint`) is recognised.
- **CI locations for `ci-ignore-failure`.** `run:` steps in `.github/workflows/*.yml` and `*.yaml`;
  `package.json` scripts named `ci`, `test`, `lint`, `check`, `build` or `coverage` (also with a
  `:suffix`); `Makefile`, `Jenkinsfile`, `.travis.yml`, `.gitlab-ci.yml`; files under `ci`, `.ci`,
  `.circleci` or `.buildkite` (of the file kinds listed under "States and exit codes"); `.sh` and
  `.bash` files under `.github/scripts/`; and scripts named `ci.sh`, `test.sh`, `check.sh` or
  `lint.sh`, also with a `-` or `_` suffix before `.sh`. The rule looks for the two tokens `||` and
  `true` side by side. It does not check where a command ends. Python files are parsed with `ast`
  only and are never read as shell lines, also under a CI directory.

## How a pull request answers a finding

The description needs exactly one `## Deviations from the brief` section. Closing hashes are
allowed (`## Deviations from the brief ##`). The section ends at the next ATX heading of any
level (`#` to `######`). Lines after it do not count as acknowledgements.

- With zero findings, write `None` on its own line (any letter case). Anything else in the
  section is a body error.
- With findings, give one line per reported file: `` - `exact/path` — reason of 15 characters or more ``.
  `None` is rejected when there is any finding.
- A sensitive path always needs its own line, even when the brief asked for the change.
- **Nothing else may be in the section.** Every visible line that is not blank must be the lone
  `None` or a valid line for a reported file. A note, a second line for the same file, a line
  for a file with no finding, a reason shorter than 15 characters, or a line that contains `<`
  is a body error. Put notes under another heading.
- A finding counts as acknowledged only when the description has no body error at all.
- Accepted line forms: the path, then `: ` or a spaced `-`, `–` or `—`, then the reason. The
  path may be wrapped in backticks. The line may start with a list marker (`-`, `*` or `+`).

The supported Markdown is small, and there is no Markdown parser:

- Lines end at a line feed, or at a carriage return and a line feed. A carriage return anywhere
  else is a body error. No other character ends a line.
- ATX headings at the top level, indented by at most three spaces.
- Fenced code (three or more backticks or tildes, indented by at most three spaces) and
  indented code (four spaces or a tab, after a blank line or after more indented code). A blank
  line holds only spaces and tabs. Lines inside code are not read, also inside the section. An
  indented line straight after a text line continues that text and is read as text. A backtick
  fence opener may not have a backtick later on the same line.
- HTML comments (`<!-- ... -->`) outside code, in two forms. A comment that starts its line
  (indented by at most three spaces) hides every line up to and including the line that holds
  `-->`, or the rest of the description if it is never closed. A comment that starts later on
  a line must close on that same line, and only the comment is hidden. A comment that starts
  later on a line and does not close there is a body error, wherever it is in the description.
- Block quotes, lists and HTML blocks are not recognised. Each line is read by its own text.
  Inside the section every line that is not blank must still be `None` or a valid line, so
  container syntax inside the section is a body error. Container syntax around the section
  heading itself is not detected (see "Known limits").

## States and exit codes

In plain-text runs the last line of output is exactly one state line, `goalpost-guard: <STATE>`.
With `--json` the same value is in the `state` field and no state line is printed. `--help`
or `-h`, as the only argument, prints usage and exits 0 with no state line. Next to other
arguments it is an invalid argument (`INSPECTION INCOMPLETE`).

The checker itself prints three states. With `--report-only` the second one is printed as
`POLICY FAILURE (report-only)`.

| State | Printed by | Exit code |
| --- | --- | --- |
| `PASS` | checker | 0 |
| `POLICY FAILURE` | checker | 1, or 0 with `--report-only` |
| `INSPECTION INCOMPLETE` | checker | 1 |

- Without `--report-only` a policy failure exits 1. That mode is for local use. The planned
  pilot workflow passes `--report-only`.
- `INSPECTION INCOMPLETE` means the checker could not read an input in full. It always exits 1.
  An incomplete inspection must never look like a clean diff. The causes are:
  - a bad commit ID, bad arguments, a Git failure, or any unexpected error;
  - a shallow repository, or commits with more than one merge base;
  - a truncated or malformed changed-file list, or a changed submodule entry;
  - a sensitive-path config that is not a regular file, or has a byte-order mark, a NUL byte or
    invalid UTF-8;
  - a file from the list below that cannot be read as stated there.
- **Which changed files are read, and how.** Only regular files (Git mode `100644` or `100755`)
  are read, on each side of the change, and only outside the excluded directories named above.
  Symbolic links are never read.
  - Files with a source-code suffix, `.json`, `.yml`, `.yaml`, `.cfg`, `.ini` or `.toml`, and files
    named `Makefile`, `Jenkinsfile`, `.coveragerc` or `.nycrc`: a NUL byte or an encoding error
    (UTF-8, or for `.py` the encoding the file declares) is `INSPECTION INCOMPLETE`.
  - `.py`: parsed with Python's `ast` module. Non-test files are also tokenized. A syntax
    error is `INSPECTION INCOMPLETE`. This is a parse, not a compile or an import.
  - `package.json`: parsed as strict JSON. Invalid JSON, a duplicate key anywhere, `NaN` or
    `Infinity`, a top level or `scripts` value that is not an object, or an inspected script
    that is not a string is `INSPECTION INCOMPLETE`.
  - Everything else in these files (JavaScript, TypeScript, Go, YAML, shell, other JSON) is read
    by line and token, with no syntax check. A malformed file of these kinds can still give `PASS`.
  - Every other file (for example Markdown, images, lock files) is not opened at all. It is
    checked by path only.
- Output holds rule names, fixed messages, counts and file paths. It never holds source text,
  description text, Git diagnostics or environment values.

## What the result means, and what it does not

- **The result is advisory.** `PASS` means the checker read its inputs in full and its heuristics
  found nothing unanswered. It is not proof that the diff is clean.
- **It is not merge evidence.** The check must not be cited as merge evidence, added to
  `ci.required` or enforced, without an invocation owned by the base branch and a new rule-file
  (P5) decision.

The points below describe the planned pilot workflow. No workflow exists yet, so each one is a
plan to be checked in that workflow's own review, not a fact about this directory:

- The workflow would add a fourth state, `NOT INSPECTED`, for a base commit that has no checker.
  With `--report-only` that makes three green states out of four, so a green job would not
  show that the checker ran.
- Under a `pull_request` trigger the workflow file comes from the pull request's own merge
  ref. Only this Python file would be read from the base commit.
- A red `INSPECTION INCOMPLETE` run would turn `approval-policy` red if the job name is not in
  `ci.ignore` in `.github/approval-policy.yml`. That is the intent: fix the cause, never waive it.
- A description edit would start a new run. It would not clear an older red run on the same head.
- The workflow must check out full history. A shallow checkout always gives `INSPECTION INCOMPLETE`.

## Known limits

The checker reads lines and tokens. It does not run a parser for JavaScript, YAML or shell.
Each limit below can hide a real change or flag a harmless one. None is a defect in a
report-only pilot. Every one must be dealt with before any decision to enforce the result.

- **JavaScript scopes are bare titles.** Two tests with the same title in different `describe`
  blocks share one scope.
- **`.each` rows in renames.** A renamed `.each` test can be paired with the wrong callback.
- **YAML and shell are read line by line.** Flow-style YAML, anchors, multi-line `if:` values,
  line continuations and failure-ignoring forms other than `|| true` are not seen.
- **Coverage threshold changes are not inspected.** Lowering or removing a threshold by itself gives `PASS`.
- **Suppressions in test files are not reported.** Languages other than Python, JavaScript,
  TypeScript and Go have no suppression check.
- **A comment opener inside an inline code span.** `<!--` inside backticks on a text line is
  still read as a comment opener. If it does not close on that line the description is a body
  error. Put such an example in a fenced block.
- **Paths that contain `<`, or that look like a link reference.** A line with `<` is a body
  error, so such a path cannot be acknowledged. A path such as `[x]` at the start of a line
  followed by `: ` is accepted by the checker but GitHub reads the line as a link reference
  definition and shows nothing.
- **`run:` forms not read.** A `run: |` with white space after the `|`, a `run:` whose command
  starts on the next line, a quoted key (`"run":`) and a space before the colon.
- **Shell words the tokenizer drops.** Text after a `#` inside a line (also in `$#` or `a#b`) is
  not read, and `|| true` straight before a `)` is not seen.
- **Markdown containers.** Block quotes, lists and HTML blocks are not parsed. A section
  heading that sits inside one (for example on an indented list line or inside an HTML block)
  can be read as a top-level heading. An indented line after a blank line inside a list item
  is read as code, though GitHub reads it as list content, so a comment opener there is missed.
- **Test file renamed inside a test directory.** Any source file under a test directory counts
  as a test file, so `tests/test_app.py` renamed to `tests/app_disabled.py` is not reported even
  if the runner no longer collects it.
- **JavaScript forms not recognised.** `xdescribe`, `fdescribe`, `fit` and `xtest`, and the
  tagged-template form of `.each`.
- **Python names reached another way.** A skip through an alias or a `from` import (`from
  unittest import skip`, `import pytest as pt`) is not reported. A test function must be named
  `test_*`.
- **Commands replaced by a no-op.** Only an added `|| true` is reported. A script changed to
  `true` or `echo skipped` is not, and `package.json` scripts under other names are not read.
- **Shell reading of non-shell files.** A JavaScript, TypeScript or Go file under a CI directory
  is also read as shell lines, so `a || true` in its code is reported. A Python file is parsed
  with `ast` only and is never read as shell lines, so `|| true` in its strings is not reported.
- **The default sensitive list is short.** It does not cover every rule file (for example
  `.github/scripts/`, `CLAUDE.md`, `AGENTS.md`). Add those with `sensitive-paths.txt`.
- **No regex-literal or nested-template lexing.** A JavaScript regex literal or a nested
  template string that holds quotes or braces can shift what the lexer sees after it.
- **Markers are keyed by scope.** When a test is renamed, a skip or swallowed-error marker
  that it already had is reported as new.
- **Per-test assertion loss is Python only.** JavaScript and Go are compared by file total,
  because their scopes are bare titles that never close.
- **Python forms not counted.** Assertions: helpers called through another name. Skips:
  `@unittest.expectedFailure`, `pytest.importorskip(...)` and `raise unittest.SkipTest`.
- **JavaScript skip forms not counted.** `skipIf`, `runIf`, `todo` and `fails` modifiers. A test
  written as `it.skipIf(condition)("title", ...)` is not counted as a case either.
- **Literal passes are matched narrowly.** Only `assert True`, `self.assertTrue(True)` and
  `expect(true).toBe(true)`. Other constant assertions count as real ones.
- **Test files without an extractor.** Cases and assertions are read for Python, JavaScript,
  TypeScript and Go only. For other test files (shell, Rust, Ruby, Java and so on) only a
  deleted or moved file is seen. The path and CI-command checks still apply to them.
- **Renames are paired by Git similarity.** A rename that Git does not detect shows as a
  deleted file and an added file.
- **Setext headings.** A Setext heading (a line underlined with `---` or `===`) does not end the
  deviations section, and a Setext section title is not recognised. ATX headings are handled.
  There is no Markdown parser.
- **Paths that contain a line break.** Such a path is reported but cannot be acknowledged,
  because an acknowledgement is one line. It stays unacknowledged (fails safe). No escape
  syntax exists.
- **Shell operators inside quoted data, and markers moved between commands.** `|| true` is found
  by token, and equal counts can hide a newly ignored command while quoted arguments can be
  counted.
- **Typed pass-only handlers.** A bare `except:` and a pass-only `except Exception:` are
  reported. A pass-only handler for another type (for example `except ValueError: pass`) is not.
- **Go test parameter name.** Go calls are read only when the `*testing.T` parameter is named `t`.
- **Renamed files.** A renamed file is acknowledged only by its new path. A line naming the old
  path leaves the finding unacknowledged.
- **Upper-case `.PY` suffix.** `is_test` ignores case but Python parsing does not, so such a file
  counts as a test file with no case or assertion facts.
- **No Git timeout.** Git calls have no timeout. A workflow that runs this checker must set one.
- **Skip markers in non-test Python.** `pytest.skip` and similar calls are also reported in
  non-test Python files, which can add findings.
- **An unreadable file on the base side.** A file that already fails to parse or decode on
  the base keeps every pull request that touches it at `INSPECTION INCOMPLETE`, including the
  one that repairs it. The same holds for a submodule entry and for a sensitive-path config
  with a byte-order mark. That case needs an owner decision. It is not waived by a lane.

## Tests

Standard library only, no network. Most cases are integration fixtures: each builds a
throwaway Git repository in a temporary directory and runs the checker as a subprocess. A few
are in-process checks (the changed-file list parser on crafted bytes, the unexpected-error
path with a mock, and the rule-label inventory). Run from the repository root:

```
python3 -I -m unittest discover -s .github/goalpost-guard/tests -v
```

No CI job runs these tests yet.
