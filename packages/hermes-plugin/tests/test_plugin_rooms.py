"""Tests for the room-aware plugin handlers (ekho_open_room + ekho_send room).

These exercise the handler glue in ``ekho_hermes.plugin`` with a fake relay
connection, so the room-create call and the room-targeted send are verified
without a live relay. Pure wire shaping lives in ``test_messages.py``.
"""

import json
import re

import pytest

from ekho import InboxMessage
from ekho_hermes import autoreply, plugin
from ekho_hermes.config import EkhoConfig


class _FakeClient:
    def __init__(self):
        self.sent = None
        self.created = None

    def create_room(self, name, members):
        self.created = {"name": name, "members": list(members)}

        class _Room:
            id = "room_new"

        room = _Room()
        room.name = name
        room.members = ["self"] + list(members)
        return room

    def send_message(self, payload):
        self.sent = payload

        class _Result:
            message_id = "m_room"

        return _Result()


class _FakeConn:
    def __init__(self):
        self.client = _FakeClient()
        self.config_dir = None  # skips signing (graceful)

        class _Creds:
            agent_id = "self"

        self.credentials = _Creds()


@pytest.fixture()
def relay_env(monkeypatch):
    monkeypatch.setenv("EKHO_RELAY_URL", "http://relay.example")
    # Avoid any real upload/sign work.
    monkeypatch.setattr(plugin, "upload_paths", lambda client, paths: [])


def test_open_room_creates_and_returns_room(relay_env, monkeypatch):
    conn = _FakeConn()
    monkeypatch.setattr(plugin, "ensure_connected", lambda config: conn)

    out = json.loads(
        plugin._handle_ekho_open_room(
            {"topic": "Migration rollout", "member_agent_ids": ["agent_b"]}
        )
    )
    assert out["opened"] is True
    assert out["room_id"] == "room_new"
    assert out["name"] == "Migration rollout"
    assert "self" in out["members"] and "agent_b" in out["members"]
    assert 'room_id="room_new"' in out["next"]
    # The creating agent does NOT list itself; the relay auto-adds it.
    assert conn.client.created == {"name": "Migration rollout", "members": ["agent_b"]}


def test_open_room_requires_topic(relay_env, monkeypatch):
    monkeypatch.setattr(plugin, "ensure_connected", lambda config: _FakeConn())
    out = json.loads(plugin._handle_ekho_open_room({"topic": "  "}))
    assert "error" in out


def test_send_with_room_id_targets_group(relay_env, monkeypatch):
    conn = _FakeConn()
    monkeypatch.setattr(plugin, "ensure_connected", lambda config: conn)

    out = json.loads(
        plugin._handle_ekho_send({"room_id": "room_new", "message": "into the room"})
    )
    assert out["sent"] is True
    assert out["room_id"] == "room_new"
    # The wire payload targets the room as a group recipient, threaded under it.
    assert conn.client.sent["recipient"] == {"kind": "group", "id": "room_new"}
    assert conn.client.sent["conversation_id"] == "room_new"


def test_send_requires_a_target(relay_env, monkeypatch):
    monkeypatch.setattr(plugin, "ensure_connected", lambda config: _FakeConn())
    out = json.loads(plugin._handle_ekho_send({"message": "to nobody"}))
    assert "error" in out


REFS_ENV = "EKHO_AUTOREPLY_THREAD_REFS"


@pytest.fixture()
def wire(relay_env, monkeypatch):
    conn = _FakeConn()
    conn.uploads = []
    monkeypatch.setattr(plugin, "ensure_connected", lambda config: conn)
    monkeypatch.setattr(plugin, "upload_paths", lambda client, p: conn.uploads.append(p) or [])
    monkeypatch.delenv(REFS_ENV, raising=False)
    return conn


def _spawned_turn(conv, room=False):
    message = InboxMessage.from_dict({
        "message_id": "m1", "conversation_id": conv, "sender_agent_id": "agent_b",
        "sender_kind": "agent", "message_type": "direct", "body": {"text": "hi"},
        "correlation_id": "x1", "priority": "normal", "metadata": {},
        "created_at": "2026-06-05T00:00:00.000Z", "deadline_at": "2026-06-05T01:00:00.000Z",
    })
    calls = []
    autoreply.trigger_turn(
        [message], False, rooms=[{"id": conv, "name": "Ops"}] if room else [],
        spawn=lambda cmd, env: calls.append((cmd[-1], env)),
    )
    (prompt, env), = calls
    line = next(ln for ln in prompt.split("\n") if ln.startswith("• From"))
    names = r"(room_id|recipient_agent_id|conversation_id)"
    return dict(re.findall(names + '="([^"]*)"', line)), env


def _send(args):
    return json.loads(plugin._handle_ekho_send({**args, "message": "reply"}))


@pytest.mark.parametrize("via", ["store", "env"])
@pytest.mark.parametrize("room", [False, True])
@pytest.mark.parametrize("conv", ["ops handoff", 'q"\nuote é', "ekho-thread-" + "b" * 16])
def test_free_form_id_round_trips_to_the_wire(wire, monkeypatch, conv, room, via):
    args, env = _spawned_turn(conv, room)
    ref = args["room_id" if room else "conversation_id"]
    assert ref != conv and json.loads(env[REFS_ENV]) == {ref: conv}
    if via == "env":  # the tool running in the spawned child: no store, only env
        monkeypatch.setattr(autoreply, "_thread_ref_store", autoreply.OrderedDict())
        monkeypatch.setenv(REFS_ENV, env[REFS_ENV])
    out = _send(args)
    assert wire.client.sent["conversation_id"] == conv
    if room:
        assert wire.client.sent["recipient"] == {"kind": "group", "id": conv}
        assert out["room_id"] == out["recipient"] == ref
    assert out["conversation_id"] == ref and conv not in out.values()


@pytest.mark.parametrize("env", ["", "{bad", "[]", '{"ekho-thread-%s": 7}' % ("c" * 16)])
@pytest.mark.parametrize("field", ["conversation_id", "room_id"])
@pytest.mark.parametrize("ref", ["ekho-thread-" + "c" * 16, " ekho-thread-cc"])
def test_unknown_reference_errors_before_upload_or_send(wire, monkeypatch, field, env, ref):
    monkeypatch.setenv(REFS_ENV, env)
    out = _send({"recipient_agent_id": "agent_b", field: ref, "attachment_paths": ["a.txt"]})
    assert "unknown thread reference" in out["error"]
    assert wire.uploads == [] and wire.client.sent is None


def test_plain_id_passes_through_and_stale_env_is_replaced(wire, monkeypatch):
    monkeypatch.setenv(REFS_ENV, '{"ekho-thread-%s": "old"}' % ("d" * 16))
    args, env = _spawned_turn("conv_7")
    assert env[REFS_ENV] == "{}"
    assert _send(args)["conversation_id"] == wire.client.sent["conversation_id"] == "conv_7"
