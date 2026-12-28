"""#248: one process reads the inbox, and an acked message outlives its process.

Every test that is about a process ending uses real processes. This file is
also their program: ``python test_issue248_poll_owner.py '<json>'`` runs the
plugin's public loop (``start_autoreply`` or ``register``) against a relay made of files, with
a stub ``gateway.status``. Nothing is asserted after a fixed sleep: a test waits
for something the processes wrote, up to ``LIMIT_S``.

Each child ends by itself after ``CHILD_LIFE_S`` and is killed by its own pid in
the teardown.
"""

import contextlib
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

LIMIT_S = 40.0
CHILD_LIFE_S = 150.0
POLL_S = 0.03
HERE = Path(__file__).resolve()
PLUGIN_ROOT = HERE.parents[1]
SDK_ROOT = HERE.parents[3] / "sdks" / "python"
SHORT_LIVED_ENV = (
    "HERMES_SINGLE_QUERY_SESSION",
    "HERMES_KANBAN_TASK",
    "_HERMES_CRON_WORKER_BOOT",
    "_HERMES_CRON_EXTERNAL_WORKER",
    "HERMES_INTERACTIVE",
    "_HERMES_GATEWAY",
    "EKHO_AUTOREPLY_DISABLE",
)


# ---------------------------------------------------------------------------
# The child process
# ---------------------------------------------------------------------------


