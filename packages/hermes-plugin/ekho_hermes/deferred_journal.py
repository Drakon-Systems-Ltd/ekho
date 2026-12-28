"""The on-disk record of acked messages that have had no turn yet (#248).

The loop acks a batch before it runs a turn, and holds a message back in memory
while another agent has the floor. When the process ends, memory is gone and
the relay will not redeliver. No exit handler can fix that: Hermes leaves
through ``os._exit``, and SIGKILL asks nobody. So the record exists *before*
the end: whenever that set of messages changes it is written to a file beside
the plugin's other state, and the next process that polls turns a file whose
owner is gone into dead-letter records.

Ownership is in the file NAME, ``deferred-<pid>-<start>-<random>.json``, and is
taken over by renaming the file to one's own name. A rename succeeds for exactly
one of several claimants, and a claimant that dies leaves a file that is again
simply a file whose owner is gone. ``<start>`` is the owner's start time, so a
reused pid is not mistaken for the owner. A pid says nothing across containers
(or hosts) that share the directory, so the owner also holds a lock on its file,
which the kernel drops however the process ends; there the lock decides.

A message leaves this custody, memory and file, when its turn's process has
started or its dead letter is written, and at no other moment.

Not covered, because the other order would lose messages: a process killed
between appending the dead-letter records and removing the file leaves the file,
and its messages are recorded a second time. One killed between starting a turn
and updating the file leaves a record of messages that had their turn.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import secrets
import stat
import sys
import time
from types import SimpleNamespace
from typing import (
    Any, Callable, Dict, FrozenSet, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple
)

try:
    import fcntl
except ImportError:  # Windows: no pid namespaces either
    fcntl = None  # type: ignore

logger = logging.getLogger("ekho_hermes.deferred_journal")

PROCESS_ENDED_REASON = "deferred_process_ended"
LOOP_STOPPED_REASON = "deferred_loop_stopped"
TURN_NOT_STARTED_REASON = "turn_not_started"
RECOVERY_INTERVAL_S = 60.0
# A writer in another container has its .tmp unlocked only for an instant.
FOREIGN_TMP_MIN_AGE_S = 600.0

_VERSION = 1
_NAME = re.compile(r"^deferred-(\d+)-([A-Za-z0-9.]+)-[0-9a-f]{8}\.json(\.tmp)?$")
_UNKNOWN_START = "unknown"
_LOGGED_IDS_MAX = 50


# --- Process identity --------------------------------------------------------


def _boot_tag() -> str:
    # Start times count from boot, so after a reboot equal numbers mean nothing.
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as fh:
            return re.sub(r"[^0-9a-f]", "", fh.read())[:12] or "0"
    except OSError:
        return "0"


def _pid_space() -> str:
    """Where a pid means what it means here: this boot and this pid namespace."""
    try:
        namespace = re.sub(r"\D", "", os.readlink("/proc/self/ns/pid"))
    except OSError:
        namespace = ""
    return f"{_boot_tag()}.{namespace or '0'}"


def process_start(pid: int) -> Optional[str]:
    """A token for when ``pid`` started; None when there is no such process.

    A zombie counts as gone: it runs nothing and nobody may ever reap it.
    ``unknown`` when the process exists but its start time cannot be read."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            # comm may hold spaces and brackets; the fields start after the last one.
            fields = fh.read().rpartition(")")[2].split()
        if fields[0] in ("Z", "X", "x"):
            return None
        return f"{_pid_space()}.{int(fields[19])}"
    except (OSError, IndexError, ValueError):
        if os.path.exists("/proc/self/stat"):
            return _UNKNOWN_START if os.path.exists(f"/proc/{pid}") else None
    try:
        import psutil  # type: ignore

        try:
            proc = psutil.Process(pid)
            if proc.status() == psutil.STATUS_ZOMBIE:
                return None
            return f"c{int(round(proc.create_time() * 100))}"
        except psutil.NoSuchProcess:
            return None
        except psutil.Error:
            return _UNKNOWN_START
    except ImportError:
        pass
    if sys.platform != "win32":  # there, signal 0 is not a harmless probe
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        except OSError:
            pass
    return _UNKNOWN_START


