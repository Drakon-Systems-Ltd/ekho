"""#248: a message leaves memory and file only when its turn's process has
started or its dead letter is written, and recovery takes only what is its own.

No process has to end here, so everything runs in this one; the tests with real
processes are in test_issue248_poll_owner.py. Order is forced with events.
"""

import contextlib
import errno
import json
import logging
import os
import stat
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

from ekho import InboxMessage, InboxResponse
from ekho_hermes import autoreply, deferred_journal, poll_owner

LIMIT_S = 40.0
# conftest replaces it per test; this is the real one.
REAL_GATEWAY_PID = poll_owner._gateway_pid
NOW = 1000.0
OVERRUN = NOW + autoreply.DEFERRED_RETRY_TTL_S + 1
OTHER_CONTAINER = "0123456789ab.1.5"


def message(mid, conv="c1", kind="agent"):
    return InboxMessage.from_dict({
        "message_id": mid, "conversation_id": conv, "correlation_id": "x",
        "sender_agent_id": "peer", "sender_kind": kind, "message_type": "direct",
        "priority": "normal", "body": {"text": f"body-of-{mid}."}, "metadata": {},
        "created_at": "2026-12-28T07:00:00.000Z", "deadline_at": "2027-12-28T07:00:00.000Z",
    })


class Relay:
    def __init__(self):
        self.batch, self.acked, self.released = [], [], []
        self.floor_free = False
        self.history = {}
        self.polls = 0
        self.polled = threading.Condition()

    def get_inbox(self):
        with self.polled:
            self.polls += 1
            self.polled.notify_all()
        batch, self.batch = self.batch, []
        return InboxResponse(
            messages=batch, controls=[], operator_trusted=True, peer_autoreply=True,
            conversation_history=self.history,
        )

    def ack_messages(self, acks):
        self.acked += [a["message_id"] for a in acks]

    def acquire_floor(self, conv, ttl):
        return {"granted": self.floor_free}

    def release_floor(self, conv):
        self.released.append(conv)


class Scene:
    """One loop's state over a throwaway state directory."""

    def __init__(self, directory):
        self.dir = directory
        self.relay = Relay()
        self.clock = 0.0
        self.log = logging.getLogger("issue248-custody")
        self.state = autoreply.AutoReplyState()
        self.guard = poll_owner.LoopGuard(
            self.relay, self.state, self.log, clock=lambda: self.clock
        )
        self.journal = self.guard.journal

    def default_spawn(self, cmd, env):
        autoreply._default_spawn(cmd, env, on_started=self.guard.turn_started)

    def tick(self, *messages, now=NOW, spawn=None):
        """One tick as the loop runs it."""
        self.relay.batch = list(messages)
        with contextlib.suppress(TypeError, RuntimeError):  # "tick failed", a debug line
            autoreply.process_inbox_once(
                self.relay, "me", self.state, log=self.log, now=now,
                spawn=spawn or self.default_spawn,
            )
        self.guard.after_tick()

    def hold_back(self, mid="held"):
        self.tick(message(mid))
        assert self.on_disk() == [mid] and self.stashed() == [mid]
        self.relay.floor_free = True

    # what is where
    def stashed(self):
        return [m.message_id for s in self.state.deferred_by_conversation.values()
                for m in s["messages"]]

    def files(self, prefix="deferred-"):
        return sorted(p for p in self.dir.iterdir() if p.name.startswith(prefix))

    def on_disk(self):
        return [m["message_id"] for p in self.files() for m in json.loads(p.read_text())["messages"]]

    def dead(self):
        try:
            lines = (self.dir / "dead-letter.jsonl").read_text().splitlines()
        except FileNotFoundError:
            return []
        records = [json.loads(line) for line in lines if line]
        return [(r["message"]["message_id"], r["reason"]) for r in records]

    def look(self, journal=None):
        self.clock += deferred_journal.RECOVERY_INTERVAL_S + 1
        (journal or self.journal).recover_orphans()


@pytest.fixture
def scene(monkeypatch, caplog):
    directory = Path(deferred_journal.state_dir())  # conftest's throwaway one
    monkeypatch.setattr(
        autoreply, "default_dead_letter_path", lambda: str(directory / "dead-letter.jsonl")
    )
    caplog.set_level(logging.INFO, logger="issue248-custody")
    return Scene(directory)


def warnings(caplog, text):
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and text in r.getMessage()]


# --- Until the turn starts -----------------------------------------------------


def test_a_retry_that_fails_before_its_turn_is_recorded_and_releases_the_floor(scene):
    scene.hold_back()
    scene.relay.history = ["not a mapping"]
    scene.tick()
    assert scene.dead() == [("held", "deferred_retry_spawn_failed")]
    assert scene.relay.released == ["c1"]
    assert scene.stashed() == [] and scene.files() == []


def test_an_overrun_that_fails_before_its_turn_is_recorded(scene, monkeypatch):
    scene.hold_back()

    def broken(*args):
        raise RuntimeError("no budget")

    monkeypatch.setattr(autoreply, "effective_conversation_budget", broken)
    scene.tick(now=OVERRUN)
    assert scene.dead() == [("held", "deferred_expired_spawn_failed")]
    assert scene.stashed() == [] and scene.files() == []


