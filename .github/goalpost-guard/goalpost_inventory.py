#!/usr/bin/env python3
"""List deleted or moved test files between two Git commits. Report only: it never judges them."""
import os
from pathlib import PurePosixPath
import re
import subprocess
import sys

PREFIX = "goalpost-inventory:"
TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "e2e"}
REGULAR = {"100644", "100755"}
LOWER = {c: c + 32 for c in range(ord("A"), ord("Z") + 1)}  # ASCII-only lowercase


class InputError(Exception):
    """An incomplete inventory must never look like an empty one."""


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
                    rb"(?:([ADMT])\0([^\0]+)|(R\d+)\0([^\0]+)\0([^\0]+))\0")


def changes(base, head):
    # NUL framing handles tabs/newlines. Object IDs avoid pathspecs, checkout filters,
    # textconv, symlink traversal and dependencies on the runner's working tree.
    # The diff scope is pinned on the command line, so ambient Git config cannot narrow it.
    raw = git("diff-tree", "-r", "--no-commit-id", "--no-abbrev", "--raw", "-z", "--find-renames=100%",
              "--no-ext-diff", "--ignore-submodules=none", "--no-relative", base, head, "--")
    # Read the whole stream or nothing: it must be complete records from the first byte to
    # the last, each ending in NUL. There is no early stop on an empty field.
    widths = {len(oid) for m in RECORD.finditer(raw) for oid in m.group(3, 4)}  # one per repository
    if not re.fullmatch(b"(?:" + RECORD.pattern + b")*", raw) or len(widths) > 1:
        raise InputError("Git returned an incomplete or malformed list of changed files.")
    for m in RECORD.finditer(raw):
        oldmode, newmode = (m[n].decode("ascii") for n in (1, 2))
        status, old, new = (m[5].decode(), m[6], m[6]) if m[5] else (m[7].decode(), m[8], m[9])
        old, new = os.fsdecode(old), os.fsdecode(new)
        if "160000" in (oldmode, newmode):  # a submodule's content is never read
            raise InputError("Cannot inspect a submodule (gitlink) change at " + ascii(new))
        yield status, old, new, oldmode


def is_test(path):
    parts = path.translate(LOWER).split("/")
    name = parts[-1]
    return (bool(TEST_DIRS & set(parts[:-1])) or name.startswith("test_")
            or PurePosixPath(name).stem.endswith(("_test", ".test", ".spec")))


def rows(base, head):
    out = []
    for status, old, new, oldmode in changes(base, head):
        if oldmode not in REGULAR or not is_test(old):
            continue
        if status == "D":
            out.append("removed " + ascii(old))
        elif status == "R100":
            note = "" if is_test(new) else " (new path is not a test path)"
            out.append("renamed " + ascii(old) + " -> " + ascii(new) + note)
    return out


def inventory(base, head):
    commits = []
    for rev in (base, head):
        if not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", rev):
            raise InputError("Provide full hexadecimal base and head commit IDs.")
        commits.append(git("rev-parse", "--verify", rev + "^{commit}").decode().strip())
        if commits[-1] != rev.lower():  # the ID named a ref or a tag, not this commit
            raise InputError("Provide full hexadecimal base and head commit IDs.")
    base, head = commits
    if git("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise InputError("The repository history is shallow, so the merge base is not certain.")
    start, *others = git("merge-base", "--all", base, head).decode().split()
    if others:
        raise InputError("The commits have more than one merge base.")
    return rows(start, head)


def main(argv):
    try:
        if len(argv) != 2:
            raise InputError("Provide exactly two commit IDs.")
        found = inventory(*argv)
    except Exception:  # fail closed: any error is an incomplete inventory
        # Never print Git diagnostics, source text or environment values.
        print(PREFIX, "INCOMPLETE")
        return 1
    for line in found:
        print(line)
    print(PREFIX, f"COMPLETE {len(found)} row(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