def _child_main(cfg):
    root = Path(cfg["root"])
    name = cfg["name"]
    sys.path[:0] = [str(PLUGIN_ROOT), str(SDK_ROOT)]
    threading.Thread(
        target=lambda: (time.sleep(CHILD_LIFE_S), os._exit(97)), daemon=True
    ).start()

    def event(kind, **fields):
        line = json.dumps({"ev": kind, "pid": os.getpid(), "who": name, **fields}) + "\n"
        fd = os.open(root / "events", os.O_WRONLY | os.O_APPEND | os.O_CREAT)
        # On a line of its own also after one that a SIGKILL cut short.
        os.write(fd, ("\n" + line).encode())
        os.close(fd)

    def wait_for(path):
        while not (root / path).exists():
            time.sleep(0.01)

    # --- the stub of Hermes
    mode = cfg.get("gateway", "file")
    if mode != "real":
        status = types.ModuleType("gateway.status")

        def get_running_pid(pid_path=None, *, cleanup_stale=True):
            event("asked", cleanup_stale=cleanup_stale)
            if mode == "raise":
                raise RuntimeError("no idea")
            try:
                return int((root / "gateway.pid").read_text())
            except (FileNotFoundError, ValueError):
                return None

        status.owns_gateway_runtime_lock = lambda: bool(cfg.get("owns_lock"))
        status.is_gateway_runtime_lock_active = lambda: (root / "gateway.locked").exists()
        if mode != "nofunc":
            status.get_running_pid = get_running_pid
        package = types.ModuleType("gateway")
        package.__path__ = []
        package.status = status
        sys.modules["gateway"] = package
        sys.modules["gateway.status"] = None if mode == "missing" else status
    if cfg.get("app"):
        for part in ("prompt_toolkit", "prompt_toolkit.application"):
            sys.modules[part] = types.ModuleType(part)
        current = types.ModuleType("prompt_toolkit.application.current")
        current.get_app_or_none = lambda: object()
        sys.modules["prompt_toolkit.application.current"] = current
    if cfg.get("main_module"):
        sys.modules["__main__"].__spec__ = types.SimpleNamespace(name=cfg["main_module"])

    import logging

    class ToFile(logging.Handler):
        def emit(self, record):
            event("log", level=record.levelname, text=record.getMessage())

    log = logging.getLogger("issue248")
    log.setLevel(logging.INFO)
    log.propagate = False
    log.addHandler(ToFile())

    from ekho import InboxMessage, InboxResponse

    from ekho_hermes import autoreply

    if cfg.get("list_barrier"):
        # Hold every racer between "saw the file" and "claims it".
        real_listdir = os.listdir
        state = str(Path.home() / ".hermes" / "ekho-state")

        def listdir(path="."):
            names = real_listdir(path)
            if str(path) == state and not (root / f"listed-{name}").exists():
                (root / f"listed-{name}").touch()
                for other in cfg["list_barrier"]:
                    wait_for(f"listed-{other}")
            return names

        os.listdir = listdir

    class Relay:
        def get_inbox(self):
            messages = []
            for path in sorted((root / "inbox").iterdir()):
                if not (root / "acked" / path.name).exists():
                    messages.append(InboxMessage.from_dict(json.loads(path.read_text())))
            event("get_inbox", ids=[m.message_id for m in messages])
            return InboxResponse(
                messages=messages, controls=[], operator_trusted=True, peer_autoreply=True
            )

        def ack_messages(self, acks):
            # What a kill at this very moment would leave behind.
            state = Path.home() / ".hermes" / "ekho-state"
            on_disk = ""
            for path in state.glob("deferred-*.json"):
                with contextlib.suppress(FileNotFoundError):  # another process's, now recovered
                    on_disk += path.read_text()
            event("ack-asked", recorded=[
                a["message_id"] for a in acks if f"body-of-{a['message_id']}." in on_disk
            ])
            for ack in acks:
                (root / "acked" / ack["message_id"]).touch()
            event("ack", ids=[a["message_id"] for a in acks])

        def acquire_floor(self, conversation_id, ttl):
            event("floor", conv=conversation_id)
            if (root / "floor-hangs").exists():
                wait_for("floor-answers")
            return {"granted": (root / "floor-free").exists(), "holder_agent_id": "peer"}

        def release_floor(self, conversation_id):
            pass

    def report_turn(cmd):
        prompt = cmd[-1]
        ids = [p.name for p in sorted((root / "inbox").iterdir()) if f"body-of-{p.name}." in prompt]
        event("turn", ids=ids)

    def spawn(cmd, env):
        report_turn(cmd)

    if cfg.get("long_turn"):
        # A real process, started by the plugin's own spawn: an injected one counts
        # as started only when it returns. It ends by itself or with the test.
        waiter = (
            "import os, sys, time\n"
            f"end = time.monotonic() + {CHILD_LIFE_S}\n"
            "while time.monotonic() < end and not os.path.exists(sys.argv[1]): time.sleep(0.05)"
        )
        autoreply.build_oneshot_command = lambda prompt, **kw: [
            sys.executable, "-c", waiter, str(root / "turn-ends"), prompt
        ]
        real_spawn = autoreply._default_spawn

        def default_spawn(cmd, env, *, on_started=None, **kw):
            def started():
                if on_started is not None:
                    on_started()
                report_turn(cmd)

            if on_started is None:  # before #248 there was nobody to tell
                report_turn(cmd)
                return real_spawn(cmd, env, **kw)
            return real_spawn(cmd, env, on_started=started, **kw)

        autoreply._default_spawn = default_spawn
        spawn = None

    if cfg.get("fails_for"):
        real_build = autoreply.build_prompt

        def build_prompt(messages, *args, **kw):
            if any(m.message_id == cfg["fails_for"] for m in messages):
                # From here on the held-back turn of this same tick gets the floor.
                (root / "floor-free").touch()
                raise OSError("prompt too large")
            return real_build(messages, *args, **kw)

        autoreply.build_prompt = build_prompt

    if cfg.get("spawn_fails"):
        # The real spawn, so that "never started" is what it says.
        autoreply.resolve_python_exe = lambda env=None: str(root / "no-such-python")
        spawn = None

    real_join = threading.Thread.join

    def join(thread, timeout=None):
        if thread.name != "ekho-autoreply":
            return real_join(thread, timeout)
        event("stop-runs")  # stop() has raised its flag and waits for the loop
        # stop() itself gives up after 5 s and leaves the rest to recovery. This is
        # about what the loop records when it is allowed to end, on a busy machine too.
        return real_join(thread, LIMIT_S)

    threading.Thread.join = join

    start = autoreply.start_autoreply
    fakes = {"log": log, "poll_interval_s": POLL_S, "spawn": spawn, "peer_enabled": True}
    if cfg.get("role"):
        # Through the plugin's entry point: that is where the host context comes from.
        from ekho_hermes import plugin

        os.environ["EKHO_RELAY_URL"] = "http://relay.invalid"
        plugin.ensure_connected = lambda config: types.SimpleNamespace(
            client=Relay(), credentials=types.SimpleNamespace(agent_id="me"), config_dir=None
        )
        autoreply.start_autoreply = lambda **kw: start(**{**kw, **fakes})
        plugin.register(types.SimpleNamespace(
            register_tool=lambda **kw: None, process_role=lambda: cfg["role"]
        ))
        stop = None
    else:
        stop = start(client=Relay(), self_agent_id="me", **fakes)
    event("ready")
    while True:
        command = root / f"tell-{name}"
        what = command.read_text() if command.exists() else ""
        if what == "stop":
            stop()
            event("stopped")
            return
        if what == "return":
            return
        if what == "os._exit":
            os._exit(0)
        time.sleep(0.01)