@pytest.mark.parametrize("now", [NOW, OVERRUN], ids=["retry", "overrun"])
def test_a_held_back_message_is_in_memory_and_on_disk_until_the_turn_starts(
    scene, monkeypatch, now
):
    scene.hold_back()
    seen = []
    real = autoreply.build_prompt

    def build_prompt(*args, **kwargs):
        seen.append((scene.stashed(), scene.on_disk()))
        return real(*args, **kwargs)

    monkeypatch.setattr(autoreply, "build_prompt", build_prompt)
    scene.tick(now=now, spawn=lambda cmd, env: seen.append((scene.stashed(), scene.on_disk())))
    assert seen == [(["held"], ["held"])] * 2
    assert scene.stashed() == [] and scene.files() == [] and scene.dead() == []


# --- After the turn has started --------------------------------------------------


@pytest.mark.parametrize("path", ["covering", "retry", "overrun"])
def test_an_error_after_the_start_neither_repeats_nor_records_the_message(
    scene, monkeypatch, caplog, path
):
    scene.hold_back()
    starts = []

    class Child:
        def communicate(self, timeout=None):
            # Here the process runs, so nothing may still hold its messages.
            starts.append((scene.stashed(), [p.name for p in scene.files()]))
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(autoreply.subprocess, "Popen", lambda cmd, **kw: Child())
    fresh = [message("fresh", kind="operator")] if path == "covering" else []
    scene.tick(*fresh, now=OVERRUN if path == "overrun" else NOW)
    scene.tick()
    assert starts == [([], [])], "one start, with the message out of memory and file"
    assert scene.dead() == [] and scene.stashed() == [] and scene.files() == []
    assert len(warnings(caplog, "turn started")) == 1


def test_a_covering_turn_that_never_starts_keeps_the_stash(scene):
    scene.hold_back()
    scene.relay.floor_free = False

    def spawn(cmd, env):
        raise OSError("no process")

    scene.tick(message("fresh", kind="operator"), spawn=spawn)
    assert scene.dead() == [("fresh", "turn_not_started")]
    assert scene.stashed() == ["held"] and scene.on_disk() == ["held"]


def test_an_injected_spawn_that_raises_has_not_started_a_turn(scene):
    """Through ``start_autoreply``, which is where an embedder's spawn goes in."""
    calls = []

    def spawn(cmd, env):
        calls.append([p.name for p in scene.files()])
        raise OSError("no process")

    scene.relay.batch = [message("m1", kind="operator")]
    stop = autoreply.start_autoreply(
        client=scene.relay, self_agent_id="me", log=scene.log, poll_interval_s=0.01, spawn=spawn
    )
    try:
        with scene.relay.polled:
            # The poll after the tick with the message: that tick is over.
            assert scene.relay.polled.wait_for(lambda: scene.relay.polls >= 2, LIMIT_S)
    finally:
        stop()
    assert len(calls) == 1 and len(calls[0]) == 1, "on disk while the spawn is tried"
    assert scene.dead() == [("m1", "turn_not_started")]


# --- Taking over a file ------------------------------------------------------------


def orphan(scene, mid="m1", start=None, pid=None):
    """A file as the plugin writes it, renamed to say that its owner is a process
    that has ended (or one in another container)."""
    writer = deferred_journal.DeferredJournal(autoreply.AutoReplyState(), log=scene.log)
    writer.hold([message(mid)])
    written = Path(writer._path)
    if pid is None:
        ended = subprocess.Popen([sys.executable, "-c", ""])
        ended.wait(timeout=LIMIT_S)
        pid = ended.pid
    _deferred, _pid, own_start, tail = written.name.split("-")
    target = written.with_name(f"deferred-{pid}-{start or own_start}-{tail}")
    written.rename(target)
    if writer._lock_fd is not None:  # the kernel does this when a process ends
        os.close(writer._lock_fd)
        writer._lock_fd = None
    return target


@pytest.fixture
def needs_locks():
    pytest.importorskip("fcntl")


@pytest.mark.parametrize("held", ["before", "after"])
def test_a_claimant_that_stands_still_at_the_rename_keeps_its_file(
    scene, monkeypatch, needs_locks, held
):
    """The other one sees both as strangers: neither pid means anything to it."""
    orphan(scene, start=OTHER_CONTAINER)
    slow = deferred_journal.DeferredJournal(autoreply.AutoReplyState(), log=scene.log)
    slow._pid, slow._start = 999999998, OTHER_CONTAINER
    at_rename, other_decided, slow_appended, other_done = (threading.Event() for _ in range(4))
    real_rename, real_append = os.rename, autoreply.append_dead_letters
    taken_by_other = []

    def rename(src, dst, **kw):
        if threading.current_thread() is thread:
            if held == "after":
                real_rename(src, dst, **kw)
            at_rename.set()
            assert other_decided.wait(LIMIT_S)
            return None if held == "after" else real_rename(src, dst, **kw)
        taken_by_other.append(src)
        other_decided.set()
        if held == "after":
            # The worst moment: the slow one has written its record already.
            slow_appended.wait(LIMIT_S)
        return real_rename(src, dst, **kw)

    def append(*args, **kw):
        real_append(*args, **kw)
        if threading.current_thread() is thread:
            slow_appended.set()
            assert other_done.wait(LIMIT_S)

    monkeypatch.setattr(os, "rename", rename)
    monkeypatch.setattr(autoreply, "append_dead_letters", append)
    thread = threading.Thread(target=slow.recover_orphans, daemon=True)
    thread.start()
    assert at_rename.wait(LIMIT_S)
    scene.look()
    other_decided.set()
    other_done.set()
    thread.join(LIMIT_S)
    assert not thread.is_alive()
    assert taken_by_other == []
    assert scene.dead() == [("m1", "deferred_process_ended")]
    assert scene.files() == []


