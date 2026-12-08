# Goalpost inventory

A report-only list of test files that were deleted or moved between two commits.
Nothing runs it: no workflow, hook or policy uses it. It never passes, fails or judges a change.

```
python3 -I .github/goalpost-guard/goalpost_inventory.py <base-commit> <head-commit>
```

Input is exactly two full hexadecimal commit IDs (40 or 64 characters). Nothing else: no PR
text, environment variable, config file, flag or JSON mode. The diff runs from the merge base of the
two commits to the head.

Output is one line per row, with each path printed using Python `ascii()`, then one last line:

- `goalpost-inventory: COMPLETE <n> row(s)`, exit 0, whatever the row count.
- `goalpost-inventory: INCOMPLETE`, exit 1, for malformed input, a shallow repository, no single
  merge base, unreadable objects, a submodule change or any other error. No Git or source text is printed.

`COMPLETE 0 row(s)` means no row below matched. It does not mean no test was removed: see "Not checked".

## Rows

| Row | Reported when |
| --- | --- |
| `removed` | Git record status `D`, old mode `100644` or `100755`, old path is a test path |
| `renamed` | Git record status `R100` (identical content), old mode `100644` or `100755`, old path is a test path. Prints old and new path, and adds `(new path is not a test path)` when that is so |

## Test path

Compared on the ASCII-lowercased path.

| A path is a test path when |
| --- |
| any directory part is one of `test`, `tests`, `__tests__`, `spec`, `specs`, `e2e` |
| or the file name starts with `test_` |
| or the file name without its last extension ends with `_test`, `.test` or `.spec` |

There is no extension list, vendor exclusion or stub or mock exclusion. A deleted fixture or stub
under a test directory is listed. Over-listing is intended.

## Not checked

File contents of any kind, test case counts, assertions, skips, suppressions, sensitive paths,
workflows, shell, YAML, Markdown, the PR description, a rename with any edit (it shows as `removed`
plus a new file), symlinks, submodules, mode changes, added files and any test file whose path the table above does not match.

## Tests

```
python3 -I -m unittest discover -s .github/goalpost-guard/tests -p "test_goalpost_inventory.py" -v
```

Each case builds a throwaway Git repository from ordinary commits. One named test covers each row.
