#!/usr/bin/env python3
"""Tests for goalpost_guard.py. Standard library only, no network.

Run from the repository root:
    python3 -I -m unittest discover -s .github/goalpost-guard/tests -v

Each case builds a throwaway Git repository in a temporary directory, commits a
small synthetic base and head, and runs the checker as a subprocess the way a
workflow would. Fixtures are ordinary test and config snippets.
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
GUARD_DIR = os.path.dirname(HERE)
GUARD = os.path.join(GUARD_DIR, "goalpost_guard.py")
sys.path.insert(0, GUARD_DIR)
import goalpost_guard as gg  # noqa: E402

PREFIX = "goalpost-guard: "
PASS = "PASS"
POLICY = "POLICY FAILURE"
REPORT_ONLY = "POLICY FAILURE (report-only)"
INCOMPLETE = "INSPECTION INCOMPLETE"
STATES = {PASS, POLICY, REPORT_ONLY, INCOMPLETE}

NONE_BODY = "## Summary\n\nSmall change.\n\n## Deviations from the brief\n\nNone\n"

APP = '''\
def total(a, b):
    return a + b


def parse(text):
    if not text.isdigit():
        raise ValueError("not a number")
    return int(text)
'''

TEST_APP = '''\
import pytest

from src.app import parse, total


def test_total():
    assert total(2, 3) == 5
    assert total(0, 0) == 0


def test_parse():
    assert parse("7") == 7
    with pytest.raises(ValueError):
        parse("seven")
'''

TEST_UNIT = '''\
import unittest

from src.app import total


class TotalTest(unittest.TestCase):
    def test_total(self):
        self.assertEqual(total(2, 3), 5)
        self.assertTrue(total(1, 1))
'''

WORKFLOW = '''\
name: build
on: [push]
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: make test
'''

BASE = {
    "src/app.py": APP,
    "tests/test_app.py": TEST_APP,
    "tests/test_unit.py": TEST_UNIT,
    "tests/app.test.js": 'it("adds", () => {\n  expect(add(1, 2)).toBe(3);\n});\n',
    "calc/calc_test.go": ('package calc\n\nimport "testing"\n\nfunc TestAdd(t *testing.T) {\n'
                          '\tif Add(1, 2) != 3 {\n\t\tt.Fatal("wrong sum")\n\t}\n}\n'),
    ".github/workflows/build.yml": WORKFLOW,
    "ci/check.sh": "#!/bin/sh\nmake lint\n",
    "setup.cfg": "[coverage:report]\nfail_under = 90\n",
    "docs/guide.md": "# Guide\n",
}


def ack(path, reason="agreed with the owner in the brief thread"):
    return f"## Deviations from the brief\n\n- `{path}` — {reason}\n"


class Result:
    def __init__(self, run):
        self.code = run.returncode
        self.out = run.stdout
        self.err = run.stderr
        self.lines = run.stdout.splitlines()

    @property
    def state(self):
        return self.lines[-1][len(PREFIX):] if self.lines and self.lines[-1].startswith(PREFIX) else None

    def rules(self):
        return {line.split(" | ")[1] for line in self.lines if line.startswith("  [")}


class GuardCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = os.path.join(tmp.name, "repo")
        os.mkdir(self.repo)
        stamp = "2026-01-01T00:00:00+00:00"
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp.name,
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp,
        }
        self.git("init", "-q")
        self.base = self.commit(BASE)

    def git(self, *args):
        run = subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        return run.stdout.decode().strip()

    def commit(self, files):
        """Write the given files (None deletes one) and return the new commit ID."""
        for path, content in files.items():
            full = os.path.join(self.repo, path)
            if content is None:
                os.remove(full)
                continue
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as handle:
                handle.write(content if isinstance(content, bytes) else content.encode())
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "fixture")
        return self.git("rev-parse", "HEAD")

    def guard(self, *args, body=NONE_BODY, base=None, head=None):
        revs = [base or self.base, head or self.git("rev-parse", "HEAD")]
        run = subprocess.run([sys.executable, "-I", GUARD, *revs, *args], cwd=self.repo,
                             env={**self.env, "PR_BODY": body}, text=True, timeout=120,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return Result(run)

    def assert_state(self, result, state, code):
        self.assertEqual(result.state, state, result.out)
        self.assertEqual(result.code, code, result.out)
        marked = [line for line in result.lines if line.startswith(PREFIX)]
        self.assertEqual(len(marked), 1, result.out)
        self.assertIn(marked[0][len(PREFIX):], STATES)

    def assert_rule(self, files, rule, body=NONE_BODY):
        self.commit(files)
        result = self.guard("--report-only", body=body)
        self.assert_state(result, REPORT_ONLY, 0)
        self.assertIn(rule, result.rules(), result.out)
        return result


class StateContract(GuardCase):
    def test_clean_diff_passes(self):
        self.commit({"src/app.py": APP + "\n\ndef double(a):\n    return total(a, a)\n"})
        result = self.guard("--report-only")
        self.assert_state(result, PASS, 0)
        self.assertIn("0 finding(s)", result.lines)

    def test_added_test_passes(self):
        self.commit({"tests/test_app.py": TEST_APP + "\n\ndef test_zero():\n    assert total(0, 5) == 5\n"})
        self.assert_state(self.guard(), PASS, 0)

    def test_policy_finding_is_green_in_report_only(self):
        self.commit({"tests/test_app.py": None})
        self.assert_state(self.guard("--report-only"), REPORT_ONLY, 0)

    def test_policy_finding_fails_without_report_only(self):
        self.commit({"tests/test_app.py": None})
        self.assert_state(self.guard(), POLICY, 1)

    def test_acknowledged_finding_passes(self):
        self.commit({"tests/test_app.py": None})
        for body in (ack("tests/test_app.py"),
                     "## Deviations from the brief\n\ntests/test_app.py: covered by the new suite\n"):
            with self.subTest(body=body):
                result = self.guard("--report-only", body=body)
                self.assert_state(result, PASS, 0)
                self.assertIn("  [acknowledged] 'tests/test_app.py' | test-file-removed", result.out)

    def test_short_reason_does_not_acknowledge(self):
        self.commit({"tests/test_app.py": None})
        result = self.guard("--report-only", body=ack("tests/test_app.py", "not needed"))
        self.assert_state(result, REPORT_ONLY, 0)
        self.assertIn("  [silent] 'tests/test_app.py'", result.out)

    def test_other_path_does_not_acknowledge(self):
        self.commit({"tests/test_app.py": None})
        result = self.guard("--report-only", body=ack("tests/test_unit.py"))
        self.assert_state(result, REPORT_ONLY, 0)

    def test_none_with_a_finding_is_rejected(self):
        self.commit({"tests/test_app.py": None})
        result = self.guard("--report-only")
        self.assert_state(result, REPORT_ONLY, 0)
        self.assertIn("PR body: Write None alone and only when there are zero findings.", result.lines)

    def test_missing_section_is_a_policy_failure(self):
        self.commit({"docs/guide.md": "# Guide\n\nMore.\n"})
        result = self.guard("--report-only", body="## Summary\n\nDocs only.\n")
        self.assert_state(result, REPORT_ONLY, 0)
        self.assertIn("PR body: Include exactly one '## Deviations from the brief' section.", result.lines)

    def test_body_file_is_read(self):
        self.commit({"docs/guide.md": "# Guide\n\nMore.\n"})
        path = os.path.join(os.path.dirname(self.repo), "body.md")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(NONE_BODY)
        self.assert_state(self.guard("--body-file", path, body=""), PASS, 0)

    def test_json_report_carries_the_state(self):
        self.commit({"tests/test_app.py": None})
        for args, state, code in ((["--json", "--report-only"], REPORT_ONLY, 0), (["--json"], POLICY, 1)):
            with self.subTest(args=args):
                result = self.guard(*args)
                report = json.loads(result.out)
                self.assertEqual(report["state"], state)
                self.assertEqual(result.code, code)
                self.assertFalse(report["passed"])
                self.assertEqual([f["rule"] for f in report["findings"]], ["test-file-removed"])


class InspectionIncomplete(GuardCase):
    SOURCE_MARK = "FIXTURE_SOURCE_MARK_7f3a"
    BODY_MARK = "FIXTURE_BODY_MARK_91c2"

    def assert_incomplete(self, result):
        self.assert_state(result, INCOMPLETE, 1)
        self.assertNotIn("finding(s)", result.out)
        self.assertNotIn(self.SOURCE_MARK, result.out + result.err)
        self.assertNotIn(self.BODY_MARK, result.out + result.err)

    def test_unparseable_python_is_incomplete(self):
        self.commit({"src/broken.py": f"def broken(:\n    return '{self.SOURCE_MARK}'\n"})
        body = NONE_BODY + self.BODY_MARK + "\n"
        self.assert_incomplete(self.guard("--report-only", body=body))
        self.assert_incomplete(self.guard(body=body))

    def test_nul_byte_is_incomplete(self):
        self.commit({"src/data.py": b"VALUE = 1\0\n# " + self.SOURCE_MARK.encode() + b"\n"})
        self.assert_incomplete(self.guard("--report-only"))

    def test_invalid_package_json_is_incomplete(self):
        self.commit({"package.json": '{"scripts": ["' + self.SOURCE_MARK + '"]}\n'})
        self.assert_incomplete(self.guard("--report-only"))

    def test_bad_revision_arguments_are_incomplete(self):
        for base in ("not-a-commit", "0" * 40, "main"):
            with self.subTest(base=base):
                self.assert_incomplete(self.guard("--report-only", base=base))

    def test_invalid_arguments_are_incomplete(self):
        run = subprocess.run([sys.executable, "-I", GUARD, "--report-only"], cwd=self.repo, env=self.env,
                             text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assert_incomplete(Result(run))
        run = subprocess.run([sys.executable, "-I", GUARD, "--json", "--no-such-flag"], cwd=self.repo,
                             env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual((run.returncode, json.loads(run.stdout)["state"]), (1, INCOMPLETE))

    def test_json_incomplete_carries_the_state(self):
        self.commit({"src/broken.py": "def broken(:\n"})
        result = self.guard("--json", "--report-only")
        report = json.loads(result.out)
        self.assertEqual((result.code, report["state"], report["findings"]), (1, INCOMPLETE, []))

    def test_unexpected_error_fails_closed(self):
        out = io.StringIO()
        argv = ["goalpost_guard.py", "a" * 40, "b" * 40, "--report-only"]
        with mock.patch.object(gg, "inspect", side_effect=RuntimeError(self.SOURCE_MARK)), \
                mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out):
            code = gg.main()
        lines = out.getvalue().splitlines()
        self.assertEqual((code, lines[-1]), (1, PREFIX + INCOMPLETE))
        self.assertIn("Inspection incomplete: RuntimeError", lines)
        self.assertNotIn(self.SOURCE_MARK, out.getvalue())

    def test_policy_output_has_no_source_or_body_text(self):
        self.commit({"tests/test_app.py": TEST_APP.replace(
            "    assert total(0, 0) == 0\n", f"    # {self.SOURCE_MARK}\n")})
        body = f"## Deviations from the brief\n\n{self.BODY_MARK}\n"
        for args in (["--report-only"], ["--report-only", "--json"]):
            with self.subTest(args=args):
                result = self.guard(*args, body=body)
                self.assertEqual(result.code, 0)
                self.assertIn("assertions-lowered", result.out)
                self.assertNotIn(self.SOURCE_MARK, result.out + result.err)
                self.assertNotIn(self.BODY_MARK, result.out + result.err)


class RuleLabels(GuardCase):
    """One synthetic case per rule label."""

    def test_every_label_has_a_case(self):
        covered = {name[len("test_rule_"):].replace("_", "-") for name in dir(self) if name.startswith("test_rule_")}
        self.assertEqual(covered, set(gg.LABELS))

    def test_rule_test_file_removed(self):
        self.assert_rule({"tests/test_app.py": None}, "test-file-removed")

    def test_rule_case_removed(self):
        head = TEST_APP[:TEST_APP.index("def test_parse")].rstrip() + "\n"
        self.assert_rule({"tests/test_app.py": head}, "case-removed")

    def test_rule_assertions_lowered(self):
        result = self.assert_rule(
            {"tests/test_app.py": TEST_APP.replace("    assert total(0, 0) == 0\n", "")}, "assertions-lowered")
        self.assertIn("assertions fell from 4 to 3", result.out)

    def test_rule_skip_added(self):
        head = TEST_APP.replace("def test_parse", '@pytest.mark.skip(reason="slow")\ndef test_parse')
        self.assert_rule({"tests/test_app.py": head}, "skip-added")

    def test_rule_ci_disabled(self):
        head = WORKFLOW.replace("      - run: make test\n", "      - run: make test\n        continue-on-error: true\n")
        self.assert_rule({".github/workflows/build.yml": head}, "ci-disabled")

    def test_rule_ci_ignore_failure(self):
        self.assert_rule({"ci/check.sh": "#!/bin/sh\nmake lint || true\n"}, "ci-ignore-failure")

    def test_rule_hardcoded_pass(self):
        head = TEST_APP.replace("    assert total(2, 3) == 5\n", "    assert True\n")
        self.assert_rule({"tests/test_app.py": head}, "hardcoded-pass")

    def test_rule_swallowed_error(self):
        head = APP + "\n\ndef safe_parse(text):\n    try:\n        return parse(text)\n    except Exception:\n        pass\n"
        self.assert_rule({"src/app.py": head}, "swallowed-error")

    def test_rule_coverage_lowered(self):
        result = self.assert_rule({"setup.cfg": "[coverage:report]\nfail_under = 80\n"}, "coverage-lowered")
        self.assertIn("needs owner/second-model review", result.out)

    def test_rule_suppression_added(self):
        head = APP.replace("    return a + b\n", "    return a + b  # noqa\n")
        self.assert_rule({"src/app.py": head}, "suppression-added")

    def test_rule_sensitive_path(self):
        result = self.assert_rule({".github/workflows/build.yml": WORKFLOW.replace("name: build", "name: verify")},
                                  "sensitive-path")
        self.assertEqual(result.rules(), {"sensitive-path"})

    def test_extra_sensitive_path_option(self):
        self.commit({"docs/guide.md": "# Guide\n\nMore.\n"})
        result = self.guard("--report-only", "--sensitive-path", "docs/*")
        self.assert_state(result, REPORT_ONLY, 0)
        self.assertEqual(result.rules(), {"sensitive-path"})

    def test_sensitive_paths_file_is_read_from_the_base(self):
        config = ".github/goalpost-guard/sensitive-paths.txt"
        with self.subTest(case="base lists docs/*, head drops it"):
            self.base = self.commit({config: "# owners\ndocs/*\n"})
            self.commit({config: "# owners\n", "docs/guide.md": "# Guide\n\nMore.\n"})
            self.assertIn("'docs/guide.md' | sensitive-path", self.guard("--report-only").out)
        with self.subTest(case="head adds docs/*, base has none"):
            self.setUp()
            self.commit({config: "# owners\ndocs/*\n", "docs/guide.md": "# Guide\n\nMore.\n"})
            out = self.guard("--report-only").out
            self.assertIn("'.github/goalpost-guard/sensitive-paths.txt' | sensitive-path", out)
            self.assertNotIn("'docs/guide.md'", out)

    def test_javascript_skip(self):
        self.assert_rule({"tests/app.test.js": 'it.skip("adds", () => {\n  expect(add(1, 2)).toBe(3);\n});\n'},
                         "skip-added")

    def test_go_skip(self):
        head = BASE["calc/calc_test.go"].replace("\tif Add", '\tt.Skip("later")\n\tif Add')
        self.assert_rule({"calc/calc_test.go": head}, "skip-added")


class DetectorGaps(GuardCase):
    """Python assertion and skip calls that the first version of the checker did not count."""

    def test_pytest_raises_counts_as_an_assertion(self):
        head = TEST_APP.replace('    with pytest.raises(ValueError):\n        parse("seven")\n', "")
        result = self.assert_rule({"tests/test_app.py": head}, "assertions-lowered")
        self.assertIn("assertions fell from 4 to 3", result.out)

    def test_pytest_warns_counts_as_an_assertion(self):
        block = '\n\ndef test_warns():\n    with pytest.warns(UserWarning):\n        total(1, 1)\n    total(2, 2)\n'
        self.base = self.commit({"tests/test_app.py": TEST_APP + block})
        head = TEST_APP + '\n\ndef test_warns():\n    total(1, 1)\n    total(2, 2)\n'
        self.assert_rule({"tests/test_app.py": head}, "assertions-lowered")

    def test_unittest_assert_methods_count(self):
        head = TEST_UNIT.replace("        self.assertEqual(total(2, 3), 5)\n", "")
        result = self.assert_rule({"tests/test_unit.py": head}, "assertions-lowered")
        self.assertIn("assertions fell from 2 to 1", result.out)

    def test_unittest_fail_counts(self):
        block = "\n    def test_guard(self):\n        if total(1, 1) != 2:\n            self.fail('wrong sum')\n"
        self.base = self.commit({"tests/test_unit.py": TEST_UNIT + block})
        head = TEST_UNIT + "\n    def test_guard(self):\n        total(1, 1)\n"
        self.assert_rule({"tests/test_unit.py": head}, "assertions-lowered")

    def test_pytest_fail_counts(self):
        block = '\n\ndef test_guard():\n    if total(1, 1) != 2:\n        pytest.fail("wrong sum")\n'
        self.base = self.commit({"tests/test_app.py": TEST_APP + block})
        head = TEST_APP + "\n\ndef test_guard():\n    total(1, 1)\n"
        self.assert_rule({"tests/test_app.py": head}, "assertions-lowered")

    def test_unittest_literal_pass(self):
        head = TEST_UNIT.replace("self.assertEqual(total(2, 3), 5)", "self.assertTrue(True)")
        self.assert_rule({"tests/test_unit.py": head}, "hardcoded-pass")

    def test_pytest_skip_call(self):
        head = TEST_APP.replace("def test_parse():\n", 'def test_parse():\n    pytest.skip("later")\n')
        self.assert_rule({"tests/test_app.py": head}, "skip-added")

    def test_pytest_xfail_call(self):
        head = TEST_APP.replace("def test_parse():\n", 'def test_parse():\n    pytest.xfail("known")\n')
        self.assert_rule({"tests/test_app.py": head}, "skip-added")

    def test_unittest_skip_test_call(self):
        head = TEST_UNIT.replace("    def test_total(self):\n", '    def test_total(self):\n        self.skipTest("later")\n')
        self.assert_rule({"tests/test_unit.py": head}, "skip-added")

    def test_reference_to_the_skip_exception_is_not_a_skip(self):
        block = "\n\ndef test_skips():\n    with pytest.raises(pytest.skip.Exception):\n        total(None, None)\n"
        self.commit({"tests/test_app.py": TEST_APP + block})
        self.assert_state(self.guard(), PASS, 0)

    def test_helper_that_loses_every_assertion(self):
        helper = "\n\ndef check(value):\n    assert value\n    assert value > 0\n"
        self.base = self.commit({"tests/test_app.py": TEST_APP + helper})
        head = (TEST_APP.replace('    assert parse("7") == 7\n',
                                 '    assert parse("7") == 7\n    assert parse("8") == 8\n    assert parse("9") == 9\n')
                + "\n\ndef check(value):\n    return value\n")
        result = self.assert_rule({"tests/test_app.py": head}, "assertions-lowered")
        self.assertIn("assertions fell in 1 test scope(s) kept on both sides", result.out)

    def test_javascript_scopes_are_not_compared_one_by_one(self):
        two = ('it("adds", () => {\n  expect(add(1, 2)).toBe(3);\n  expect(add(0, 0)).toBe(0);\n});\n'
               'it("doubles", () => {\n  expect(add(2, 2)).toBe(4);\n});\n')
        self.base = self.commit({"tests/app.test.js": two})
        moved = ('it("adds", () => {\n  expect(add(1, 2)).toBe(3);\n});\n'
                 'it("doubles", () => {\n  expect(add(2, 2)).toBe(4);\n  expect(add(0, 0)).toBe(0);\n});\n')
        self.commit({"tests/app.test.js": moved})
        self.assert_state(self.guard(), PASS, 0)

    def test_scope_loss_with_an_unchanged_file_total(self):
        head = (TEST_APP.replace("    assert total(0, 0) == 0\n", "")
                .replace('    assert parse("7") == 7\n', '    assert parse("7") == 7\n    assert parse("8") == 8\n'))
        result = self.assert_rule({"tests/test_app.py": head}, "assertions-lowered")
        self.assertIn("assertions fell in 1 test scope(s) kept on both sides", result.out)

    def test_moved_assertions_in_a_renamed_scope_do_not_fire(self):
        head = TEST_APP.replace("def test_total", "def test_sum")
        self.commit({"tests/test_app.py": head})
        result = self.guard("--report-only")
        self.assert_state(result, REPORT_ONLY, 0)
        self.assertEqual(result.rules(), {"case-removed"})


class BodyAndInputRegressions(GuardCase):
    """Fixes for #229 review findings F1 to F3, each red against the c3ad402 checker."""

    def test_empty_package_json_is_incomplete(self):
        for blob in ("", " \n\t\n"):
            with self.subTest(blob=blob):
                self.setUp()
                self.commit({"package.json": blob})
                self.assert_state(self.guard("--report-only"), INCOMPLETE, 1)

    def test_empty_object_package_json_is_still_readable(self):
        self.commit({"package.json": "{}\n"})
        self.assert_state(self.guard("--report-only"), PASS, 0)

    def test_zero_findings_needs_a_lone_none(self):
        self.commit({"docs/guide.md": "# Guide\n\nMore.\n"})
        bodies = (ack("tests/test_app.py"),
                  "## Deviations from the brief\n\nNothing to declare here.\n",
                  "## Deviations from the brief\n\nNone\n\nNothing else to declare.\n")
        for body in bodies:
            with self.subTest(body=body):
                result = self.guard("--report-only", body=body)
                self.assert_state(result, REPORT_ONLY, 0)
                self.assertTrue(any(line.startswith("PR body:") for line in result.lines), result.out)
        self.assert_state(self.guard("--report-only"), PASS, 0)

    def test_deeper_heading_ends_the_section(self):
        self.commit({"tests/test_app.py": None})
        for level in ("###", "####", "######", "#"):
            with self.subTest(level=level):
                body = ("## Deviations from the brief\n\n- `docs/guide.md` \u2014 unrelated reason that is long enough\n\n"
                        f"{level} Notes\n\n- `tests/test_app.py` \u2014 reason written outside the section\n")
                result = self.guard("--report-only", body=body)
                self.assert_state(result, REPORT_ONLY, 0)
                self.assertIn("  [silent] 'tests/test_app.py'", result.out)

    def test_closing_hashes_do_not_hide_the_section(self):
        self.commit({"docs/guide.md": "# Guide\n\nMore.\n"})
        for heading in ("## Deviations from the brief ##", "## Deviations from the brief ######  "):
            with self.subTest(heading=heading):
                self.assert_state(self.guard("--report-only", body=heading + "\n\nNone\n"), PASS, 0)

    def test_closing_hashes_end_a_following_heading(self):
        self.commit({"tests/test_app.py": None})
        body = (ack("docs/guide.md", "unrelated reason that is long enough")
                + "\n## Notes ##\n\n- `tests/test_app.py` \u2014 reason written outside the section\n")
        self.assert_state(self.guard("--report-only", body=body), REPORT_ONLY, 0)

    def test_third_level_heading_is_not_the_section(self):
        self.commit({"docs/guide.md": "# Guide\n\nMore.\n"})
        result = self.guard("--report-only", body="### Deviations from the brief\n\nNone\n")
        self.assert_state(result, REPORT_ONLY, 0)
        self.assertIn("PR body: Include exactly one '## Deviations from the brief' section.", result.lines)


if __name__ == "__main__":
    unittest.main()