def test_a_temp_file_from_another_container_is_removed_only_when_old_and_unlocked(
    scene, needs_locks
):
    import fcntl

    paths = {}
    for i, name in enumerate(("young", "old", "old-locked")):
        paths[name] = scene.dir / f"deferred-999999999-{OTHER_CONTAINER}-0000000{i}.json.tmp"
        paths[name].write_text("")
        if name != "young":
            os.utime(paths[name], (1, 1))
    with open(paths["old-locked"]) as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        scene.look()
    assert [name for name in paths if paths[name].exists()] == ["young", "old-locked"]


def test_a_lock_that_somebody_holds_is_respected_in_our_own_pid_space(scene, needs_locks):
    import fcntl

    path = orphan(scene)
    with open(path) as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        scene.look()
        assert path.exists() and scene.dead() == []
    scene.look()
    assert scene.dead() == [("m1", "deferred_process_ended")]


def test_where_locks_do_not_work_only_a_file_of_our_own_pid_space_is_taken(
    scene, monkeypatch, needs_locks
):
    ours, theirs = orphan(scene, "ours"), orphan(scene, "theirs", start=OTHER_CONTAINER)

    def flock(fd, how):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(deferred_journal.fcntl, "flock", flock)
    scene.look()
    assert scene.dead() == [("ours", "deferred_process_ended")]
    assert not ours.exists() and theirs.exists()


