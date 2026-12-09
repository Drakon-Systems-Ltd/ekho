"""Tests for the room-aware plugin handlers (ekho_open_room + ekho_send room).

These exercise the handler glue in ``ekho_hermes.plugin`` with a fake relay
connection, so the room-create call and the room-targeted send are verified
without a live relay. Pure wire shaping lives in ``test_messages.py``.
"""

import json

import pytest

from ekho_hermes import plugin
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


def test_send_direct_reply_under_any_conversation_id_is_not_refused_locally(relay_env, monkeypatch):
    # #243: the relay classifies the conversation, not the plugin.
    conn = _FakeConn()
    monkeypatch.setattr(plugin, "ensure_connected", lambda config: conn)
    out = json.loads(
        plugin._handle_ekho_send(
            {"recipient_agent_id": "agent_b", "conversation_id": "room_looks_like_one", "message": "hi"}
        )
    )
    assert out["sent"] is True
    assert conn.client.sent["recipient"] == {"kind": "agent", "id": "agent_b"}
    assert conn.client.sent["conversation_id"] == "room_looks_like_one"


def test_send_direct_message_unchanged(relay_env, monkeypatch):
    conn = _FakeConn()
    monkeypatch.setattr(plugin, "ensure_connected", lambda config: conn)
    out = json.loads(
        plugin._handle_ekho_send(
            {"recipient_agent_id": "agent_b", "conversation_id": "conv_dm", "message": "hi"}
        )
    )
    assert out["sent"] is True
    assert conn.client.sent["recipient"] == {"kind": "agent", "id": "agent_b"}
    assert conn.client.sent["conversation_id"] == "conv_dm"


class _RelayError(RuntimeError):
    """Same shape as ekho.client.EkhoRequestError: status_code and body."""

    def __init__(self, status_code, body):
        super().__init__(f"Ekho request failed for /v1/messages: {status_code} {body}")
        self.status_code = status_code
        self.body = body


# The relay's exact mismatch text (relay db.ts), for conversation conv_r.
_MISMATCH = (
    'recipient/conversation mismatch: conversation conv_r is a room \u2014 '
    'a "agent" recipient must use recipient.kind "group" (id = the room id) to post into it'
)


def _send_failing(monkeypatch, exc, conversation_id="conv_r"):
    conn = _FakeConn()
    calls = []

    def failing_send(payload):
        calls.append(payload)
        raise exc

    conn.client.send_message = failing_send
    monkeypatch.setattr(plugin, "ensure_connected", lambda config: conn)
    out = json.loads(
        plugin._handle_ekho_send(
            {"recipient_agent_id": "agent_b", "conversation_id": conversation_id, "message": "hi"}
        )
    )
    return out, calls


def test_send_rewrites_relay_room_mismatch_and_does_not_resend(relay_env, monkeypatch):
    out, calls = _send_failing(
        monkeypatch, _RelayError(400, json.dumps({"error": _MISMATCH}))
    )
    assert 'resend with room_id="conv_r"' in out["error"]
    assert "a direct message cannot be sent into it" in out["error"]
    assert "If you are a member" in out["error"]
    assert "The message was not delivered." in out["error"]
    assert "Nothing was sent" not in out["error"]
    assert len(calls) == 1  # never widened to the room automatically
    assert calls[0]["recipient"] == {"kind": "agent", "id": "agent_b"}


def test_send_does_not_rewrite_extension_denial_that_quotes_the_phrase(relay_env, monkeypatch):
    body = json.dumps({"error": "denied by extension: recipient/conversation mismatch in policy"})
    out, calls = _send_failing(monkeypatch, _RelayError(403, body))
    assert "resend with room_id" not in out["error"]
    assert "denied by extension" in out["error"]
    assert len(calls) == 1


def test_send_does_not_rewrite_mismatch_for_a_different_conversation(relay_env, monkeypatch):
    other = _MISMATCH.replace("conv_r", "conv_other")
    out, _ = _send_failing(monkeypatch, _RelayError(400, json.dumps({"error": other})))
    assert "resend with room_id" not in out["error"]


def test_send_passes_other_relay_errors_through(relay_env, monkeypatch):
    conn = _FakeConn()

    def failing_send(payload):
        raise RuntimeError("400 recipient not found")

    conn.client.send_message = failing_send
    monkeypatch.setattr(plugin, "ensure_connected", lambda config: conn)
    out = json.loads(
        plugin._handle_ekho_send(
            {"recipient_agent_id": "agent_b", "conversation_id": "conv_dm", "message": "hi"}
        )
    )
    assert "recipient not found" in out["error"]
    assert "resend with room_id" not in out["error"]


def test_send_requires_a_target(relay_env, monkeypatch):
    monkeypatch.setattr(plugin, "ensure_connected", lambda config: _FakeConn())
    out = json.loads(plugin._handle_ekho_send({"message": "to nobody"}))
    assert "error" in out