if __name__ == "__main__":
    _child_main(json.loads(sys.argv[1]))
    sys.exit(0)


# ---------------------------------------------------------------------------
# The test side
# ---------------------------------------------------------------------------

import pytest  # noqa: E402


class Box:
    """One machine: a HOME, a relay made of files, and its processes."""

    def __init__(self, root):
        self.root = root
        self.home = root / "home"
        self.state = self.home / ".hermes" / "ekho-state"
        self.children = []
        for path in (self.home / ".hermes", root / "inbox", root / "acked", root / "tmp"):
            path.mkdir(parents=True)

    # processes
    def start(self, name, env=None, **cfg):
        full_env = {k: v for k, v in os.environ.items() if k not in SHORT_LIVED_ENV}
        full_env.update(
            HOME=str(self.home), HERMES_HOME=str(self.home / ".hermes"),
            TMPDIR=str(self.root / "tmp"), PYTHONDONTWRITEBYTECODE="1", **(env or {}),
        )
        proc = subprocess.Popen(
            [sys.executable, str(HERE), json.dumps({"root": str(self.root), "name": name, **cfg})],
            env=full_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=open(self.root / f"stderr-{name}", "w"),
        )
        self.children.append(proc)
        self.wait(lambda: self.events("ready", name), f"{name} to start")
        return proc

    def end(self, proc, name, how):
        if how == "SIGKILL":
            os.kill(proc.pid, signal.SIGKILL)
        else:
            (self.root / f"tell-{name}").write_text(how)
        proc.wait(timeout=LIMIT_S)

    def teardown(self):
        (self.root / "turn-ends").touch()
        for proc in self.children:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=LIMIT_S)

    # what they did
    def events(self, kind, who=None):
        try:
            lines = (self.root / "events").read_text().splitlines()
        except FileNotFoundError:
            return []
        found = []
        for line in lines:
            # A reader can see half of a line that is being written.
            with contextlib.suppress(ValueError):
                found.append(json.loads(line))
        return [e for e in found if e["ev"] == kind and who in (None, e["who"])]

    def wait(self, condition, what):
        deadline = time.monotonic() + LIMIT_S
        while time.monotonic() < deadline:
            result = condition()
            if result:
                return result
            time.sleep(0.01)
        errors = "".join(p.read_text() for p in self.root.glob("stderr-*"))
        raise AssertionError(f"waited {LIMIT_S:.0f}s for {what}\n{errors}")

    def ticks(self, who, n=6):
        """``n`` more ticks of ``who``: it asked about the gateway or polled."""
        def count():
            return len(self.events("asked", who)) + len(self.events("get_inbox", who))
        target = count() + n
        self.wait(lambda: count() >= target, f"{n} ticks of {who}")

    def polls(self, who, n=3):
        target = len(self.events("get_inbox", who)) + n
        self.wait(lambda: len(self.events("get_inbox", who)) >= target, f"{who} to poll")

    def turns(self, who=None):
        return [i for e in self.events("turn", who) for i in e["ids"]]

    def logs(self, text, who=None, level=None):
        return [
            e for e in self.events("log", who)
            if text in e["text"] and level in (None, e["level"])
        ]

    # the relay and the disk
    def send(self, *ids, conv="c1"):
        for mid in ids:
            tmp = self.root / "tmp" / mid
            tmp.write_text(json.dumps({
                "message_id": mid, "conversation_id": conv, "correlation_id": "x",
                "sender_agent_id": "peer", "sender_kind": "agent", "message_type": "direct",
                "priority": "normal", "body": {"text": f"body-of-{mid}."}, "metadata": {},
                "created_at": "2026-12-28T07:00:00.000Z", "deadline_at": "2027-12-28T07:00:00.000Z",
            }))
            tmp.rename(self.root / "inbox" / mid)

    def gateway_is(self, pid):
        tmp = self.root / "tmp" / "gateway.pid"
        tmp.write_text(str(pid))
        tmp.rename(self.root / "gateway.pid")

    def dead_letters(self):
        try:
            # Without the last piece: it is empty, or a line that is being written.
            lines = (self.state / "dead-letter.jsonl").read_text().split("\n")[:-1]
        except FileNotFoundError:
            return []
        return [json.loads(line) for line in lines if line]

    def dead_ids(self):
        return sorted(r["message"]["message_id"] for r in self.dead_letters())

    def records(self, mid):
        """Files in the state dir, other than the dead letters, that hold ``mid``."""
        found = []
        for path in self.state.glob("*") if self.state.exists() else ():
            try:
                if path.name != "dead-letter.jsonl" and f"body-of-{mid}." in path.read_text():
                    found.append(path)
            except FileNotFoundError:
                pass
        return found

    def holder(self, name, *ids, **cfg):
        """A gateway process that acked ``ids`` and waits for a busy floor."""
        proc = self.start(name, **cfg)
        self.gateway_is(proc.pid)
        for i, mid in enumerate(ids):
            self.send(mid, conv=f"conv-{i}")
        self.wait(lambda: all((self.root / "acked" / m).exists() for m in ids), "the acks")
        # Two polls after the ack: the tick that stashed the last one is over.
        self.polls(name, 2)
        return proc


