"""Test path bootstrap.

Puts ``packages/hermes-plugin`` (for ``import ekho_hermes...``) and
``sdks/python`` (for ``import ekho``) on sys.path so the pure plugin modules and
the SDK both resolve without an install step.
"""

import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve()
_PLUGIN_ROOT = _HERE.parents[1]               # packages/hermes-plugin
_REPO_ROOT = _PLUGIN_ROOT.parents[1]          # repo root
_SDK_PYTHON = _REPO_ROOT / "sdks" / "python"  # sdks/python (provides `ekho`)

for path in (_PLUGIN_ROOT, _SDK_PYTHON):
    p = str(path)
    if p not in sys.path:
        sys.path.insert(0, p)

import pytest  # noqa: E402

from ekho_hermes.verification import (  # noqa: E402
    reset_advisory_revocation_warning_state_for_tests,
)


@pytest.fixture(autouse=True)
def _isolate_advisory_warning_throttle():
    """#74: the advisory-revocation warning throttle is process-local by design,
    so without this one test's identical advisory set silences the next test's.
    """
    reset_advisory_revocation_warning_state_for_tests()
    yield
    reset_advisory_revocation_warning_state_for_tests()


@pytest.fixture(autouse=True)
def _pytest_owns_the_inbox(monkeypatch, tmp_path_factory):
    """#248: a loop started inside pytest polls only if its process owns the
    inbox. With a real Hermes importable and no gateway running it would not, so
    say this process is the gateway. The state dir is a throwaway one: a polling
    process recovers files that ended processes left there, and a test run must
    not do that to the real one. The ownership rules themselves are tested in
    child processes (test_issue248_poll_owner.py), which this does not reach."""
    from ekho_hermes import deferred_journal, poll_owner

    poll_owner.reset_for_tests()
    monkeypatch.setattr(poll_owner, "_gateway_pid", os.getpid)
    state = tmp_path_factory.mktemp("ekho-state")
    monkeypatch.setattr(deferred_journal, "state_dir", lambda: str(state))
    yield
    poll_owner.reset_for_tests()