def _same_start(a: str, b: str) -> bool:
    if a == b:
        return True
    if a[:1] == b[:1] == "c" and a[1:].isdigit() and b[1:].isdigit():
        # Derived from the wall clock on some platforms; a clock step moves it.
        return abs(int(a[1:]) - int(b[1:])) <= 200
    return False


# What one attempt to lock a file says.
_LOCKED, _HELD, _NO_LOCKS = "locked", "held", "no locks here"


def _try_lock(fd: int) -> str:
    if fcntl is None:
        return _NO_LOCKS
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _LOCKED
    except OSError as exc:
        held = exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES)
        return _HELD if held else _NO_LOCKS


def _is_foreign(start: str) -> bool:
    """The pid in the name belongs to another container, host or boot, so it
    says nothing here and only the lock can."""
    return start.count(".") == 2 and start.rpartition(".")[0] != _pid_space()


def _has_ended(pid: int, start: str) -> bool:
    """True only when that process of our own pid space has certainly ended."""
    current = process_start(pid)
    if current is None:
        return True
    if _UNKNOWN_START in (current, start):
        return False
    return not _same_start(current, start)


class _NotAPlainFile(Exception):
    """A link, FIFO, directory, ...: the plugin never made that."""


def _open_plain(path: str) -> int:
    """Open a regular file without following a link and without blocking."""
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise _NotAPlainFile
    flags = os.O_RDWR
    for name in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY"):  # not all on every platform
        flags |= getattr(os, name, 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _NotAPlainFile from exc
        raise
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise _NotAPlainFile
    return fd


def _still_named(path: str, fd: int) -> bool:
    try:
        return os.path.samestat(os.fstat(fd), os.lstat(path))
    except FileNotFoundError:
        return False


# --- The journal ---------------------------------------------------------------


class NullJournal:
    """What a tick outside a loop uses: nothing outlives it anyway. It still says
    when a stash leaves memory: when the turn that carries it has started."""

    def __init__(self) -> None:
        self.started = False
        self._stashes: Dict[str, Any] = {}
        self._covering: Tuple[str, ...] = ()

    def hold(self, messages: Iterable[Any]) -> None: ...

    def keep(self, messages: Iterable[Any], reason: str = TURN_NOT_STARTED_REASON) -> None: ...

    def settle_tick(self) -> None: ...

    def covering(self, stashes: Dict[str, Any], conversation_ids: Iterable[str]) -> None:
        """The next turn carries these stashes."""
        self.started = False
        self._stashes = stashes
        self._covering = tuple(conversation_ids)

    def turn_started(self) -> None:
        """The turn's process runs: the messages it carries have had their turn,
        also when something later cuts that turn short."""
        self.started = True
        for conversation_id in self._covering:
            self._stashes.pop(conversation_id, None)
        self._covering = ()


def state_dir() -> str:
    from .autoreply import default_dead_letter_path

    return os.path.dirname(default_dead_letter_path())


def _message_id(message: Any) -> str:
    raw = message.get("message_id") if isinstance(message, dict) else getattr(message, "message_id", None)
    # Relay-chosen text: keep it on its one log line.
    return re.sub(r"[^\x21-\x7e]", "?", str(raw))[:120] if raw else "?"


def _id_list(messages: Sequence[Any]) -> str:
    ids = [_message_id(m) for m in messages[:_LOGGED_IDS_MAX]]
    more = len(messages) - len(ids)
    return ", ".join(ids) + (f" and {more} more" if more > 0 else "")


def _ids(messages: Iterable[Any]) -> FrozenSet[str]:
    return frozenset(str(getattr(m, "message_id", None)) for m in messages)


class _Claim:
    """A file of an ended process that is now ours."""

    def __init__(self, fd: Optional[int], pid: int) -> None:
        self.fd = fd  # locked, and open until the file is gone; None without fcntl
        self.pid = pid  # of the process that ended
        self.recorded = False


class _Unrecorded(NamedTuple):
    message: Any
    reason: str


class DeferredJournal(NullJournal):
    """One loop's file, and the recovery of files other processes left behind."""

    def __init__(
        self,
        state: Any,
        *,
        log: Optional[logging.Logger] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__()
        self._state = state
        self._log = log or logger
        self._clock = clock
        self._pid = os.getpid()
        self._start = process_start(self._pid) or _UNKNOWN_START
        self._path: Optional[str] = None
        self._lock_fd: Optional[int] = None
        self._written: Tuple[Any, ...] = ()
        self._unsynced_said: Set[FrozenSet[str]] = set()  # until a write works again
        # Acked (or about to be) in the running tick, with no turn yet.
        self._in_hand: List[Any] = []
        # Ended without a turn, and their dead letter could not be written yet.
        self._unrecorded: List[_Unrecorded] = []
        self._next_recovery: Optional[float] = None
        self._claims: Dict[str, _Claim] = {}  # by path
        self._ignored: Set[str] = set()  # names that are not plain files, said once
        self._failures_said: Set[FrozenSet[str]] = set()  # until a write works again

    # -- what is owed a turn or a record

    def _owed(self) -> List[Tuple[Any, Any]]:
        """``(key, message)`` for every acked message with no turn, once each."""
        from .autoreply import held_key

        owed = {}
        for stash in self._state.deferred_by_conversation.values():
            for message in stash.get("messages") or ():
                owed.setdefault(held_key(message), message)
        for message in (*self._in_hand, *(u.message for u in self._unrecorded)):
            owed.setdefault(held_key(message), message)
        return list(owed.items())

    def hold(self, messages: Iterable[Any]) -> None:
        """This tick acks ``messages`` and has not started their turn. Called
        before the ack: the other order has a moment with neither."""
        self._in_hand = list(messages)
        self._sync()

    def keep(self, messages: Iterable[Any], reason: str = TURN_NOT_STARTED_REASON) -> None:
        """Their dead letter could not be written: keep them, try again."""
        self._unrecorded.extend(_Unrecorded(m, reason) for m in messages)

    def turn_started(self) -> None:
        super().turn_started()
        self._in_hand = []
        self._sync()

    def settle_tick(self) -> None:
        """The tick is over. A message still in hand was acked and its turn never
        started (the tick or the spawn failed), and nothing else holds it."""
        from .autoreply import held_key

        ended = self._unrecorded + [
            _Unrecorded(m, TURN_NOT_STARTED_REASON) for m in self._in_hand
        ]
        if ended:
            stashed = {
                held_key(m)
                for stash in self._state.deferred_by_conversation.values()
                for m in stash.get("messages") or ()
            }
            lost = [u for u in ended if held_key(u.message) not in stashed]
            if not lost or self._record(lost):
                self._unrecorded = []
                if lost:
                    self._log.warning(
                        "[ekho-autoreply] the turn for %d acknowledged message(s) never "
                        "started; dead-lettered (%s): %s",
                        len(lost),
                        _reasons(lost),
                        _id_list([u.message for u in lost]),
                    )
            else:
                self._unrecorded = lost
            self._in_hand = []
        self._sync()

    def close(self) -> None:
        """Dead-letter what is still held back. On failure the file stays, and
        the next process that polls recovers it."""
        self.settle_tick()
        self._next_recovery = None
        self.recover_orphans(claimed_only=True)
        if self._unrecorded:
            return  # that write failed a moment ago
        owed = [_Unrecorded(message, LOOP_STOPPED_REASON) for _key, message in self._owed()]
        if not owed or not self._record(owed):
            return
        self._log.warning(
            "[ekho-autoreply] stopped while holding back %d message(s) that had no turn; "
            "dead-lettered (%s): %s",
            len(owed),
            LOOP_STOPPED_REASON,
            _id_list([u.message for u in owed]),
        )
        self._state.deferred_by_conversation.clear()
        self._sync()

    # -- the file

    def _sync(self) -> None:
        """Make the file say what is owed. Never raises."""
        owed: List[Tuple[Any, Any]] = []
        try:
            owed = self._owed()
            keys = tuple(key for key, _message in owed)
            if keys == self._written:
                return
            if owed:
                self._write([message for _key, message in owed])
            else:
                self._remove()
            self._written = keys
            self._unsynced_said.clear()
        except Exception as exc:  # noqa: BLE001 — must not break a tick or an exit
            missing = [message for key, message in owed if key not in self._written]
            if _ids(missing) in self._unsynced_said:  # retried every tick
                return
            self._unsynced_said.add(_ids(missing))
            if missing:
                self._log.warning(
                    "[ekho-autoreply] could not update the record of held-back messages "
                    "(will retry); %d message(s) are not on disk and would be lost if this "
                    "process ended now, ids %s: %s",
                    len(missing),
                    _id_list(missing),
                    exc,
                )
            else:
                self._log.warning(
                    "[ekho-autoreply] could not update the record of held-back messages "
                    "(will retry); it may name messages that are no longer held back: %s",
                    exc,
                )

    def _own_name(self, directory: str) -> str:
        return os.path.join(
            directory, f"deferred-{self._pid}-{self._start}-{secrets.token_hex(4)}.json"
        )

    def _write(self, messages: Sequence[Any]) -> None:
        from .autoreply import _message_snapshot

        if self._path is None:
            directory = state_dir()
            os.makedirs(directory, mode=0o700, exist_ok=True)
            self._path = self._own_name(directory)
        payload = {
            "version": _VERSION,
            "pid": self._pid,
            "process_start": self._start,
            "messages": [_message_snapshot(m) for m in messages],
        }
        tmp = self._path + ".tmp"
        _unlink(tmp)  # a leftover of a failed write; O_EXCL below keeps 0600 certain
        fd: Optional[int] = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            _try_lock(fd)  # before there is anything to read, and kept
            with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as fh:
                json.dump(payload, fh)
            if fcntl is None:  # Windows renames no file that is open
                os.close(fd)
                fd = None
            os.replace(tmp, self._path)
        except BaseException:
            if fd is not None:
                os.close(fd)
            _unlink(tmp)
            raise
        self._swap_lock(fd)

    def _swap_lock(self, fd: Optional[int]) -> None:
        previous, self._lock_fd = self._lock_fd, fd
        if previous is not None:
            os.close(previous)

    def _remove(self) -> None:
        if self._path is not None:
            _unlink(self._path)
            self._path = None
            self._swap_lock(None)

    def _record(self, ended: Sequence[_Unrecorded]) -> bool:
        from .autoreply import append_dead_letters

        try:
            _end_torn_line()
            append_dead_letters(
                [
                    (u.message, SimpleNamespace(reason=u.reason, kind="deferred", key_id=None))
                    for u in ended
                ]
            )
            self._failures_said.clear()
            return True
        except Exception as exc:  # noqa: BLE001
            messages = [u.message for u in ended]
            if _ids(messages) not in self._failures_said:  # retried every tick
                self._failures_said.add(_ids(messages))
                self._log.warning(
                    "[ekho-autoreply] dead-letter write failed (%s) for %d message(s), "
                    "will retry; ids %s: %s",
                    _reasons(ended),
                    len(messages),
                    _id_list(messages),
                    exc,
                )
            return False

    # -- files of processes that ended

    def recover_orphans(self, *, claimed_only: bool = False) -> None:
        """Turn files whose process is gone into dead-letter records. Looks at
        most once per ``RECOVERY_INTERVAL_S``. Never raises. ``claimed_only``: just
        finish what this process has already taken over."""
        if claimed_only and not self._claims:
            return
        now = self._clock()
        if self._next_recovery is not None and now < self._next_recovery:
            return
        self._next_recovery = now + RECOVERY_INTERVAL_S
        try:
            directory = state_dir()
            names = sorted(os.listdir(directory))
        except FileNotFoundError:
            return
        except Exception as exc:  # noqa: BLE001
            self._log.warning(
                "[ekho-autoreply] cannot look for messages a previous process left: %s", exc
            )
            return
        for name in names:
            path = os.path.join(directory, name)
            try:
                if path in self._claims:
                    self._finish(path)
                elif not claimed_only and name not in self._ignored:
                    claimed = self._claim(directory, name)
                    if claimed is not None:
                        self._finish(claimed)
            except _NotAPlainFile:
                self._ignored.add(name)
                self._log.warning(
                    "[ekho-autoreply] %s has the name of a record of held-back messages but "
                    "is not a regular file; it is ignored",
                    path,
                )
            except Exception as exc:  # noqa: BLE001 — one bad file must not hide the rest
                self._log.warning(
                    "[ekho-autoreply] could not recover %s (will retry): %s", name, exc
                )

    def _claim(self, directory: str, name: str) -> Optional[str]:
        """Take over the file of a process that ended: its new path, or None when
        it is not ours to take. Locked before the rename and until it is gone, so
        nobody can take it from a claimant that is merely slow."""
        match = _NAME.match(name)
        if match is None:
            return None
        pid, foreign = int(match.group(1)), _is_foreign(match.group(2))
        if not foreign and not _has_ended(pid, match.group(2)):
            return None
        path = os.path.join(directory, name)
        try:
            fd: Optional[int] = _open_plain(path)
        except FileNotFoundError:
            return None  # its owner or another process was faster
        try:
            lock = _try_lock(fd)
            if lock == _HELD or (foreign and lock == _NO_LOCKS) or not _still_named(path, fd):
                return None
            if match.group(3):
                # Never renamed into place: the file it was for has the last good
                # state. A live foreign writer may be about to lock it.
                old = time.time() - os.fstat(fd).st_mtime > FOREIGN_TMP_MIN_AGE_S
                if foreign and not old:
                    return None
                if fcntl is None:
                    os.close(fd)
                    fd = None
                _unlink(path)
                return None
            if fcntl is None:  # Windows renames no file that is open
                os.close(fd)
                fd = None
            claimed = self._own_name(directory)
            try:
                os.rename(path, claimed)
            except FileNotFoundError:
                return None  # without a lock: another process claimed it first
            self._claims[claimed] = _Claim(fd, pid)
            fd = None
            return claimed
        finally:
            if fd is not None:
                os.close(fd)

    def _finish(self, path: str) -> None:
        """Record a claimed file and remove it. Kept and tried again at the next
        look when that fails."""
        claim = self._claims[path]
        if not claim.recorded:
            if not self._dead_letter_file(path):
                return
            claim.recorded = True
        _unlink(path)
        del self._claims[path]
        if claim.fd is not None:
            os.close(claim.fd)

    def _dead_letter_file(self, path: str) -> bool:
        """True when the file has served its purpose and can go."""
        claim = self._claims[path]
        raw = _read(path, claim.fd)
        try:
            messages = _parse(raw)
        except (ValueError, RecursionError) as exc:
            aside = os.path.join(os.path.dirname(path), f"unreadable-{os.path.basename(path)}")
            os.rename(path, aside)
            self._log.warning(
                "[ekho-autoreply] the record a previous process left cannot be read (%s); "
                "kept as %s",
                exc,
                aside,
            )
            return True
        # _message_snapshot returns a namespace's own dict, so the dead letter
        # has the shape it would have had in the process that ended.
        revived = [SimpleNamespace(**m) for m in messages]
        if revived:
            if not self._record([_Unrecorded(m, PROCESS_ENDED_REASON) for m in revived]):
                return False
            self._log.warning(
                "[ekho-autoreply] process %d ended while it still held %d message(s); "
                "dead-lettered (%s): %s",
                claim.pid,
                len(revived),
                PROCESS_ENDED_REASON,
                _id_list(revived),
            )
        return True


def _reasons(ended: Iterable[_Unrecorded]) -> str:
    return ", ".join(sorted({u.reason for u in ended}))


def _read(path: str, fd: Optional[int]) -> bytes:
    own = _open_plain(path) if fd is None else fd
    try:
        os.lseek(own, 0, os.SEEK_SET)
        chunks = []
        while True:
            chunk = os.read(own, 1 << 20)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
    finally:
        if fd is None:
            os.close(own)


def _parse(raw: bytes) -> List[Dict[str, Any]]:
    """The messages of a file this version wrote. ValueError for anything else."""
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("not an object")
    version = data.get("version")
    if type(version) is not int or version != _VERSION:
        raise ValueError(f"version is not {_VERSION}")
    messages = data.get("messages")
    if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
        raise ValueError("messages is not a list of objects")
    return messages


def _end_torn_line() -> None:
    """A write that failed half-way leaves a line without its end; the next
    record must not be glued to it."""
    from .autoreply import default_dead_letter_path

    try:
        with open(default_dead_letter_path(), "rb+") as fh:
            if fh.seek(0, os.SEEK_END) > 0:
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    fh.write(b"\n")
    except FileNotFoundError:
        pass


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