@pytest.fixture
def box(tmp_path):
    b = Box(tmp_path)
    yield b
    b.teardown()


# --- Change 1: who polls ----------------------------------------------------


def test_beside_a_running_gateway_a_process_never_asks_for_the_inbox(box):
    box.gateway_is(os.getpid())
    box.send("m1")
    box.start("short", env={"HERMES_INTERACTIVE": "1"}, app=True)
    box.ticks("short")
    assert box.events("get_inbox") == []
    assert box.events("ack") == []
    said = [e for e in box.events("log", "short") if "not reading the inbox" in e["text"]]
    assert [e["level"] for e in said] == ["INFO"], "one info line per process, not per tick"
    assert all(e["cleanup_stale"] is False for e in box.events("asked"))


def test_a_gateway_that_claims_its_pid_late_starts_polling_without_a_restart(box):
    box.send("m1")
    (box.root / "floor-free").touch()
    proc = box.start("gw")
    box.ticks("gw")
    assert box.events("get_inbox") == [], "polled before it was the gateway"
    box.gateway_is(proc.pid)
    box.wait(lambda: box.turns(), "the turn")
    box.polls("gw")
    assert box.turns() == ["m1"]
    assert len(box.logs("now reads the inbox", "gw")) == 1


def test_two_processes_on_one_agent_give_each_message_exactly_one_turn(box):
    """The issue itself: a short-lived process takes the messages while another
    agent has the floor, and ends before the floor is free."""
    box.gateway_is(os.getpid())
    box.send("m1", "m2")
    short = box.start("short")
    box.ticks("short")
    gateway = box.start("gw")
    box.gateway_is(gateway.pid)
    box.end(short, "short", "os._exit")
    box.polls("gw")
    (box.root / "floor-free").touch()
    box.polls("gw", 5)
    assert sorted(box.turns("gw")) == ["m1", "m2"]
    assert sorted(box.turns()) == ["m1", "m2"]
    assert box.dead_letters() == []


def test_without_a_gateway_an_interactive_session_polls_and_its_children_do_not(box):
    interactive = {"HERMES_INTERACTIVE": "1"}
    (box.root / "floor-free").touch()
    box.start("child", env=interactive)  # inherited the variable, runs no terminal app
    box.ticks("child")
    assert box.events("get_inbox", "child") == []
    box.start("chat", env=interactive, app=True)
    box.send("m1")
    box.wait(lambda: box.turns(), "the turn")
    box.polls("chat")
    assert box.turns() == box.turns("chat") == ["m1"]
    assert box.logs("NOT reading the inbox", "chat") == []


@pytest.mark.parametrize(
    "env",
    [
        {"_HERMES_CRON_WORKER_BOOT": "1"},
        {"_HERMES_CRON_EXTERNAL_WORKER": "run-1", "HERMES_INTERACTIVE": "1"},
        {"HERMES_SINGLE_QUERY_SESSION": "1", "HERMES_INTERACTIVE": "1"},
        {},
    ],
    ids=["cron-boot", "cron-job", "one-shot", "unmarked"],
)
def test_without_a_gateway_a_process_that_is_not_a_session_leaves_the_inbox_alone(box, env):
    box.send("m1")
    # ``app``: the markers must win even over a terminal application.
    box.start("p", env=env, app=bool(env))
    box.ticks("p", 12)
    assert box.events("get_inbox") == []
    assert box.events("ack") == []
    warnings = box.logs("NOT reading the inbox", "p")
    assert [e["level"] for e in warnings] == ["WARNING"]
    assert "hermes gateway" in warnings[0]["text"], "says what is needed"


@pytest.mark.parametrize("mode", ["missing", "nofunc", "raise"])
def test_an_unknown_hermes_polls_as_before_with_one_warning(box, mode):
    (box.root / "floor-free").touch()
    box.send("m1")
    box.start("p", gateway=mode)
    box.wait(lambda: box.turns(), "the turn")
    box.polls("p", 5)
    assert box.turns() == ["m1"]
    warnings = [e for e in box.events("log", "p") if e["level"] == "WARNING"]
    assert len(warnings) == 1
    assert "polling the inbox in this process as before" in warnings[0]["text"]


