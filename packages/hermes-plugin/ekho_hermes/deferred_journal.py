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

Not covered: a process killed between appending the dead-letter records and
removing the file (two adjacent calls) leaves the file, and the messages are
recorded a second time. The other order would lose them.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import sys
import time
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

try:
    import fcntl
except ImportError:  # Windows: no pid namespaces either
    fcntl = None  # type: ignore

logger = logging.getLogger("ekho_hermes.deferred_journal")

PROCESS_ENDED_REASON = "deferred_process_ended"
LOOP_STOPPED_REASON = "deferred_loop_stopped"
TURN_NOT_STARTED_REASON = "turn_not_started"
RECOVERY_INTERVAL_S = 60.0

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


def _try_lock(fd: int) -> bool:
    """False when another process holds it, or when locks do not work here."""
    if fcntl is None:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _lock_is_free(path: str) -> bool:
    """Nobody holds the file now at ``path``. An owner locks each new version
    before it takes the name, so a free lock on that very file means no owner."""
    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        return _try_lock(fd) and os.path.samestat(os.fstat(fd), os.stat(path))
    except FileNotFoundError:
        return False
    finally:
        os.close(fd)


def owner_is_gone(pid: int, start: str, path: str) -> bool:
    """True only when the process that owns ``path`` has certainly ended."""
    if start.count(".") == 2 and start.rpartition(".")[0] != _pid_space():
        return _lock_is_free(path)
    current = process_start(pid)
    if current is None:
        return True
    if _UNKNOWN_START in (current, start):
        return False
    return not _same_start(current, start)


# --- The journal ---------------------------------------------------------------


class NullJournal:
    """What a tick outside a loop uses: nothing outlives it anyway."""

    def hold(self, messages: Iterable[Any]) -> None: ...

    def covering(self, conversation_ids: Iterable[str]) -> None: ...

    def keep(self, messages: Iterable[Any]) -> None: ...

    def settle_tick(self) -> None: ...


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


