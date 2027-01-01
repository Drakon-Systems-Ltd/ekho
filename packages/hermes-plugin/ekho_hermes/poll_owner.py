"""Which process on this box may read the Ekho inbox (#248).

Reading is destructive: the loop acks a batch before the turn runs, so a
message a short-lived process picks up can end with that process. Hermes loads
plugins in every process it starts, so the question "may *I* poll?" is asked
before every tick, before anything is read or acknowledged:

1. ``EKHO_AUTOREPLY_DISABLE=1``: there is no loop at all (``connection.py``).
2. The running gateway is this process (or this is the plugin-host process the
   gateway itself runs its plugins in): poll.
3. The running gateway is another process, or the gateway lock is held (or
   Hermes cannot check it): do not poll.
4. No gateway: poll only in an interactive terminal session, or in a backend
   Hermes itself identifies as ``serve``. Everything else leaves the messages
   on the relay and says so once.
5. The gateway cannot be asked, or the answer is not a pid (unknown Hermes):
   poll, as before this module.

Every tick and not once in ``register``: the gateway claims its pid file after
it has loaded its plugins, and an interactive session can outlive the start of
a gateway. Nothing here reads argv text, and no environment variable is ever
taken as a reason to poll on its own, because children inherit those.

No Hermes import at module level: this must load without Hermes present.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, Mapping, NamedTuple, Optional

from .deferred_journal import DeferredJournal

logger = logging.getLogger("ekho_hermes.poll_owner")

# Set by Hermes in a process that lives for one job or one question. Used only
# as reasons NOT to poll, so inheriting one can never add a second reader.
_CRON_ENV = ("_HERMES_CRON_WORKER_BOOT", "_HERMES_CRON_EXTERNAL_WORKER")
_ONE_SHOT_ENV = ("HERMES_SINGLE_QUERY_SESSION", "HERMES_KANBAN_TASK")
_INTERACTIVE_ENV = "HERMES_INTERACTIVE"
_PLUGIN_HOST_MODULE = "hermes_cli.plugin_host_child"

# A gateway passes through "no gateway is running" while it starts; replacing an
# old one alone may take 15 s. Hold the warning back for this many ticks (30 s)
# unless the process is known to be short-lived.
UNOWNED_TICKS_BEFORE_WARNING = 6

_HOW_TO_RECEIVE = (
    "To receive messages, run the Hermes gateway for this profile (`hermes gateway`); "
    "polling starts by itself in the process that is the gateway"
)


class _NotAPid(Exception):
    """Our own text about an answer of Hermes, so it can go into the log."""


class Decision(NamedTuple):
    poll: bool
    reason: str
    gateway_pid: Optional[int] = None


_state_lock = threading.Lock()
_host_context: Any = None
_last_decision: Optional[Decision] = None


def set_host_context(ctx: Any) -> None:
    """Remember the plugin context, for ``ctx.process_role()`` where it exists."""
    global _host_context
    _host_context = ctx


def reset_for_tests() -> None:
    global _host_context, _last_decision
    with _state_lock:
        _host_context = None
        _last_decision = None


def inbox_note(
    env: Optional[Mapping[str, str]] = None, *, has_messages: bool = False
) -> Optional[str]:
    """What ``ekho_inbox`` must say in a process that does not poll, else None.

    ``ekho_inbox`` reads the loop's in-memory cache. Without a loop an empty list
    means "not read here", not "no messages"; and a process that has left the
    inbox to a gateway still has what it read before."""
    env = os.environ if env is None else env
    decision = _last_decision
    if env.get("EKHO_AUTOREPLY_DISABLE") == "1":
        why = "auto-reply is disabled in it"
    elif decision is None:
        if has_messages:
            return None
        return "This process has not read the Ekho inbox yet, so this list says nothing about it."
    elif decision.poll:
        return None
    elif decision.reason == "other-gateway":
        why = "it leaves that to the Hermes gateway"
    else:
        why = "no Hermes gateway is running and this is not an interactive session"
    if has_messages:
        rest = "This list is what it read earlier; newer messages are not in it."
    else:
        rest = "An empty list here does not mean there are no messages."
    return f"This process does not read the Ekho inbox ({why}). {rest}"


# --- Questions about this process ------------------------------------------


def _gateway_pid() -> Optional[int]:
    """Pid of the running gateway of this HERMES_HOME, or None. Raises when this
    Hermes cannot answer, or answers something that is not a pid.

    ``cleanup_stale=False`` is what we ask for: leave Hermes' files alone. An older
    Hermes still removes a lock file it may not open. To see whether the gateway
    lock is held, Hermes takes it for a moment."""
    import gateway.status as status  # type: ignore

    get_running_pid = status.get_running_pid
    # Hermes recognises a running gateway by its command line and misses some of
    # its own entry points. The lock this process holds needs no such guess.
    owns_lock = getattr(status, "owns_gateway_runtime_lock", None)
    if callable(owns_lock) and owns_lock() is True:
        return os.getpid()
    pid = get_running_pid(cleanup_stale=False)
    if pid is None:
        return None
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        # Its text is not ours to log: it could be anything.
        raise _NotAPid(f"get_running_pid gave a {type(pid).__name__} that is not a pid")
    return pid


def _gateway_lock_held() -> bool:
    """Some process holds the gateway lock of this HERMES_HOME. ``get_running_pid``
    makes the same probe but then gives None for a holder whose command line it
    does not recognise, or whose pid belongs to another container."""
    import gateway.status as status  # type: ignore

    active = getattr(status, "is_gateway_runtime_lock_active", None)
    return callable(active) and active() is True


def _is_plugin_host() -> bool:
    """This process is Hermes' own plugin host (``plugins.isolation: host``):
    the module Python is executing as ``__main__``, not a name on a command line."""
    spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    return getattr(spec, "name", None) == _PLUGIN_HOST_MODULE


def _terminal_app_running() -> bool:
    """A prompt_toolkit application is running in THIS process. That is what the
    interactive Hermes CLI is while it is open, and no child inherits it."""
    module = sys.modules.get("prompt_toolkit.application.current")
    get_app = getattr(module, "get_app_or_none", None)
    try:
        return callable(get_app) and get_app() is not None
    except Exception:  # noqa: BLE001 — no answer is not a yes
        return False


def _is_serve_backend() -> bool:
    """Hermes says this process is ``hermes serve``/``dashboard``. Of the roles
    only this one is process-local; ``gateway`` and ``tui`` follow variables a
    child inherits, so they are not evidence."""
    role = getattr(_host_context, "process_role", None)
    try:
        return callable(role) and role() == "serve"
    except Exception:  # noqa: BLE001
        return False


class PollOwner:
    """Answers "may this process poll now?" and logs each change once."""

    def __init__(
        self,
        log: Optional[logging.Logger] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> None:
        self._log = log or logger
        self._env = os.environ if env is None else env
        self._was_interactive = False
        self._unowned_ticks = 0
        self._unnamed_ticks = 0
        self._said: set = set()

    def _short_lived(self) -> Optional[str]:
        if any(self._env.get(name) for name in _CRON_ENV):
            return "cron worker"
        if any(self._env.get(name) for name in _ONE_SHOT_ENV):
            return "one-shot run"
        return None

    def _interactive(self) -> bool:
        # Sticky: the application is briefly gone while an editor or a picker
        # has the terminal, and the session is still the same session.
        if not self._was_interactive:
            self._was_interactive = (
                self._env.get(_INTERACTIVE_ENV) == "1" and _terminal_app_running()
            )
        return self._was_interactive

    def decide(self) -> Decision:
        try:
            pid = _gateway_pid()
            unnamed = pid is None and _gateway_lock_held()
        except Exception as exc:  # noqa: BLE001 — an unknown Hermes must not go deaf
            self._once(
                "unknown",
                logging.WARNING,
                "[ekho-autoreply] cannot ask this Hermes whether a gateway is running "
                "(%s); polling the inbox in this process as before",
                # Any other text is not ours to log: it can hold paths.
                exc if isinstance(exc, _NotAPid) else type(exc).__name__,
            )
            return Decision(True, "unknown-hermes")
        self._unnamed_ticks = self._unnamed_ticks + 1 if unnamed else 0
        short_lived = self._short_lived()
        if unnamed:
            # Said from the second tick on: another process making this same probe
            # holds the lock for a moment, and that is not a gateway. A short-lived
            # process may have no second tick. Answers that keep changing must not
            # keep this process silent for longer than an unowned one, so these
            # ticks count there too.
            self._unowned_ticks += 1
            if (
                short_lived
                or self._unnamed_ticks > 1
                or self._unowned_ticks >= UNOWNED_TICKS_BEFORE_WARNING
            ):
                self._unowned_ticks = 0
                self._once(
                    "unnamed-gateway",
                    logging.WARNING,
                    "[ekho-autoreply] NOT reading the inbox: the Hermes gateway lock of "
                    "this profile is held or cannot be checked, and Hermes names no running "
                    "gateway. This process leaves the inbox to the gateway. If no process "
                    "answers Ekho messages, restart the gateway with `hermes gateway`",
                )
            return Decision(False, "other-gateway")
        if pid is not None:
            self._unowned_ticks = 0
            if pid == os.getpid():
                return Decision(True, "gateway", pid)
            if _is_plugin_host():
                if os.getppid() == pid:
                    return Decision(True, "gateway-plugin-host", pid)
                self._once(
                    "foreign-plugin-host",
                    logging.WARNING,
                    "[ekho-autoreply] NOT reading the inbox: this plugin-host process was "
                    "not started directly by the running gateway (pid %d). If no other "
                    "process answers Ekho messages, set plugins.isolation: in_process",
                    pid,
                )
            return Decision(False, "other-gateway", pid)
        if short_lived is None:
            if self._interactive():
                return Decision(True, "interactive")
            if _is_serve_backend():
                return Decision(True, "serve")
        self._unowned_ticks += 1
        if short_lived or self._unowned_ticks >= UNOWNED_TICKS_BEFORE_WARNING:
            self._once(
                "unowned",
                logging.WARNING,
                "[ekho-autoreply] NOT reading the inbox: no Hermes gateway is running and "
                "this process is %s. Messages stay unread on the relay. %s",
                f"a {short_lived}" if short_lived else "not an interactive session",
                _HOW_TO_RECEIVE,
            )
        return Decision(False, "unowned")

    def check(self) -> Decision:
        """``decide`` plus the lines about a change, and the shared state behind
        ``inbox_note``."""
        global _last_decision
        decision = self.decide()
        if decision.poll:
            self._unowned_ticks = 0  # it reads, so it has not been silent
        with _state_lock:
            previous, _last_decision = _last_decision, decision
        if decision.reason == "other-gateway" and decision.gateway_pid is not None:
            self._once(
                "other-gateway",
                logging.INFO,
                "[ekho-autoreply] not reading the inbox in this process: it leaves that "
                "to the running Hermes gateway (pid %d)",
                decision.gateway_pid,
            )
        elif decision.poll and previous is not None and not previous.poll:
            self._log.info(
                "[ekho-autoreply] this process now reads the inbox (%s)", decision.reason
            )
        return decision

    def _once(self, key: str, level: int, message: str, *args: Any) -> None:
        if key in self._said:
            return
        self._said.add(key)
        self._log.log(level, message, *args)


# --- What the loop asks before and after each tick --------------------------


class _InboxFeed:
    """The relay client as one tick sees it. ``draining`` answers ``get_inbox``
    from the last real response without its messages: the stash is then served
    in its usual context and the relay is not asked for anything new."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self._last: Any = None
        self.draining = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def get_inbox(self, *args: Any, **kwargs: Any) -> Any:
        if self.draining:
            return self._without_messages()
        self._last = self._client.get_inbox(*args, **kwargs)
        return self._last

    def _without_messages(self) -> Any:
        last = self._last
        if last is None:
            return SimpleNamespace(messages=[])
        if dataclasses.is_dataclass(last) and not isinstance(last, type):
            fields = {f.name: getattr(last, f.name) for f in dataclasses.fields(last)}
        else:
            fields = dict(getattr(last, "__dict__", {}))
        return SimpleNamespace(**{**fields, "messages": [], "conversation_history": {}})


