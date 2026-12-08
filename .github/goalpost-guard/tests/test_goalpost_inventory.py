#!/usr/bin/env python3
"""Tests for goalpost_inventory.py. Standard library only, no network.

Run from the repository root:
    python3 -I -m unittest discover -s .github/goalpost-guard/tests -p "test_goalpost_inventory.py" -v

Each case builds a throwaway Git repository in a temporary directory, commits an
ordinary base and head, and runs the checker as a subprocess.
"""
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "goalpost_inventory.py")
PREFIX = "goalpost-inventory: "
INCOMPLETE = PREFIX + "INCOMPLETE"
SOURCE = "def total(a, b):\n    return a + b\n"
TEST = "def test_total():\n    assert total(1, 2) == 3\n"


def git(cwd, *args):
    cfg = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    return subprocess.run(["git", *cfg, *args], cwd=cwd, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL).stdout.decode().strip()


class Repo:
    def __init__(self, case):
        tmp = tempfile.TemporaryDirectory()
        case.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        git(self.dir, "init", "-q")

    def write(self, path, text):
        full = os.path.join(self.dir, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(text)

    def commit(self, files=None, remove=(), move=()):
        for path, text in (files or {}).items():
            self.write(path, text)
        for path in remove:
            git(self.dir, "rm", "-q", path)
        for old, new in move:
            os.makedirs(os.path.dirname(os.path.join(self.dir, new)) or self.dir, exist_ok=True)
            git(self.dir, "mv", old, new)
        git(self.dir, "add", "-A")
        git(self.dir, "commit", "-q", "-m", "c")
        return git(self.dir, "rev-parse", "HEAD")

    def run(self, *args):
        run = subprocess.run([sys.executable, "-I", SCRIPT, *args], cwd=self.dir,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return run.returncode, run.stdout.decode().splitlines(), run.stderr.decode()


class InventoryTests(unittest.TestCase):
    def pair(self, base_files, **head):
        repo = Repo(self)
        base = repo.commit(base_files)
        return repo, base, repo.commit(**head)

    def test_removed(self):
        repo, base, head = self.pair({"src/app.py": SOURCE, "tests/test_app.py": TEST},
                                     remove=["tests/test_app.py"])
        self.assertEqual(repo.run(base, head)[:2],
                         (0, ["removed 'tests/test_app.py'", PREFIX + "COMPLETE 1 row(s)"]))

    def test_renamed_inside_test_tree(self):
        repo, base, head = self.pair({"tests/test_app.py": TEST},
                                     move=[("tests/test_app.py", "tests/unit/test_app.py")])
        self.assertEqual(repo.run(base, head)[:2], (0, [
            "renamed 'tests/test_app.py' -> 'tests/unit/test_app.py'", PREFIX + "COMPLETE 1 row(s)"]))

    def test_renamed_out_of_test_tree(self):
        repo, base, head = self.pair({"tests/test_app.py": TEST},
                                     move=[("tests/test_app.py", "docs/app_notes.py")])
        self.assertEqual(repo.run(base, head)[:2], (0, [
            "renamed 'tests/test_app.py' -> 'docs/app_notes.py' (new path is not a test path)",
            PREFIX + "COMPLETE 1 row(s)"]))

    def test_deleted_non_test_file_has_no_row(self):
        repo, base, head = self.pair({"src/app.py": SOURCE, "src/util.py": SOURCE},
                                     remove=["src/util.py"])
        self.assertEqual(repo.run(base, head)[:2], (0, [PREFIX + "COMPLETE 0 row(s)"]))

    def test_edited_test_file_has_no_row(self):
        repo, base, head = self.pair({"tests/test_app.py": TEST},
                                     files={"tests/test_app.py": TEST + "\n# edited\n"})
        self.assertEqual(repo.run(base, head)[:2], (0, [PREFIX + "COMPLETE 0 row(s)"]))

    def test_rename_with_an_edit_is_removed_not_renamed(self):
        repo = Repo(self)
        base = repo.commit({"tests/test_app.py": TEST})
        repo.write("tests/test_new.py", TEST + "assert True\n")
        head = repo.commit(remove=["tests/test_app.py"])
        self.assertEqual(repo.run(base, head)[:2],
                         (0, ["removed 'tests/test_app.py'", PREFIX + "COMPLETE 1 row(s)"]))

    def test_test_path_table(self):
        paths = ["Test/a.txt", "x/__tests__/a.js", "x/SPECS/a.js", "e2e/a.js", "src/test_a.py",
                 "src/a_test.go", "src/a.test.ts", "src/a.spec.ts", "tests/fixtures/stub.json"]
        others = ["src/app.py", "src/contest.py", "src/a_tests.py", "src/atest.py", "src/a.spec"]
        repo, base, head = self.pair({p: "x\n" for p in paths + others}, remove=paths + others)
        code, lines, _ = repo.run(base, head)
        self.assertEqual(code, 0)
        self.assertEqual(lines[-1], PREFIX + f"COMPLETE {len(paths)} row(s)")
        self.assertEqual(sorted(l.split(" ", 1)[1] for l in lines[:-1]), sorted(ascii(p) for p in paths))

    def test_symlink_and_non_ascii_path(self):
        repo = Repo(self)
        os.symlink("target", os.path.join(repo.dir, "test_link.py"))
        repo.write("tests/café.py", TEST)
        base = repo.commit({"src/app.py": SOURCE})
        head = repo.commit(remove=["test_link.py", "tests/café.py"])
        self.assertEqual(repo.run(base, head)[:2],
                         (0, ["removed 'tests/caf\\xe9.py'", PREFIX + "COMPLETE 1 row(s)"]))

    def test_incomplete_inputs(self):
        repo, base, head = self.pair({"tests/test_app.py": TEST}, remove=["tests/test_app.py"])
        for args in ([], [base], [base, head, head], [base, "zzz"], [base[:7], head[:7]],
                     [base, "0" * 40], ["--help"], [base, head, "--json"], ["HEAD", head]):
            code, lines, err = repo.run(*args)
            self.assertEqual((code, lines, err), (1, [INCOMPLETE], ""), args)

    def test_shallow_clone_is_incomplete(self):
        repo = Repo(self)
        repo.commit({"src/app.py": SOURCE})
        base = repo.commit({"tests/test_app.py": TEST})
        head = repo.commit(remove=["tests/test_app.py"])
        clone = tempfile.TemporaryDirectory()
        self.addCleanup(clone.cleanup)
        git(clone.name, "clone", "-q", "--depth", "2", "file://" + repo.dir, clone.name + "/c")
        shallow = Repo.__new__(Repo)
        shallow.dir = clone.name + "/c"
        self.assertEqual(git(shallow.dir, "rev-parse", "--is-shallow-repository"), "true")
        self.assertEqual(git(shallow.dir, "cat-file", "-t", base), "commit")  # both commits exist
        code, lines, err = shallow.run(base, head)
        self.assertEqual((code, lines, err), (1, [INCOMPLETE], ""))


if __name__ == "__main__":
    unittest.main()