class DeferredJournal:
    """One loop's file, and the recovery of files other processes left behind."""

    def __init__(
        self,
        state: Any,
        *,
        log: Optional[logging.Logger] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._state = state
        self._log = log or logger
        self._clock = clock
        self._pid = os.getpid()
        self._start = process_start(self._pid) or _UNKNOWN_START
        self._path: Optional[str] = None
        self._lock_fd: Optional[int] = None
        self._written: Tuple[Any, ...] = ()
        self._write_failing = False
        # Acked (or about to be) in the running tick, with no turn yet.
        self._in_hand: List[Any] = []
        # Ended without a turn, and their dead letter could not be written yet.
        self._unrecorded: List[Any] = []
        # Conversations whose stash the coming turn carries.
        self._covering: Set[str] = set()
        self._next_recovery: Optional[float] = None
        self._claims: Dict[str, int] = {}  # path -> locked fd
        self._recorded: Set[str] = set()
        self._failures_said: Set[Tuple[str, str]] = set()  # until a write works again

    # -- what is owed a turn or a record

    def _owed(self) -> List[Tuple[Any, Any]]:
        """``(key, message)`` for every acked message with no turn, once each."""
        from .autoreply import held_key

        owed = {}
        for conv, stash in self._state.deferred_by_conversation.items():
            if conv not in self._covering:
                for message in stash.get("messages") or ():
                    owed.setdefault(held_key(message), message)
        for message in (*self._in_hand, *self._unrecorded):
            owed.setdefault(held_key(message), message)
        return list(owed.items())

    def hold(self, messages: Iterable[Any]) -> None:
        """This tick acks ``messages`` and has not started their turn. Called
        before the ack: the other order has a moment with neither."""
        self._in_hand = list(messages)
        self._sync()

    def covering(self, conversation_ids: Iterable[str]) -> None:
        """The next turn carries these stashes; they leave memory only after it."""
        self._covering = set(conversation_ids)

    def keep(self, messages: Iterable[Any]) -> None:
        """Their dead letter could not be written: keep them, try again."""
        self._unrecorded.extend(messages)

    def turn_started(self) -> None:
        """The turn's process runs: the messages it carries have had their turn,
        also when something later cuts that turn short."""
        self._in_hand = []
        self._sync()

    def settle_tick(self) -> None:
        """The tick is over. A message still in hand was acked and its turn never
        started (the tick or the spawn failed), and nothing else holds it."""
        from .autoreply import held_key

        self._covering = set()
        ended = self._unrecorded + self._in_hand
        self._in_hand, self._unrecorded = [], []
        if ended:
            stashed = {key for key, _message in self._owed()}
            lost = [m for m in ended if held_key(m) not in stashed]
            if lost and self._record(lost, TURN_NOT_STARTED_REASON):
                self._log.warning(
                    "[ekho-autoreply] the turn for %d acknowledged message(s) never "
                    "started; dead-lettered (%s): %s",
                    len(lost),
                    TURN_NOT_STARTED_REASON,
                    _id_list(lost),
                )
            else:
                self._unrecorded = lost
        self._sync()

    def close(self) -> None:
        """Dead-letter what is still held back. On failure the file stays, and
        the next process that polls recovers it."""
        self.settle_tick()
        owed = [message for _key, message in self._owed()]
        if not owed:
            return
        if not self._record(owed, LOOP_STOPPED_REASON):
            return
        self._log.warning(
            "[ekho-autoreply] stopped while holding back %d message(s) that had no turn; "
            "dead-lettered (%s): %s",
            len(owed),
            LOOP_STOPPED_REASON,
            _id_list(owed),
        )
        self._state.deferred_by_conversation.clear()
        self._unrecorded = []
        self._sync()

    # -- the file

    def _sync(self) -> None:
        """Make the file say what is owed. Never raises."""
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
            self._write_failing = False
        except Exception as exc:  # noqa: BLE001 — must not break a tick or an exit
            if not self._write_failing:
                self._write_failing = True
                self._log.warning(
                    "[ekho-autoreply] could not update the record of held-back messages "
                    "(retrying every tick); they would be lost if this process ended now: %s",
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
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            lock_fd = os.open(tmp, os.O_RDWR)
        except BaseException:
            _unlink(tmp)
            raise
        try:
            _try_lock(lock_fd)
            os.replace(tmp, self._path)
        except BaseException:
            os.close(lock_fd)
            _unlink(tmp)
            raise
        self._swap_lock(lock_fd)

    def _swap_lock(self, fd: Optional[int]) -> None:
        previous, self._lock_fd = self._lock_fd, fd
        if previous is not None:
            os.close(previous)

    def _remove(self) -> None:
        if self._path is not None:
            _unlink(self._path)
            self._path = None
            self._swap_lock(None)

    def _record(self, messages: Sequence[Any], reason: str) -> bool:
        from .autoreply import append_dead_letters

        verdict = SimpleNamespace(reason=reason, kind="deferred", key_id=None)
        try:
            _end_torn_line()
            append_dead_letters([(m, verdict) for m in messages])
            self._failures_said.clear()
            return True
        except Exception as exc:  # noqa: BLE001
            ids = _id_list(messages)
            if (reason, ids) not in self._failures_said:  # retried every tick
                self._failures_said.add((reason, ids))
                self._log.warning(
                    "[ekho-autoreply] dead-letter write failed (%s) for %d message(s), "
                    "will retry; ids %s: %s",
                    reason,
                    len(messages),
                    ids,
                    exc,
                )
            return False

    # -- files of processes that ended

    def recover_orphans(self) -> None:
        """Turn files whose process is gone into dead-letter records. Looks at
        most once per ``RECOVERY_INTERVAL_S``. Never raises."""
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
            try:
                self._recover(directory, name)
            except Exception as exc:  # noqa: BLE001 — one bad file must not hide the rest
                self._log.warning(
                    "[ekho-autoreply] could not recover %s (will retry): %s", name, exc
                )

    def _recover(self, directory: str, name: str) -> None:
        match = _NAME.match(name)
        if match is None:
            return
        path = os.path.join(directory, name)
        if path not in self._claims:
            pid = int(match.group(1))
            if not owner_is_gone(pid, match.group(2), path):
                return
            if match.group(3):
                _unlink(path)  # never renamed into place: its file has the last good state
                return
            claimed = self._own_name(directory)
            try:
                os.rename(path, claimed)
            except FileNotFoundError:
                return  # another process claimed it first
            path = claimed
            self._claims[path] = os.open(path, os.O_RDWR)
            _try_lock(self._claims[path])
        if path not in self._recorded and not self._dead_letter_file(path):
            return  # still claimed, tried again at the next look
        _unlink(path)
        os.close(self._claims.pop(path))
        self._recorded.discard(path)

    def _dead_letter_file(self, path: str) -> bool:
        """True when the file has served its purpose and can go."""
        with open(path, encoding="utf-8") as fh:
            raw = fh.read()
        try:
            data = json.loads(raw)
            pid, messages = data["pid"], data["messages"]
            if not isinstance(messages, list):
                raise ValueError("messages is not a list")
        except (ValueError, KeyError, TypeError) as exc:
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
        revived = [SimpleNamespace(**m) if isinstance(m, dict) else m for m in messages]
        if revived:
            if not self._record(revived, PROCESS_ENDED_REASON):
                return False
            self._recorded.add(path)
            self._log.warning(
                "[ekho-autoreply] process %s ended while holding %d message(s) that had no "
                "turn; dead-lettered (%s): %s",
                pid,
                len(revived),
                PROCESS_ENDED_REASON,
                _id_list(revived),
            )
        return True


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