@pytest.mark.parametrize("gateway_runs", [True, False], ids=["gateway", "no-gateway"])
def test_an_inherited_gateway_marker_is_not_the_gateway(box, gateway_runs):
    if gateway_runs:
        box.gateway_is(os.getpid())  # the child's parent, as in a real gateway
    box.send("m1")
    box.start("p", env={"_HERMES_GATEWAY": "1"}, role="gateway")
    box.ticks("p")
    assert box.events("get_inbox") == []
    assert box.events("ack") == []


def test_a_serve_backend_polls_only_while_no_gateway_runs(box):
    box.gateway_is(os.getpid())
    (box.root / "floor-free").touch()
    box.send("m1")
    box.start("serve", role="serve")
    box.ticks("serve")
    assert box.events("get_inbox") == []
    (box.root / "gateway.pid").unlink()
    box.wait(lambda: box.turns(), "the turn")
    assert box.turns() == ["m1"]


def test_the_plugin_host_of_the_gateway_polls_and_a_strange_one_says_it_does_not(box):
    """``plugins.isolation: host``: the plugin's own pid is never the gateway's."""
    (box.root / "floor-free").touch()
    host = {"main_module": "hermes_cli.plugin_host_child"}
    other = box.start("other")
    box.gateway_is(other.pid)  # a live process, but not the parent of "strange"
    box.start("strange", **host)
    box.ticks("strange")
    assert box.events("get_inbox", "strange") == []
    assert len(box.logs("NOT reading the inbox", "strange", "WARNING")) == 1
    box.end(other, "other", "os._exit")
    box.gateway_is(os.getpid())
    box.start("hosted", **host)
    box.polls("hosted")


def test_a_gateway_that_starts_later_takes_over_and_the_stash_is_finished_first(box):
    chat = box.start("chat", env={"HERMES_INTERACTIVE": "1"}, app=True)
    box.send("held")
    box.wait(lambda: box.events("ack"), "the ack")
    box.polls("chat", 2)
    box.gateway_is(os.getpid())
    box.ticks("chat")
    polled = len(box.events("get_inbox"))
    box.send("new")
    (box.root / "floor-free").touch()
    box.wait(lambda: box.turns(), "the held-back turn")
    box.ticks("chat")
    assert box.turns() == ["held"]
    assert len(box.events("get_inbox")) == polled
    assert len(box.logs("no longer reading the inbox")) == 1
    assert box.dead_letters() == [] and box.records("held") == []
    assert chat.poll() is None