def test_a_file_that_cannot_be_opened_keeps_its_name_and_is_taken_later(
    scene, monkeypatch, caplog
):
    path = orphan(scene)
    real_open = os.open

    def refuse(name, *args, **kw):
        if Path(name).name.startswith("deferred-"):
            raise PermissionError(errno.EACCES, "Permission denied", str(name))
        return real_open(name, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", refuse)
        for _ in range(3):
            scene.look()
    assert scene.files() == [path], "a claimed name would wait for this process to end"
    assert len(warnings(caplog, "could not recover")) == 1, "once, not every minute"
    scene.look()
    assert scene.dead() == [("m1", "deferred_process_ended")]


@pytest.mark.skipif(not os.path.exists("/proc/self/fd"), reason="needs /proc/self/fd")
def test_without_fcntl_no_file_is_renamed_or_removed_while_it_is_open(scene, monkeypatch):
    """Windows, emulated: a rename or an unlink of an open file fails there."""
    def refuses_open_files(real):
        def call(path, *args, **kw):
            with contextlib.suppress(FileNotFoundError):
                want = os.stat(path)
                for fd in os.listdir("/proc/self/fd"):
                    with contextlib.suppress(OSError):
                        if os.path.samestat(os.fstat(int(fd)), want):
                            raise RuntimeError(f"{path} is open")
            return real(path, *args, **kw)
        return call

    monkeypatch.setattr(deferred_journal, "fcntl", None)
    for name in ("replace", "rename", "unlink"):
        monkeypatch.setattr(os, name, refuses_open_files(getattr(os, name)))
    scene.hold_back()
    assert scene.on_disk() == ["held"]
    orphan(scene)
    scene.look()
    assert scene.dead() == [("m1", "deferred_process_ended")]
    assert scene.on_disk() == ["held"]


# --- What recovery reads ---------------------------------------------------------


def look_in_a_thread(scene):
    """A look that blocks must fail the test, not hang it."""
    thread = threading.Thread(target=scene.look, daemon=True)
    thread.start()
    thread.join(LIMIT_S)
    assert not thread.is_alive(), "recovery blocks"


@pytest.mark.parametrize("kind", ["link", "fifo", "directory"])
def test_a_name_that_is_not_a_regular_file_is_ignored_with_one_warning(scene, caplog, kind):
    path = orphan(scene)
    kept = path.with_name("kept-elsewhere")
    path.rename(kept)
    if kind == "link":
        path.symlink_to(kept)
    elif kind == "directory":
        path.mkdir()
    elif hasattr(os, "mkfifo"):
        os.mkfifo(path)
    else:
        pytest.skip("no FIFOs here")
    look_in_a_thread(scene)
    look_in_a_thread(scene)
    assert scene.files() == [path], "not renamed, not removed"
    assert scene.dead() == [] and "body-of-m1." in kept.read_text()
    said = [r.getMessage() for r in caplog.records if path.name in r.getMessage()]
    assert len(said) == 1 and "not a regular file" in said[0]


@pytest.mark.parametrize("kind", ["version", "no-version", "bytes", "entry", "nesting"])
def test_a_file_this_version_did_not_write_is_set_aside_once(scene, caplog, kind):
    path = orphan(scene)
    data = json.loads(path.read_text())
    if kind == "version":
        data.update(version=2, messages=[])
    elif kind == "no-version":
        del data["version"]
    elif kind == "entry":
        data["messages"].append("text")
    path.write_text(json.dumps(data))
    if kind == "bytes":
        path.write_bytes(b"\xff\xfe\x00")
    elif kind == "nesting":
        path.write_text('{"version": 1, "messages": ' + "[" * 200_000)
    content = path.read_bytes()
    scene.look()
    scene.look()
    aside = scene.files("unreadable-")
    assert [p.read_bytes() for p in aside] == [content]
    assert scene.files() == [] and scene.dead() == []
    assert len(caplog.records) == 1 and len(warnings(caplog, "cannot be read")) == 1


def test_the_pid_in_the_log_comes_from_the_name(scene, caplog):
    path = orphan(scene)
    data = json.loads(path.read_text())
    data["pid"] = "1\nforged line"
    path.write_text(json.dumps(data))
    scene.look()
    (said,) = warnings(caplog, "deferred_process_ended")
    assert f"process {path.name.split('-')[1]} ended" in said and "forged" not in said


# --- What Hermes answers -----------------------------------------------------------


@pytest.mark.parametrize("answer", [False, True, 0, -1, "12", 1.5, "private text"], ids=repr)
def test_an_answer_that_is_not_a_pid_counts_as_no_answer(monkeypatch, caplog, answer):
    status = types.ModuleType("gateway.status")
    status.get_running_pid = lambda *, cleanup_stale: answer
    package = types.ModuleType("gateway")
    package.__path__, package.status = [], status
    monkeypatch.setitem(sys.modules, "gateway", package)
    monkeypatch.setitem(sys.modules, "gateway.status", status)
    monkeypatch.setattr(poll_owner, "_gateway_pid", REAL_GATEWAY_PID)
    log = logging.getLogger("issue248-custody")
    caplog.set_level(logging.INFO, logger=log.name)
    owner = poll_owner.PollOwner(log, env={})
    assert [owner.check() for _ in range(3)] == [poll_owner.Decision(True, "unknown-hermes")] * 3
    said = warnings(caplog, "polling the inbox in this process as before")
    assert len(said) == 1 and len(caplog.records) == 1
    assert f"a {type(answer).__name__} that is not a pid" in said[0] and "private" not in said[0]


def test_the_text_of_an_error_in_hermes_is_not_logged(monkeypatch, caplog):
    def broken():
        raise OSError(errno.EIO, "I/O error", "/private/gateway.lock")

    monkeypatch.setattr(poll_owner, "_gateway_pid", broken)
    log = logging.getLogger("issue248-custody")
    caplog.set_level(logging.INFO, logger=log.name)
    assert poll_owner.PollOwner(log, env={}).check() == poll_owner.Decision(True, "unknown-hermes")
    (said,) = warnings(caplog, "polling the inbox in this process as before")
    assert "(OSError)" in said and "private" not in said


@pytest.mark.parametrize("first_held", [False, True])
def test_changing_answers_about_the_lock_do_not_keep_a_process_silent(
    monkeypatch, caplog, first_held
):
    held = [first_held]

    def lock_held():
        held.append(not held[-1])
        return held[-2]

    monkeypatch.setattr(poll_owner, "_gateway_pid", lambda: None)
    monkeypatch.setattr(poll_owner, "_gateway_lock_held", lock_held)
    log = logging.getLogger("issue248-custody")
    caplog.set_level(logging.INFO, logger=log.name)
    owner = poll_owner.PollOwner(log, env={})
    grace = poll_owner.UNOWNED_TICKS_BEFORE_WARNING
    assert not any(owner.check().poll for _ in range(grace - 1))
    assert warnings(caplog, "NOT reading the inbox") == []
    assert not owner.check().poll
    assert len(warnings(caplog, "NOT reading the inbox")) == 1
    assert not any(owner.check().poll for _ in range(10 * grace))
    assert len(warnings(caplog, "NOT reading the inbox")) <= 2, "each reason once"


@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("name", ["_HERMES_CRON_WORKER_BOOT", "HERMES_SINGLE_QUERY_SESSION"])
def test_a_short_lived_process_warns_at_its_first_check(monkeypatch, caplog, name, held):
    """It may have no second one, whatever the answer about the lock was."""
    monkeypatch.setattr(poll_owner, "_gateway_pid", lambda: None)
    monkeypatch.setattr(poll_owner, "_gateway_lock_held", lambda: held)
    log = logging.getLogger("issue248-custody")
    assert not poll_owner.PollOwner(log, env={name: "1"}).check().poll
    assert len(warnings(caplog, "NOT reading the inbox")) == 1


def test_a_reader_whose_lock_check_collides_now_and_then_does_not_warn(monkeypatch, caplog):
    held = []
    monkeypatch.setattr(poll_owner, "_gateway_pid", lambda: None)
    monkeypatch.setattr(poll_owner, "_gateway_lock_held", lambda: held[-1])
    monkeypatch.setattr(poll_owner, "_terminal_app_running", lambda: True)
    log = logging.getLogger("issue248-custody")
    owner = poll_owner.PollOwner(log, env={"HERMES_INTERACTIVE": "1"})
    polled = []
    for n in range(10 * poll_owner.UNOWNED_TICKS_BEFORE_WARNING):
        held.append(n % 3 == 2)
        polled.append(owner.check().poll)
    assert polled == [not h for h in held]
    assert warnings(caplog, "NOT reading the inbox") == []


# --- Writes that fail ------------------------------------------------------------------


def test_a_failed_dead_letter_is_written_after_another_process_owns_the_inbox(
    scene, monkeypatch
):
    blocker = scene.dir / "dead-letter.jsonl"
    blocker.mkdir()
    assert scene.guard.before_tick() is not None
    scene.journal.hold([message("m1")])
    scene.guard.after_tick()
    assert scene.on_disk() == ["m1"]
    monkeypatch.setattr(poll_owner, "_gateway_pid", os.getppid)
    assert scene.guard.before_tick() is None
    blocker.rmdir()
    assert scene.guard.before_tick() is None
    assert scene.dead() == [("m1", "turn_not_started")]
    assert scene.files() == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_a_new_dead_letter_file_is_owner_only_and_an_old_one_keeps_its_mode(scene):
    path = scene.dir / "dead-letter.jsonl"
    before = os.umask(0o022)
    try:
        autoreply.append_deferred_dead_letters([message("m1")], "why", path=str(path))
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        path.chmod(0o644)
        autoreply.append_deferred_dead_letters([message("m1")], "why", path=str(path))
        assert stat.S_IMODE(path.stat().st_mode) == 0o644
    finally:
        os.umask(before)
    assert len(scene.dead()) == 2


def test_the_record_of_a_failed_retry_does_not_join_a_torn_line(scene):
    path = scene.dir / "dead-letter.jsonl"
    path.write_text('{"rejected_at": "2026')
    scene.hold_back("m1")

    def no_start(cmd, env):
        raise OSError("no such program")

    scene.tick(spawn=no_start)
    torn, *rest = path.read_text().splitlines()
    assert torn == '{"rejected_at": "2026'
    assert [json.loads(line)["message"]["message_id"] for line in rest] == ["m1"]
    assert scene.stashed() == [] and scene.files() == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_a_dead_letter_file_that_cannot_be_read_gets_a_line_of_its_own_too(scene, monkeypatch):
    """Append-only for its owner: nobody can see whether it ends in a torn line.
    ``open`` is refused by hand, because root may read any file."""
    path = scene.dir / "dead-letter.jsonl"
    path.write_text('{"rejected_at": "2026')
    real_open = open

    def no_reading(name, mode="r", *args, **kwargs):
        if str(name) == str(path) and "a" not in mode:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_open(name, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(autoreply, "open", no_reading, raising=False)
        autoreply.append_deferred_dead_letters([message("m1")], "why", path=str(path))
    assert json.loads(path.read_text().splitlines()[-1])["message"]["message_id"] == "m1"


@pytest.mark.parametrize("before", [None, "theirs"])
def test_a_write_cut_off_just_before_ours_does_not_take_our_record_with_it(
    scene, monkeypatch, before
):
    """Whatever this process could have seen at the end of the file, another one
    can still leave a torn line there before this one writes."""
    path = scene.dir / "dead-letter.jsonl"
    if before:
        autoreply.append_deferred_dead_letters([message(before)], "why", path=str(path))
    real_open = open
    cut = []

    class LastMoment:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.fh.close()

        def fileno(self):
            return self.fh.fileno()

        def write(self, data):
            cut.append(True)
            with real_open(path, "a") as other:
                other.write('{"rejected_at": "2026')
            return self.fh.write(data)

    def opened(name, mode="r", *args, **kwargs):
        fh = real_open(name, mode, *args, **kwargs)
        return LastMoment(fh) if "a" in mode else fh

    with monkeypatch.context() as patch:
        patch.setattr(autoreply, "open", opened, raising=False)
        autoreply.append_deferred_dead_letters([message("ours")], "why", path=str(path))
    assert cut == [True]
    lines = [line for line in path.read_text().splitlines() if line]
    assert lines[-2:-1] == ['{"rejected_at": "2026'], "the torn line ends before our record"
    assert json.loads(lines[-1])["message"]["message_id"] == "ours"


def recorded(path):
    """The ids in one file, in order; nothing if it is not there."""
    if not path.exists():
        return []
    lines = [line for line in path.read_text().splitlines() if line]
    return [json.loads(line)["message"]["message_id"] for line in lines]


@pytest.fixture
def small(scene, monkeypatch):
    """A dead-letter file that is full after one record. ``write(id)`` appends."""
    monkeypatch.setattr(autoreply, "_DEAD_LETTER_MAX_BYTES", 100)
    monkeypatch.setattr(autoreply, "_DEAD_LETTER_LOCK_WAIT_S", 0.0, raising=False)
    path = scene.dir / "dead-letter.jsonl"

    def write(mid):
        autoreply.append_deferred_dead_letters([message(mid)], "why", path=str(path))

    return types.SimpleNamespace(path=path, old=scene.dir / "dead-letter.jsonl.1", write=write)


def test_a_full_dead_letter_file_is_rotated_once(small):
    for mid in ("a", "b", "c"):
        small.write(mid)
    assert (recorded(small.old), recorded(small.path)) == (["b"], ["c"])


def test_two_processes_do_not_rotate_the_same_full_file(small, monkeypatch, needs_locks):
    """The second one found it full too, and would move the new file over the old."""
    small.write("a")
    real_replace = os.replace
    others = ["b"]

    def replace(source, target):
        if others and str(source) == str(small.path):
            small.write(others.pop())  # the other process, just before our rename
        real_replace(source, target)

    monkeypatch.setattr(os, "replace", replace)
    small.write("c")
    assert others == []
    assert sorted(recorded(small.old) + recorded(small.path)) == ["a", "b", "c"]


def test_a_file_that_is_being_written_is_not_rotated_away(small, monkeypatch, needs_locks):
    """Two rotations between our open and our write: the record would go into a
    file that has no name any more."""
    real_open = open
    others = ["b", "c"]

    def opened(name, mode="r", *args, **kwargs):
        fh = real_open(name, mode, *args, **kwargs)
        if "a" in mode and others and not small.path.stat().st_size:
            small.path.write_text("\n" * 200)
            while others:
                small.write(others.pop(0))
        return fh

    monkeypatch.setattr(autoreply, "open", opened, raising=False)
    small.write("ours")
    assert others == []
    assert sorted(recorded(small.old) + recorded(small.path)) == ["b", "c", "ours"]


@pytest.mark.parametrize("mode", [0o600, 0o400], ids=oct)
def test_a_writer_that_waited_does_not_write_to_the_rotated_file(
    small, monkeypatch, needs_locks, mode
):
    small.write("a")
    small.path.chmod(mode)
    monkeypatch.setattr(autoreply, "_DEAD_LETTER_LOCK_WAIT_S", LIMIT_S)
    other = os.open(small.path, os.O_RDONLY)
    assert deferred_journal._try_lock(other) == deferred_journal._LOCKED
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 1:
            os.replace(small.path, small.old)
            os.close(other)

    monkeypatch.setattr(autoreply, "time", types.SimpleNamespace(
        monotonic=autoreply.time.monotonic, sleep=sleep
    ))
    small.write("b")
    assert len(waits) == 1
    assert (recorded(small.old), recorded(small.path)) == (["a"], ["b"])


def test_a_file_rotated_between_open_and_lock_is_left_alone(
    small, monkeypatch, needs_locks
):
    """It is still too big, so the new file would be moved over it."""
    monkeypatch.setattr(autoreply, "_DEAD_LETTER_MAX_BYTES", 2000)
    monkeypatch.setattr(autoreply, "_DEAD_LETTER_LOCK_WAIT_S", LIMIT_S)
    small.write("a")
    with small.path.open("a") as fh:
        fh.write("\n" * 2000)
    others = ["b"]

    def lock(fd):
        if others:
            os.replace(small.path, small.old)
            small.write(others.pop())
        return deferred_journal._try_lock(fd)

    monkeypatch.setattr(autoreply, "_try_lock", lock, raising=False)
    small.write("c")
    assert others == []
    assert (recorded(small.old), recorded(small.path)) == (["a"], ["b", "c"])


def test_a_writer_that_never_finishes_does_not_stop_the_others(small, needs_locks):
    small.write("a")
    other = os.open(small.path, os.O_WRONLY)
    try:
        assert deferred_journal._try_lock(other) == deferred_journal._LOCKED
        small.write("b")
    finally:
        os.close(other)
    assert (recorded(small.old), recorded(small.path)) == ([], ["a", "b"])


@pytest.mark.parametrize("rotations", [1, 2, 3])
@pytest.mark.parametrize("stands_still", ["before the lock", "before the write"])
def test_a_writer_that_stood_still_too_long_does_not_lose_its_record(
    small, monkeypatch, needs_locks, stands_still, rotations
):
    """Its wait is over, so it writes to the file it has open. After two rotations by
    others that file has no name any more."""
    small.write("first")
    real_open = open
    others = [f"other{n}" for n in range(rotations)]
    holder = []

    def stand_still():
        while holder:
            os.close(holder.pop())
        todo = others[:]
        others.clear()  # one after the other: their writes come through here too
        for mid in todo:
            small.write(mid)

    if stands_still == "before the lock":
        def lock(fd):
            stand_still()
            return deferred_journal._try_lock(fd)

        monkeypatch.setattr(autoreply, "_try_lock", lock)
    else:
        def opened(name, mode="r", *args, **kwargs):
            fh = real_open(name, mode, *args, **kwargs)
            stand_still()
            return fh

        holder.append(os.open(small.path, os.O_WRONLY))
        assert deferred_journal._try_lock(holder[0]) == deferred_journal._LOCKED
        monkeypatch.setattr(autoreply, "open", opened, raising=False)
    small.write("ours")
    assert others == [] and holder == []
    last = f"other{rotations - 1}"
    if rotations == 1:
        assert (recorded(small.old), recorded(small.path)) == (["first", "ours"], [last])
    else:
        assert (recorded(small.old), recorded(small.path)) == ([last], ["ours"])


@pytest.fixture
def always_gone(scene, monkeypatch, needs_locks):
    """The dead-letter file loses its name before each write. Lists the writes."""
    path = scene.dir / "dead-letter.jsonl"
    real_open = open
    writes = []

    def opened(name, mode="r", *args, **kwargs):
        fh = real_open(name, mode, *args, **kwargs)
        if "a" in mode:
            path.unlink()
            writes.append(name)
        return fh

    with monkeypatch.context() as patch:
        patch.setattr(autoreply, "open", opened, raising=False)
        yield writes


def test_a_held_back_message_is_kept_when_its_record_was_not_saved(scene, caplog, always_gone):
    scene.hold_back("m1")

    def no_start(cmd, env):
        raise OSError("no such program")

    scene.tick(spawn=no_start)
    # Three writes at the turn and three at the end of the tick, each with its line.
    assert len(always_gone) == 6
    said = warnings(caplog, "the record was NOT saved")
    assert len(said) == 2 and "will retry; ids m1" in said[1]
    assert scene.on_disk() == ["m1"] and scene.dead() == []


def test_the_log_says_when_the_record_of_a_refused_message_was_not_saved(
    scene, caplog, always_gone
):
    scene.relay.batch = [message("m1")]
    autoreply.process_inbox_once(
        scene.relay, "me", scene.state, log=scene.log, now=NOW, require_signed="require",
        spawn=lambda cmd, env: pytest.fail("a turn for a refused message"),
    )
    assert len(always_gone) == 3
    assert len(warnings(caplog, "the record was NOT saved")) == 1


@pytest.mark.parametrize("rotated", [False, True])
def test_a_file_system_that_counts_no_links_gets_one_record(small, monkeypatch, caplog, rotated):
    real_fstat = os.fstat
    real_open = open

    def no_links(fd):
        fields = list(real_fstat(fd))
        fields[stat.ST_NLINK] = 0
        return os.stat_result(fields)

    def opened(name, mode="r", *args, **kwargs):
        fh = real_open(name, mode, *args, **kwargs)
        if rotated:  # by another process, between our open and our write
            os.replace(small.path, small.old)
        return fh

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", no_links)
        patch.setattr(autoreply, "open", opened, raising=False)
        small.write("a")
    assert recorded(small.old if rotated else small.path) == ["a"]
    assert small.path.exists() != rotated
    assert warnings(caplog, "write failed") == []


stopped_by_read_only = pytest.mark.skipif(
    sys.platform == "win32" or getattr(os, "geteuid", lambda: 0)() == 0,
    reason="needs a user that a read-only file stops",
)


@pytest.fixture
def renames(small, monkeypatch):
    """Every try to rename the dead-letter file: the new names."""
    real_replace = os.replace
    tried = []

    def replace(source, target):
        if str(source) == str(small.path):
            tried.append(str(target))
        real_replace(source, target)

    monkeypatch.setattr(os, "replace", replace)
    return tried


@stopped_by_read_only
@pytest.mark.parametrize("full", [True, False])
def test_a_read_only_file_is_moved_only_when_it_is_full(
    small, renames, monkeypatch, caplog, full
):
    small.write("a")
    small.path.chmod(0o400)
    if not full:
        monkeypatch.setattr(autoreply, "_DEAD_LETTER_MAX_BYTES", 5000)
    small.write("b")
    assert renames == ([str(small.old)] if full else [])
    if full:
        assert (recorded(small.old), recorded(small.path)) == (["a"], ["b"])
        assert stat.S_IMODE(small.path.stat().st_mode) == 0o600
        assert warnings(caplog, "write failed") == []
    else:
        assert recorded(small.path) == ["a"] and not small.old.exists()
        assert len(warnings(caplog, "write failed")) == 1


@stopped_by_read_only
@pytest.mark.parametrize("others", [["b"], ["b", "d"]], ids=len)
def test_processes_that_find_the_same_full_read_only_file_lose_nothing(
    small, monkeypatch, needs_locks, others
):
    """Each one has found it full and stands just before its rename when the next one
    comes. A late rename would move a new file over the old one."""
    small.write("a")
    small.path.chmod(0o400)
    everybody = sorted(["a", *others, "c"])
    waiting = list(others)
    real_replace = os.replace
    failed = []

    def write(mid):
        autoreply.append_deferred_dead_letters(
            [message(mid)], "why", path=str(small.path),
            on_failure=lambda messages, reason: failed.append(mid),
        )

    def replace(source, target):
        while waiting and str(source) == str(small.path):
            write(waiting.pop())
        real_replace(source, target)

    monkeypatch.setattr(os, "replace", replace)
    write("c")
    assert waiting == []
    # A record is in one of the two files, or its write was reported as failed.
    assert sorted(recorded(small.old) + recorded(small.path) + failed) == everybody
    assert "c" not in failed


@stopped_by_read_only
@pytest.mark.parametrize("why", ["the lock is held", "the rename fails"])
def test_a_full_read_only_file_that_cannot_be_moved_fails_the_write(
    scene, small, renames, monkeypatch, caplog, needs_locks, why
):
    """Nothing is written to it, and a held-back message is kept and tried again."""
    monkeypatch.setattr(autoreply, "_DEAD_LETTER_LOCK_WAIT_S", 0.05)
    small.write("a")
    small.path.chmod(0o400)
    before = small.path.read_bytes()
    blocker = small.old / "in the way"
    if why == "the lock is held":
        other = os.open(small.path, os.O_RDONLY)
        assert deferred_journal._try_lock(other) == deferred_journal._LOCKED
    else:
        blocker.mkdir(parents=True)
    with pytest.raises(PermissionError):
        autoreply.append_dead_letters(
            [(message("m0"), types.SimpleNamespace(reason="why"))], path=str(small.path)
        )
    scene.hold_back("m1")

    def no_start(cmd, env):
        raise OSError("no such program")

    scene.tick(spawn=no_start)
    assert "will retry; ids m1" in warnings(caplog, "write failed")[-1]
    assert scene.on_disk() == ["m1"] and small.path.read_bytes() == before
    assert bool(renames) == (why == "the rename fails")

    if why == "the lock is held":
        os.close(other)
    else:
        blocker.rmdir()
        small.old.rmdir()
    scene.guard.after_tick()
    assert (recorded(small.old), recorded(small.path)) == (["a"], ["m1"])
    assert scene.files() == []


@stopped_by_read_only
def test_a_read_only_pipe_without_a_writer_does_not_stop_the_process(small):
    """To open a pipe for reading waits until somebody writes to it. The limit is the
    test's own, so a write that waits fails here and does not block the run."""
    os.mkfifo(small.path, 0o400)
    ended = []

    def write():
        try:
            autoreply.append_dead_letters(
                [(message("a"), types.SimpleNamespace(reason="why"))], path=str(small.path)
            )
            ended.append(None)
        except Exception as exc:  # noqa: BLE001 - compared below
            ended.append(type(exc))

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    writer.join(40)
    waits = writer.is_alive()
    if waits:  # let it go: now the pipe has a writer and a reader
        small.path.chmod(0o600)
        pipe = os.open(small.path, os.O_RDWR)
        writer.join(40)
        os.close(pipe)
    assert not waits, "the write waits for a writer of the pipe"
    assert ended == [PermissionError]


@pytest.mark.parametrize("why", ["no locks", "cannot be renamed"])
def test_a_record_is_written_without_locks_or_rotation_too(small, monkeypatch, why):
    small.write("a")
    if why == "no locks":
        monkeypatch.setattr(deferred_journal, "fcntl", None)
    else:
        (small.old / "in the way").mkdir(parents=True)
    small.write("b")
    if why == "no locks":
        assert (recorded(small.old), recorded(small.path)) == (["a"], ["b"])
    else:
        assert recorded(small.path) == ["a", "b"]


def test_a_dead_letter_that_was_cut_off_is_not_taken_for_a_record(scene, monkeypatch):
    path = scene.dir / "dead-letter.jsonl"
    real_open = open
    cuts = [30, 30]  # at the turn, and at the end of the tick

    class Full:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.fh.close()

        def fileno(self):
            return self.fh.fileno()

        def write(self, data):
            return self.fh.write(data[: cuts.pop()] if cuts else data)

    def opened(name, mode="r", *args, **kwargs):
        fh = real_open(name, mode, *args, **kwargs)
        return Full(fh) if "a" in mode else fh

    scene.hold_back("m1")

    def no_start(cmd, env):
        raise OSError("no such program")

    with monkeypatch.context() as patch:
        patch.setattr(autoreply, "open", opened, raising=False)
        scene.tick(spawn=no_start)
        assert cuts == [] and scene.on_disk() == ["m1"], "the cut record does not count"
        scene.guard.after_tick()
    *torn, whole = [line for line in path.read_text().splitlines() if line]
    assert [len(line) for line in torn] == [29, 29]
    assert json.loads(whole)["message"]["message_id"] == "m1"
    assert scene.files() == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_a_state_directory_made_for_a_dead_letter_is_owner_only(scene):
    path = scene.dir / "again" / "dead-letter.jsonl"
    before = os.umask(0o022)
    try:
        autoreply.append_deferred_dead_letters([message("m1")], "why", path=str(path))
    finally:
        os.umask(before)
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_a_record_that_cannot_be_written_names_what_is_not_on_disk(scene, monkeypatch, caplog):
    scene.tick(message("m1"))

    def full(*args):
        raise OSError(errno.ENOSPC, "No space left on device")

    text = "could not update the record"
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", full)
        scene.tick(message("m2", conv="c2"))
        scene.tick()
        assert len(warnings(caplog, text)) == 1
        scene.tick(message("m3", conv="c3"))
        scene.tick()
        assert len(warnings(caplog, text)) == 2, "once per set of ids, not per tick"
        first, second = warnings(caplog, text)
        assert "ids m2:" in first and "ids m2, m3:" in second, "m1 is on disk"
        assert "body-of" not in first + second
    scene.tick()  # a write works
    assert sorted(scene.on_disk()) == ["m1", "m2", "m3"]
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", full)
        scene.tick(message("m4", conv="c4"))
        assert "ids m4:" in warnings(caplog, text)[-1]


def test_a_failed_dead_letter_is_said_once_for_each_full_set_of_ids(scene, caplog):
    (scene.dir / "dead-letter.jsonl").mkdir()
    many = [message(f"m{i}") for i in range(60)]
    for last in (message("x"), message("x"), message("y")):
        # The log names only the first ids, and those are the same three times.
        scene.journal._unrecorded = []
        scene.journal.hold([*many, last])
        scene.guard.after_tick()
        scene.guard.after_tick()
    assert len(warnings(caplog, "dead-letter write failed")) == 2
