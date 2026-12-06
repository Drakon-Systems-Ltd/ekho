# goalpost-guard

A report-only checker for pull requests. It compares two commits and lists changes that
can weaken a test suite or a CI gate, so that a reviewer sees them. It reads Git objects
only. It never checks out, imports or runs code from the pull request.

**Status: nothing runs this checker yet.** This directory holds the checker, its tests and
this contract. No workflow calls it. The workflow is a separate change with its own review.

## What it reports

| Rule | Meaning |
| --- | --- |
| `test-file-removed` | A test file was deleted or moved out of test discovery. |
| `case-removed` | Test functions or cases were removed. |
| `assertions-lowered` | The assertion count fell, for the file or (Python) for one function that is still there. |
| `skip-added` | A skip, xfail or exclusive test was added. |
| `ci-disabled` | A workflow gained `if: false` or `continue-on-error: true`. |
| `ci-ignore-failure` | A CI command now ends in `\|\| true`. |
| `hardcoded-pass` | A real assertion was replaced by a literal pass. |
| `swallowed-error` | A bare or empty exception handler was added. |
| `coverage-lowered` | A coverage threshold was lowered or removed. |
| `suppression-added` | A lint or type suppression was added to source. |
| `sensitive-path` | A sensitive path changed (workflows, the approval policy, this directory, `CODEOWNERS`). |

Extra sensitive globs can be listed one per line in `.github/goalpost-guard/sensitive-paths.txt`.
The checker reads that file from the base commit, never from the head.

## How a pull request answers a finding

The description needs exactly one `## Deviations from the brief` section. Closing hashes are
allowed (`## Deviations from the brief ##`). The section ends at the next ATX heading of any
level (`#` to `######`). Lines after it do not count as acknowledgements.

- With zero findings, write `None` on its own line. Anything else in the section is a body error.
- With findings, give one line per file: `` - `exact/path` — reason of 15 characters or more ``.
  `None` is rejected when there is any finding.
- A sensitive path always needs its own line, even when the brief asked for the change.

## States and exit codes

In plain-text runs the last line of output is exactly one state line, `goalpost-guard: <STATE>`.
With `--json` the same value is in the `state` field and no state line is printed. `--help`
prints usage and exits 0 with no state line.

| State | Printed by | Exit code | Job colour |
| --- | --- | --- | --- |
| `PASS` | checker | 0 | green |
| `POLICY FAILURE (report-only)` | checker, with `--report-only` | 0 | green |
| `INSPECTION INCOMPLETE` | checker | 1 | **red** |
| `NOT INSPECTED` | the calling workflow, when the base commit has no checker | 0 | green |

- Without `--report-only` a policy failure prints `POLICY FAILURE` and exits 1. That mode is for
  local use. The pilot always passes `--report-only`.
- `INSPECTION INCOMPLETE` means the checker could not read everything: a file that does not
  parse, binary content in a source file, a bad commit ID, bad arguments or an unexpected error.
  It is red on purpose. An incomplete inspection must never look like a clean diff.
- Output holds rule names, fixed messages, counts and file paths. It never holds source text,
  description text, Git diagnostics or environment values.

## What the result means, and what it does not

- **The result is advisory.** A green job is not proof that the checker ran or that the diff
  is clean. Three of the four states are green.
- **It is not merge evidence.** Under a `pull_request` trigger the workflow file comes from
  the pull request's own merge ref. Only this Python file is read from the base commit. So
  the check must not be cited as merge evidence, added to `ci.required` or enforced, without
  an invocation owned by the base branch and a new rule-file (P5) decision.
- **A red run does block the merge, once a workflow runs it.** `goalpost-guard` is not in
  `ci.ignore` in `.github/approval-policy.yml`, so a red `INSPECTION INCOMPLETE` turns
  `approval-policy` red. That is intended. Fix the cause. It is never waived.
- **A description edit starts a new run.** It does not clear an older red run on the same
  head. That needs a new push.

## Known limits

The checker reads lines and tokens. It does not run a parser for JavaScript, YAML or shell.
Each limit below can hide a real change or flag a harmless one. None is a defect in a
report-only pilot. Every one must be dealt with before any decision to enforce the result.

- **JavaScript scopes are bare titles.** Two tests with the same title in different `describe`
  blocks share one scope.
- **`.each` rows in renames.** A renamed `.each` test can be paired with the wrong callback.
- **YAML and shell are read line by line.** Flow-style YAML, anchors, multi-line `if:` values,
  line continuations and failure-ignoring forms other than `|| true` are not seen.
- **Coverage values inside JSON script strings** (for example a `package.json` script) are
  grouped by flag name, not by command.
- **No regex-literal or nested-template lexing.** A JavaScript regex literal or a nested
  template string that holds quotes or braces can shift what the lexer sees after it.
- **Markers are keyed by scope.** When a test is renamed, a skip or swallowed-error marker
  that it already had is reported as new.
- **Thresholds are paired by sorted value.** When one key has several values, a lowered value
  can be paired with the wrong old value.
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
  deleted or moved file is seen.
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
  one that repairs it. That case needs an owner decision. It is not waived by a lane.

## Tests

Standard library only, no network. Each case builds a throwaway Git repository in a
temporary directory. Run from the repository root:

```
python3 -I -m unittest discover -s .github/goalpost-guard/tests -v
```

No CI job runs these tests yet.