@pytest.mark.skipif(
    subprocess.run(
        [sys.executable, "-c", "import gateway.status"], capture_output=True, check=False
    ).returncode != 0,
    reason="gateway.status not importable: this asks the real one",
)
def test_the_real_gateway_status_answers_and_keeps_its_files(box):
    """The stubs above are only worth something if the real call has this shape."""
    stale = box.home / ".hermes" / "gateway.pid"
    dead = subprocess.Popen([sys.executable, "-c", ""])
    dead.wait(timeout=LIMIT_S)
    stale.write_text(json.dumps({"pid": dead.pid, "kind": "hermes-gateway", "argv": []}))
    box.send("m1")
    box.start("p", gateway="real")
    box.wait(
        lambda: box.logs("NOT reading the inbox") or box.events("get_inbox"), "a decision"
    )
    assert box.events("get_inbox") == []
    assert box.logs("cannot ask this Hermes") == []
    assert stale.exists(), "cleanup_stale=False: Hermes' files are not ours to remove"
    # A holder of the real lock that Hermes does not recognise as a gateway.
    holder = subprocess.Popen(
        [sys.executable, "-c", "import sys, gateway.status as s\n"
         "import time\n"
         # Another process that only looks takes this lock for an instant.
         f"end = time.monotonic() + {LIMIT_S}\n"
         "while not (got := s.acquire_gateway_runtime_lock()) and time.monotonic() < end:\n"
         "    time.sleep(0.01)\n"
         "print(got, flush=True)\nsys.stdin.read()"],
        env={**os.environ, "HOME": str(box.home), "HERMES_HOME": str(box.home / ".hermes")},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    box.children.append(holder)
    assert holder.stdout.readline().strip() == "True"
    box.start("chat", gateway="real", env={"HERMES_INTERACTIVE": "1"}, app=True)
    box.wait(
        lambda: box.logs("NOT reading the inbox", "chat") or box.events("get_inbox", "chat"),
        "a decision beside the lock",
    )
    assert box.events("get_inbox") == []


def test_a_gateway_that_hermes_does_not_recognise_by_its_command_line_polls(box):
    (box.root / "floor-free").touch()
    box.send("m1")
    box.start("legacy", owns_lock=True)
    box.wait(lambda: box.turns(), "the turn")
    beside = box.start("beside")
    box.ticks("beside", 12)
    assert box.events("get_inbox", "beside") == [] and beside.poll() is None
    assert box.logs("NOT reading the inbox", "legacy") == []


def test_a_held_gateway_lock_without_a_pid_keeps_an_interactive_session_away(box):
    """The gateway of the test above, or one in another container: Hermes knows
    that its lock is held and cannot say by which process."""
    (box.root / "gateway.locked").touch()
    (box.root / "floor-free").touch()
    box.send("m1")
    box.start("chat", env={"HERMES_INTERACTIVE": "1"}, app=True)
    box.ticks("chat")
    assert box.events("get_inbox") == []
    warnings = box.logs("NOT reading the inbox", "chat")
    assert [e["level"] for e in warnings] == ["WARNING"]
    (box.root / "gateway.locked").unlink()
    box.wait(lambda: box.turns(), "the turn once the lock is free")
    assert box.turns() == ["m1"]


# --- Change 2: what outlives the process -------------------------------------


@pytest.mark.parametrize("how", ["stop", "return", "os._exit", "SIGKILL"])
def test_a_stash_becomes_one_dead_letter_each_however_its_process_ends(box, how):
    holder = box.holder("first", "m1", "m2")
    box.end(holder, "first", how)
    (box.root / "floor-free").touch()
    second = box.start("second")
    box.gateway_is(second.pid)
    box.polls("second")
    assert box.dead_ids() == ["m1", "m2"]
    assert box.turns() == []
    assert box.records("m1") == []
    letter = box.dead_letters()[0]
    assert sorted(letter) == ["key_id", "kind", "message", "reason", "rejected_at"]
    assert letter["kind"] == "deferred"
    assert letter["reason"] == ("deferred_loop_stopped" if how == "stop" else "deferred_process_ended")
    assert letter["message"]["sender_agent_id"] == "peer"
    assert letter["message"]["body"] == {"text": f"body-of-{letter['message']['message_id']}."}
    lines = [e for e in box.logs("m1", level="WARNING")]
    assert len(lines) == 1 and "m2" in lines[0]["text"]
    assert "body-of" not in "".join(e["text"] for e in box.events("log"))


def test_a_message_acked_but_not_yet_stashed_is_recorded_too(box):
    """Between the ack and the stash the plugin asks the relay for the floor."""
    (box.root / "floor-hangs").touch()
    first = box.start("first")
    box.gateway_is(first.pid)
    box.send("m1")
    box.wait(lambda: box.events("ack") and box.events("floor"), "the ack")
    assert [e["recorded"] for e in box.events("ack-asked")] == [["m1"]], "recorded before the ack"
    box.end(first, "first", "SIGKILL")
    (box.root / "floor-hangs").unlink()
    second = box.start("second")
    box.gateway_is(second.pid)
    box.polls("second")
    assert box.dead_ids() == ["m1"]
    assert box.turns() == []


def test_two_processes_that_recover_one_file_write_one_record_per_message(box):
    holder = box.holder("first", "m1", "m2")
    box.end(holder, "first", "SIGKILL")
    (box.root / "gateway.pid").unlink()
    racers = ["a", "b"]
    for name in racers:
        box.start(name, gateway="missing", list_barrier=racers)
    for name in racers:
        box.polls(name)
    assert box.dead_ids() == ["m1", "m2"]
    assert len(box.logs("m1", level="WARNING")) == 1
    assert box.records("m1") == []


def test_a_stash_that_got_its_turn_leaves_no_file_and_no_dead_letter(box):
    holder = box.holder("first", "m1", long_turn=True)
    held = box.records("m1")
    assert len(held) == 1, "a held-back message is on disk while its process lives"
    assert stat.S_IMODE(held[0].stat().st_mode) == 0o600
    (box.root / "floor-free").touch()
    box.wait(lambda: box.turns(), "the turn")
    # The turn runs (and outlives this process), so nothing is owed any more.
    assert box.records("m1") == []
    box.end(holder, "first", "SIGKILL")
    second = box.start("second")
    box.gateway_is(second.pid)
    box.polls("second")
    assert box.turns() == ["m1"]
    assert box.dead_letters() == []


def test_a_covering_turn_takes_the_stash_off_the_disk_while_it_runs(box):
    """An operator message in the same conversation bypasses the floor and
    carries the stash; that stash leaves memory only after the turn."""
    holder = box.holder("first", "m1", long_turn=True)
    assert len(box.records("m1")) == 1
    message = json.loads((box.root / "inbox" / "m1").read_text())
    message.update(message_id="op", sender_kind="operator", sender_agent_id="op",
                   body={"text": "body-of-op."})
    tmp = box.root / "tmp" / "op"
    tmp.write_text(json.dumps(message))
    tmp.rename(box.root / "inbox" / "op")
    box.wait(lambda: box.turns(), "the covering turn")
    assert sorted(box.turns()) == ["m1", "op"]
    assert box.records("m1") == [] and box.records("op") == []
    box.end(holder, "first", "SIGKILL")


def test_a_reused_pid_is_not_the_owner_and_a_live_owner_is_left_alone(box):
    holder = box.holder("first", "m1")
    held = box.records("m1")
    assert len(held) == 1, "a held-back message is on disk while its process lives"
    # A second poller beside the living owner: hands off.
    box.start("beside", gateway="missing")
    box.polls("beside")
    assert box.dead_letters() == [] and box.records("m1") == held
    box.end(holder, "first", "SIGKILL")
    # The same start time under a pid that now belongs to another live process.
    assert str(holder.pid) in held[0].name
    held[0].rename(held[0].with_name(held[0].name.replace(str(holder.pid), str(os.getpid()), 1)))
    box.start("after", gateway="missing")
    box.polls("after")
    assert box.dead_ids() == ["m1"]


def test_a_stash_made_while_stop_runs_is_recorded_by_stop(box):
    (box.root / "floor-hangs").touch()
    first = box.start("first")
    box.gateway_is(first.pid)
    box.send("m1")
    box.wait(lambda: box.events("floor"), "the tick to ask for the floor")
    (box.root / "tell-first").write_text("stop")
    box.wait(lambda: box.events("stop-runs"), "stop() to wait for the loop")
    (box.root / "floor-answers").touch()  # busy: the tick stashes now
    first.wait(timeout=LIMIT_S)
    assert box.dead_ids() == ["m1"]
    assert box.turns() == []
    assert box.records("m1") == []


def test_a_turn_that_never_starts_leaves_a_dead_letter(box):
    (box.root / "floor-free").touch()
    first = box.start("first", spawn_fails=True)
    box.gateway_is(first.pid)
    box.send("m1")
    box.wait(lambda: box.logs("turn trigger failed"), "the spawn to fail")
    box.polls("first", 2)
    assert box.dead_ids() == ["m1"]
    assert box.records("m1") == []


def test_a_failed_turn_keeps_its_record_when_a_deferred_turn_starts_in_the_same_tick(box):
    box.holder("first", "held", fails_for="fresh")
    # An operator message skips the busy floor, so its turn is tried at once.
    message = json.loads((box.root / "inbox" / "held").read_text())
    message.update(message_id="fresh", conversation_id="other", sender_kind="operator",
                   sender_agent_id="op", body={"text": "body-of-fresh."})
    (box.root / "tmp" / "fresh").write_text(json.dumps(message))
    (box.root / "tmp" / "fresh").rename(box.root / "inbox" / "fresh")
    box.wait(lambda: box.turns(), "the held turn")
    box.polls("first", 2)
    assert box.turns() == ["held"]
    assert box.dead_ids() == ["fresh"]


def test_an_owner_whose_pid_means_nothing_here_is_judged_by_its_lock(box):
    """Two containers on one home: the other one's pid is not visible, or is
    somebody else. Its file name is changed to say so; its lock is the real one."""
    holder = box.holder("first", "m1")
    held = box.records("m1")
    assert len(held) == 1, "a held-back message is on disk while its process lives"
    boot, _namespace, ticks = held[0].name.split("-")[2].split(".")
    foreign = held[0].with_name(f"deferred-999999999-{boot}.1.{ticks}-0123abcd.json")
    held[0].rename(foreign)
    box.start("beside", gateway="missing")
    box.polls("beside")
    assert box.dead_letters() == [] and foreign.exists()
    box.end(holder, "first", "SIGKILL")
    box.start("after", gateway="missing")
    box.polls("after")
    assert box.dead_ids() == ["m1"] and not foreign.exists()


def test_a_dead_letter_that_failed_is_written_when_the_disk_recovers(box):
    blocker = box.state / "dead-letter.jsonl"
    blocker.mkdir(parents=True)
    box.holder("first", "m1", spawn_fails=True)
    (box.root / "floor-free").touch()
    box.wait(lambda: box.logs("dead-letter write failed"), "the failed write")
    box.polls("first", 8)
    held = box.records("m1")
    assert len(held) == 1, "the only copy left stays on disk"
    # One from the turn that failed, one from the retry; not one per tick.
    assert len(box.logs("dead-letter write failed")) == 2
    blocker.rmdir()
    box.polls("first")
    assert box.dead_ids() == ["m1"]
    assert box.records("m1") == []


def test_the_next_record_does_not_join_a_torn_line(box):
    box.state.mkdir(parents=True)
    torn = box.state / "dead-letter.jsonl"
    torn.write_text('{"rejected_at": "2026')
    holder = box.holder("first", "m1")
    box.end(holder, "first", "stop")
    lines = torn.read_text().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["message"]["message_id"] == "m1"


def test_a_record_that_cannot_be_written_warns_and_the_tick_goes_on(box):
    box.state.write_text("a file where the directory should be")
    box.holder("first", "m1")
    warnings = box.logs("could not update the record", level="WARNING")
    assert len(warnings) == 1
    (box.root / "floor-free").touch()
    box.wait(lambda: box.turns(), "the turn")
    assert box.turns() == ["m1"]


def test_a_damaged_record_is_kept_aside_with_a_warning(box):
    holder = box.holder("first", "m1")
    held = box.records("m1")
    assert len(held) == 1, "a held-back message is on disk while its process lives"
    box.end(holder, "first", "SIGKILL")
    held[0].write_text(held[0].read_text()[:-20])
    second = box.start("second")
    box.gateway_is(second.pid)
    box.polls("second")
    assert len(box.logs("cannot be read", level="WARNING")) == 1
    assert [p.name.startswith("unreadable-") for p in box.records("m1")] == [True]
    assert box.dead_letters() == []


# --- ekho_inbox in a process that does not poll -------------------------------


def test_ekho_inbox_says_why_it_is_empty_where_nothing_polls(monkeypatch):
    from ekho_hermes import autoreply, plugin

    monkeypatch.setenv("EKHO_RELAY_URL", "http://relay.invalid")
    monkeypatch.setattr(plugin, "ensure_connected", lambda config: types.SimpleNamespace(client=None))
    autoreply.reset_cache()

    def inbox():
        result = json.loads(plugin._handle_ekho_inbox({}))
        assert "error" not in result and result["count"] == 0
        return result.get("note")

    monkeypatch.setenv("EKHO_AUTOREPLY_DISABLE", "1")
    assert "does not read the Ekho inbox" in (inbox() or "")
    monkeypatch.delenv("EKHO_AUTOREPLY_DISABLE")
    from ekho_hermes import poll_owner

    assert "has not read" in inbox(), "before the first tick"
    owner = poll_owner.PollOwner(env={})
    monkeypatch.setattr(poll_owner, "_gateway_pid", lambda: os.getppid())
    owner.check()
    assert "gateway" in inbox()
    monkeypatch.setattr(poll_owner, "_gateway_pid", os.getpid)
    owner.check()
    assert inbox() is None


def test_ekho_inbox_says_that_its_list_is_old_after_a_gateway_took_over(monkeypatch):
    from ekho import InboxMessage, InboxResponse
    from ekho_hermes import autoreply, plugin, poll_owner

    monkeypatch.setenv("EKHO_RELAY_URL", "http://relay.invalid")
    monkeypatch.setattr(plugin, "ensure_connected", lambda config: types.SimpleNamespace(client=None))
    autoreply.reset_cache()
    owner = poll_owner.PollOwner(env={})
    owner.check()  # conftest: this process is the gateway
    message = InboxMessage.from_dict({
        "message_id": "m1", "conversation_id": "c1", "correlation_id": "x",
        "sender_agent_id": "peer", "sender_kind": "agent", "message_type": "direct",
        "priority": "normal", "body": {"text": "hello"}, "metadata": {},
        "created_at": "2026-12-28T07:00:00.000Z", "deadline_at": "2027-12-28T07:00:00.000Z",
    })
    autoreply.record_batch(
        InboxResponse(messages=[message], controls=[], operator_trusted=True), 0
    )
    try:
        result = json.loads(plugin._handle_ekho_inbox({}))
        assert result["count"] == 1 and "note" not in result
        monkeypatch.setattr(poll_owner, "_gateway_pid", os.getppid)
        owner.check()
        result = json.loads(plugin._handle_ekho_inbox({}))
        assert result["count"] == 1 and "newer messages are not in it" in result["note"]
    finally:
        autoreply.reset_cache()