class LoopGuard:
    """Everything the poll loop needs around a tick. Used from the loop thread
    only, so it needs no lock of its own."""

    def __init__(
        self,
        client: Any,
        state: Any,
        log: logging.Logger,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._state = state
        self._log = log
        self._feed = _InboxFeed(client)
        self._owner = PollOwner(log)
        self._draining_said = False
        self.journal = DeferredJournal(state, log=log, clock=clock)
        state.journal = self.journal

    def before_tick(self) -> Any:
        """The client this tick may use, or None when it must not run."""
        decision = self._owner.check()
        if decision.poll:
            self._feed.draining = self._draining_said = False
            self.journal.recover_orphans()
            return self._feed
        if not self._state.deferred_by_conversation:
            # No tick will run, but what an earlier one could not record is still owed.
            self.journal.settle_tick()
            self.journal.recover_orphans(claimed_only=True)
            return None
        # Acked here, so only this process can still give them their turn.
        self._feed.draining = True
        if not self._draining_said:
            self._draining_said = True
            self._log.info(
                "[ekho-autoreply] no longer reading the inbox; finishing %d held-back "
                "conversation(s) first",
                len(self._state.deferred_by_conversation),
            )
        return self._feed

    def after_tick(self) -> None:
        self.journal.settle_tick()

    def turn_started(self) -> None:
        self.journal.turn_started()

    def close(self) -> None:
        """The loop is over: whatever is still held back gets its record."""
        self.journal.close()
