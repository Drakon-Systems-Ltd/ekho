"""Agent-side verification wiring: pin sync (endorsement-chained, plus the
one-shot TOFU bootstrap), per-message verdicts, and the execution-authority
gate."""

import hashlib
import logging
import re
from datetime import datetime, timezone
from types import SimpleNamespace

from ekho import identity
from ekho.types import InboxMessage, InboxResponse, OperatorKeyEntry
from ekho_hermes.autoreply import AutoReplyState, process_inbox_once
from ekho_hermes.credentials import EkhoIdentity
from ekho import verify_canonical
from ekho_hermes.verification import (
    ADVISORY_REVOCATION_WARNING_MAX_SCOPES,
    ADVISORY_REVOCATION_WARNING_SUMMARY_EVERY,
    build_signed_send_fields,
    should_autowake,
    sync_pinned_operator_keys,
    verify_batch,
)

FLEET = "flt_v"
OP1_SEED, OP2_SEED = bytes(range(1, 33)), bytes(range(2, 34))
ROGUE_SEED = bytes([9]) * 32
OP1_PUB = identity.public_key_b64url_from_seed(OP1_SEED)
OP2_PUB = identity.public_key_b64url_from_seed(OP2_SEED)
OP1_KID = identity.key_id(OP1_PUB)
OP2_KID = identity.key_id(OP2_PUB)
REVOKED_AT = "2026-08-16T00:00:00Z"


def rev_sig(seed, kid, at=REVOKED_AT, fleet=FLEET):
    """A signed revocation of ``kid``, issued by ``seed``."""
    return identity.sign_canonical(identity.revocation_payload(fleet, kid, at), seed)


UNREV = dict(
    unrevoke_revoked_at=REVOKED_AT,
    unrevoke_issued_at="2026-08-16T00:00:01Z",
    unrevoke_nonce="n1",
)


def unrev_sig(seed, kid, fleet=FLEET):
    """A signed un-revoke of ``kid``, issued by ``seed``."""
    return identity.sign_canonical(
        identity.unrevoke_payload(
            fleet,
            kid,
            UNREV["unrevoke_revoked_at"],
            UNREV["unrevoke_issued_at"],
            UNREV["unrevoke_nonce"],
        ),
        seed,
    )


def unrev_bound_to(seed, kid, bound_revoked_at, fleet=FLEET):
    """A signed un-revoke of ``kid`` BOUND to a specific tombstone timestamp (#52)."""
    bind = dict(
        unrevoke_revoked_at=bound_revoked_at,
        unrevoke_issued_at="2026-08-16T00:00:01Z",
        unrevoke_nonce="n1",
    )
    return dict(
        bind,
        unrevoke_sig=identity.sign_canonical(
            identity.unrevoke_payload(
                fleet,
                kid,
                bind["unrevoke_revoked_at"],
                bind["unrevoke_issued_at"],
                bind["unrevoke_nonce"],
            ),
            seed,
        ),
    )


class CaptureLog:
    """Stand-in for a logging.Logger that keeps what the sync said."""

    def __init__(self):
        self.notes = []

    def warning(self, msg, *args):
        self.notes.append(str(msg) % args if args else str(msg))

    def info(self, msg, *args):
        self.notes.append(str(msg) % args if args else str(msg))

    def text(self):
        return "\n".join(self.notes)


QUIET = CaptureLog()


# --- pin sync ---
# #5: a never-pinned identity TOFUs the relay's key set exactly once —
# "never adopt" left verification dormant on every unconfigured agent.
def test_tofu_adopts_first_key_set_for_never_pinned_identity_and_latches():
    ident = EkhoIdentity(seed_hex="00" * 32)  # no pinned keys
    served = [OperatorKeyEntry(key_id=OP1_KID, public_key=OP1_PUB)]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET) is True
    assert ident.pinned_operator_keys[OP1_KID] == OP1_PUB
    assert ident.tofu_at

    # Once latched, an emptied pin set can never be re-seeded by the relay.
    ident.pinned_operator_keys = {}
    served2 = [OperatorKeyEntry(key_id=OP2_KID, public_key=OP2_PUB)]
    assert sync_pinned_operator_keys(ident, served2, fleet_id=FLEET) is False
    assert ident.pinned_operator_keys == {}


def test_tofu_skips_revoked_keys_and_empty_roster_does_not_burn_the_latch():
    ident = EkhoIdentity(seed_hex="00" * 32)
    assert sync_pinned_operator_keys(ident, [], fleet_id=FLEET, log=QUIET) is False
    assert ident.tofu_at is None  # nothing adopted — next contact may still TOFU
    served = [OperatorKeyEntry(key_id=OP1_KID, public_key=OP1_PUB, revoked=True)]
    # #27: an unsigned revoked flag is advisory — nothing is written, so this is
    # a no-op poll. It still blocks adoption, so the latch stays unburned.
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET) is False
    assert ident.tofu_at is None
    assert ident.pinned_operator_keys == {}
    assert ident.revoked_operator_keys == {}


def test_pre_pinned_identity_never_tofus_unendorsed_keys_still_refused():
    ident = EkhoIdentity(seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB})
    served = [OperatorKeyEntry(key_id=OP2_KID, public_key=OP2_PUB)]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET) is False
    assert OP2_KID not in ident.pinned_operator_keys
    assert ident.tofu_at is None


def test_sync_adds_a_key_endorsed_by_a_pinned_key():
    ident = EkhoIdentity(seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB})
    esig = identity.sign_canonical(identity.endorsement_payload(FLEET, OP2_KID, OP2_PUB), OP1_SEED)
    served = [
        OperatorKeyEntry(key_id=OP1_KID, public_key=OP1_PUB),
        OperatorKeyEntry(key_id=OP2_KID, public_key=OP2_PUB, endorsed_by_key_id=OP1_KID, endorsement_sig=esig),
    ]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET) is True
    assert ident.pinned_operator_keys[OP2_KID] == OP2_PUB


def test_sync_rejects_an_unendorsed_new_key():
    ident = EkhoIdentity(seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB})
    served = [OperatorKeyEntry(key_id=OP2_KID, public_key=OP2_PUB)]  # no endorsement
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET) is False
    assert OP2_KID not in ident.pinned_operator_keys


def test_tombstoned_key_is_never_re_adopted_by_tofu():
    ident = EkhoIdentity(
        seed_hex="00" * 32,
        revoked_operator_keys={OP1_KID: "2026-08-10T00:00:00Z"},
    )
    served = [OperatorKeyEntry(key_id=OP1_KID, public_key=OP1_PUB)]  # relay no longer flags it
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET) is False
    assert OP1_KID not in ident.pinned_operator_keys
    assert ident.tofu_at is None


def test_tombstoned_key_is_never_re_adopted_by_endorsement_chaining():
    ident = EkhoIdentity(
        seed_hex="00" * 32,
        pinned_operator_keys={OP1_KID: OP1_PUB},
        revoked_operator_keys={OP2_KID: "2026-08-10T00:00:00Z"},
    )
    esig = identity.sign_canonical(identity.endorsement_payload(FLEET, OP2_KID, OP2_PUB), OP1_SEED)
    served = [
        OperatorKeyEntry(key_id=OP2_KID, public_key=OP2_PUB, endorsed_by_key_id=OP1_KID, endorsement_sig=esig),
    ]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET) is False
    assert OP2_KID not in ident.pinned_operator_keys


# --- #27: unsigned `revoked` is ADVISORY ---
# The relay is the transport, not the trust root. Before this, a relay that said
# revoked=True got a permanent tombstone AND the pin deleted with no proof asked
# for — one poll from a compromised relay wiped a fleet's trust root.
UNSIGNED = OperatorKeyEntry(key_id=OP1_KID, public_key=OP1_PUB, revoked=True)


def test_unsigned_revoked_does_not_unpin():
    ident = EkhoIdentity(seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB})
    assert sync_pinned_operator_keys(ident, [UNSIGNED], fleet_id=FLEET, log=QUIET) is False
    assert ident.pinned_operator_keys[OP1_KID] == OP1_PUB


def test_unsigned_revoked_does_not_write_a_tombstone():
    ident = EkhoIdentity(seed_hex="00" * 32, pinned_operator_keys={OP2_KID: OP2_PUB})
    assert sync_pinned_operator_keys(ident, [UNSIGNED], fleet_id=FLEET, log=QUIET) is False
    assert ident.revoked_operator_keys == {}
    # and it is still a no-op on the next poll — nothing accumulates
    assert sync_pinned_operator_keys(ident, [UNSIGNED], fleet_id=FLEET, log=QUIET) is False


def test_unsigned_revoked_still_blocks_tofu_adoption():
    ident = EkhoIdentity(seed_hex="00" * 32)
    served = [UNSIGNED, OperatorKeyEntry(key_id=OP2_KID, public_key=OP2_PUB)]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET) is True
    assert OP1_KID not in ident.pinned_operator_keys
    assert ident.pinned_operator_keys[OP2_KID] == OP2_PUB


def test_unsigned_revoked_still_blocks_chain_adoption():
    ident = EkhoIdentity(seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB})
    esig = identity.sign_canonical(identity.endorsement_payload(FLEET, OP2_KID, OP2_PUB), OP1_SEED)
    served = [
        OperatorKeyEntry(
            key_id=OP2_KID,
            public_key=OP2_PUB,
            revoked=True,
            endorsed_by_key_id=OP1_KID,
            endorsement_sig=esig,
        )
    ]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET) is False
    assert OP2_KID not in ident.pinned_operator_keys


def test_unsigned_revoked_blocks_adoption_even_if_also_served_unflagged():
    # Split the claim across two entries and a naive per-entry check adopts it.
    ident = EkhoIdentity(seed_hex="00" * 32)
    served = [UNSIGNED, OperatorKeyEntry(key_id=OP1_KID, public_key=OP1_PUB)]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET) is False
    assert OP1_KID not in ident.pinned_operator_keys


def test_unsigned_revoked_is_never_silent():
    ident = EkhoIdentity(seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB})
    log = CaptureLog()
    sync_pinned_operator_keys(ident, [UNSIGNED], fleet_id=FLEET, log=log)
    assert OP1_KID in log.text()
    assert "without a valid revocation signature" in log.text()


def test_revocation_signature_that_does_not_verify_is_treated_as_unsigned():
    ident = EkhoIdentity(seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB})
    # Signed by a key nobody pinned — the classic rogue-relay forgery.
    served = [
        OperatorKeyEntry(
            key_id=OP1_KID,
            public_key=OP1_PUB,
            revoked=True,
            revoked_at=REVOKED_AT,
            revocation_sig=rev_sig(ROGUE_SEED, OP1_KID),
        )
    ]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET) is False
    assert ident.pinned_operator_keys[OP1_KID] == OP1_PUB
    assert ident.revoked_operator_keys == {}


def test_revocation_signature_is_bound_to_fleet_and_time():
    ident = EkhoIdentity(
        seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB, OP2_KID: OP2_PUB}
    )
    wrong_fleet = [
        OperatorKeyEntry(
            key_id=OP1_KID,
            public_key=OP1_PUB,
            revoked=True,
            revoked_at=REVOKED_AT,
            revocation_sig=rev_sig(OP2_SEED, OP1_KID, fleet="flt_other"),
        )
    ]
    assert sync_pinned_operator_keys(ident, wrong_fleet, fleet_id=FLEET, log=QUIET) is False
    # Right key and fleet, but the relay restated WHEN it happened.
    restated = [
        OperatorKeyEntry(
            key_id=OP1_KID,
            public_key=OP1_PUB,
            revoked=True,
            revoked_at="2020-01-01T00:00:00Z",
            revocation_sig=rev_sig(OP2_SEED, OP1_KID),
        )
    ]
    assert sync_pinned_operator_keys(ident, restated, fleet_id=FLEET, log=QUIET) is False
    assert ident.pinned_operator_keys[OP1_KID] == OP1_PUB


# --- #74: the advisory warning is aggregated and throttled (port of #66) ---
# The claim is still ADVISORY and still blocks new adoption; only the LOG VOLUME
# changed. One unsigned-revoked key used to cost a WARNING line every ~5s poll
# forever, which is how a fleet ended up with thousands of lines an hour.
ADV1 = OperatorKeyEntry(key_id="test-key-1", public_key=OP1_PUB, revoked=True)
ADV2 = OperatorKeyEntry(key_id="test-key-2", public_key=OP1_PUB, revoked=True)
ADV3 = OperatorKeyEntry(key_id="test-key-3", public_key=OP1_PUB, revoked=True)
THREE_ADVISORY = [ADV1, ADV2, ADV3]


def _pinned_pair(seed="00"):
    return EkhoIdentity(
        seed_hex=seed * 32, pinned_operator_keys={OP1_KID: OP1_PUB, OP2_KID: OP2_PUB}
    )


def test_advisory_set_warns_once_per_poll_not_once_per_key():
    ident = _pinned_pair()
    log = CaptureLog()
    assert sync_pinned_operator_keys(ident, THREE_ADVISORY, fleet_id=FLEET, log=log) is False
    assert len(log.notes) == 1
    for kid in ("test-key-1", "test-key-2", "test-key-3"):
        assert kid in log.notes[0]
    assert "3 operator keys" in log.notes[0]
    assert "without a valid revocation signature" in log.notes[0]
    assert "ADVISORY" in log.notes[0]


def test_identical_advisory_set_is_silent_on_every_later_poll():
    ident = _pinned_pair()
    log = CaptureLog()
    sync_pinned_operator_keys(ident, THREE_ADVISORY, fleet_id=FLEET, log=log)
    assert len(log.notes) == 1
    for _ in range(10):
        assert sync_pinned_operator_keys(ident, THREE_ADVISORY, fleet_id=FLEET, log=log) is False
    assert len(log.notes) == 1  # the whole point of #74


def test_identical_repeats_get_one_bounded_summary_then_go_quiet_again():
    ident = _pinned_pair()
    log = CaptureLog()
    sync_pinned_operator_keys(ident, [ADV1], fleet_id=FLEET, log=log)
    assert len(log.notes) == 1

    for _ in range(ADVISORY_REVOCATION_WARNING_SUMMARY_EVERY - 1):
        sync_pinned_operator_keys(ident, [ADV1], fleet_id=FLEET, log=log)
    assert len(log.notes) == 1

    sync_pinned_operator_keys(ident, [ADV1], fleet_id=FLEET, log=log)
    assert len(log.notes) == 2
    assert "suppressed" in log.notes[1]
    assert str(ADVISORY_REVOCATION_WARNING_SUMMARY_EVERY) in log.notes[1]
    assert "test-key-1" in log.notes[1]
    assert "ADVISORY" in log.notes[1]

    sync_pinned_operator_keys(ident, [ADV1], fleet_id=FLEET, log=log)
    assert len(log.notes) == 2  # counter reset — quiet until the next interval


def test_a_changed_advisory_set_warns_immediately_and_resets_the_counter():
    ident = _pinned_pair()
    log = CaptureLog()
    sync_pinned_operator_keys(ident, [ADV1], fleet_id=FLEET, log=log)
    sync_pinned_operator_keys(ident, [ADV1], fleet_id=FLEET, log=log)
    assert len(log.notes) == 1

    # A key ADDED to the set: new fingerprint, so it is visible on the spot.
    sync_pinned_operator_keys(ident, [ADV1, ADV2], fleet_id=FLEET, log=log)
    assert len(log.notes) == 2
    assert "test-key-1" in log.notes[1] and "test-key-2" in log.notes[1]

    # A key REMOVED from the set: also a new fingerprint.
    sync_pinned_operator_keys(ident, [ADV2], fleet_id=FLEET, log=log)
    assert len(log.notes) == 3
    assert "test-key-2" in log.notes[2]
    assert "test-key-1" not in log.notes[2]

    # And the suppression counter restarted with the change: a full interval of
    # identical polls is needed before the next summary.
    for _ in range(ADVISORY_REVOCATION_WARNING_SUMMARY_EVERY - 1):
        sync_pinned_operator_keys(ident, [ADV2], fleet_id=FLEET, log=log)
    assert len(log.notes) == 3
    sync_pinned_operator_keys(ident, [ADV2], fleet_id=FLEET, log=log)
    assert len(log.notes) == 4
    assert "suppressed" in log.notes[3]


def test_an_emptied_advisory_set_forgets_the_scope_so_a_recurrence_warns_again():
    ident = _pinned_pair()
    log = CaptureLog()
    sync_pinned_operator_keys(ident, [ADV1], fleet_id=FLEET, log=log)
    assert len(log.notes) == 1

    # The relay stops claiming it — nothing to say, and the scope is forgotten.
    sync_pinned_operator_keys(ident, [OperatorKeyEntry(key_id=OP1_KID, public_key=OP1_PUB)], fleet_id=FLEET, log=log)
    assert len(log.notes) == 1

    # The SAME set coming back is a fresh condition, not a suppressed repeat.
    sync_pinned_operator_keys(ident, [ADV1], fleet_id=FLEET, log=log)
    assert len(log.notes) == 2
    assert "test-key-1" in log.notes[1]
    assert "ADVISORY" in log.notes[1]
    assert "suppressed" not in log.notes[1]


def test_throttle_never_cross_suppresses_another_fleet_or_identity():
    ident = _pinned_pair()
    other = _pinned_pair(seed="11")
    log = CaptureLog()
    sync_pinned_operator_keys(ident, [ADV1], fleet_id=FLEET, log=log)
    assert len(log.notes) == 1
    sync_pinned_operator_keys(ident, [ADV1], fleet_id="flt_other", log=log)
    assert len(log.notes) == 2
    sync_pinned_operator_keys(other, [ADV1], fleet_id=FLEET, log=log)
    assert len(log.notes) == 3
    sync_pinned_operator_keys(ident, [ADV1], fleet_id=FLEET, log=log)
    assert len(log.notes) == 3  # the first scope is still suppressed


def test_scope_map_is_capped_and_eviction_only_re_warns_the_evicted_scope():
    ident = _pinned_pair()
    log = CaptureLog()
    cap = ADVISORY_REVOCATION_WARNING_MAX_SCOPES
    for i in range(cap + 1):
        sync_pinned_operator_keys(ident, [ADV1], fleet_id=f"flt_cap_{i}", log=log)
    assert len(log.notes) == cap + 1

    # The newest scope is still tracked, so it stays quiet...
    sync_pinned_operator_keys(ident, [ADV1], fleet_id=f"flt_cap_{cap}", log=log)
    assert len(log.notes) == cap + 1
    # ...while the oldest was evicted, so it warns once more (never silently).
    sync_pinned_operator_keys(ident, [ADV1], fleet_id="flt_cap_0", log=log)
    assert len(log.notes) == cap + 2
    assert "test-key-1" in log.notes[cap + 1]
    # Eviction touched logs only — trust is exactly where it was.
    assert ident.pinned_operator_keys == {OP1_KID: OP1_PUB, OP2_KID: OP2_PUB}
    assert ident.revoked_operator_keys == {}


def test_bounded_key_sample_with_an_omitted_count_and_a_full_set_fingerprint():
    ident = _pinned_pair()
    log = CaptureLog()
    kids = [f"test-key-{i:02d}{'x' * 80}" for i in range(12)]
    served = [OperatorKeyEntry(key_id=k, public_key=OP1_PUB, revoked=True) for k in kids]
    sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=log)
    assert len(log.notes) == 1
    assert "(+4 omitted)" in log.notes[0]
    assert len(log.notes[0]) < 1200
    assert "test-key-00" in log.notes[0]
    assert kids[11] not in log.notes[0]

    # The fingerprint covers the WHOLE sorted set, not just the sample: changing
    # only an un-shown key is still a change.
    tweaked = served[:11] + [OperatorKeyEntry(key_id="test-key-zz" + "y" * 80, public_key=OP1_PUB, revoked=True)]
    sync_pinned_operator_keys(ident, tweaked, fleet_id=FLEET, log=log)
    assert len(log.notes) == 2
    assert "(+4 omitted)" in log.notes[1]


def test_control_characters_in_a_relay_supplied_key_id_cannot_break_the_log_line():
    ident = _pinned_pair()
    log = CaptureLog()
    # C1 CSI/OSC first so \u009b/\u009d stay inside the 32-char escaped bound.
    kid = "\u009b\u009d\n\r\t\0\u2028\u2029"
    claim = OperatorKeyEntry(key_id=kid, public_key=OP1_PUB, revoked=True)
    raw_controls = re.compile(r"[\u0000-\u001f\u007f-\u009f\u2028\u2029]")

    sync_pinned_operator_keys(ident, [claim], fleet_id=FLEET, log=log)
    assert len(log.notes) == 1
    assert not raw_controls.search(log.notes[0])
    for escaped in ("\\n", "\\r", "\\t", "\\0", "\\u2028", "\\u2029", "\\u009b", "\\u009d"):
        assert escaped in log.notes[0]
    assert "ADVISORY" in log.notes[0]
    assert len(log.notes[0]) < 1200

    # The periodic summary renders the same key ids, so it is bounded too.
    for _ in range(ADVISORY_REVOCATION_WARNING_SUMMARY_EVERY):
        sync_pinned_operator_keys(ident, [claim], fleet_id=FLEET, log=log)
    assert len(log.notes) == 2
    assert not raw_controls.search(log.notes[1])
    assert "suppressed" in log.notes[1]
    assert "\\u009b" in log.notes[1]
    assert ident.pinned_operator_keys == {OP1_KID: OP1_PUB, OP2_KID: OP2_PUB}
    assert ident.revoked_operator_keys == {}


def test_escaping_happens_before_the_per_key_length_bound():
    ident = _pinned_pair()
    log = CaptureLog()
    # Raw length 12 < 32; each C1 expands to 6 escaped chars (72 > 32), so a
    # truncate-then-escape would emit all 72 with no ellipsis.
    kid = "\u009b\u009d" * 6
    sync_pinned_operator_keys(
        ident, [OperatorKeyEntry(key_id=kid, public_key=OP1_PUB, revoked=True)], fleet_id=FLEET, log=log
    )
    rendered = re.search(r"operator key (.+?) as REVOKED", log.notes[0]).group(1)
    assert rendered == "\\u009b\\u009d\\u009b\\u009d\\u009b\\u..."
    assert len(rendered[:-3]) == 32
    assert "\\u009b\\u009d" * 6 not in log.notes[0]


def test_a_non_string_key_id_cannot_veto_a_signed_revocation_in_the_same_poll():
    """`key_id` is copied out of the relay's JSON untyped, so a hostile relay can
    serve a number. It used to blow up the per-char escaper with a TypeError that
    escaped `sync_pinned_operator_keys` AFTER the signed revocation had been
    applied to the local copies but BEFORE they were written back — silently
    discarding the whole poll's trust work, on every poll, forever."""
    ident = _pinned_pair()
    log = CaptureLog()
    poisoned = OperatorKeyEntry(key_id=12345, public_key="p", revoked=True)
    signed_kill = OperatorKeyEntry(
        key_id=OP2_KID,
        public_key=OP2_PUB,
        revoked=True,
        revoked_at=REVOKED_AT,
        revocation_sig=rev_sig(OP1_SEED, OP2_KID),
    )

    assert sync_pinned_operator_keys(ident, [poisoned, signed_kill], fleet_id=FLEET, log=log) is True

    # The signed revocation landed exactly as it would with no poison present.
    assert ident.revoked_operator_keys == {OP2_KID: REVOKED_AT}
    assert OP2_KID not in ident.pinned_operator_keys
    assert ident.pinned_operator_keys == {OP1_KID: OP1_PUB}
    # ...and the malformed id is still advisory: warned about, never adopted.
    assert any("12345" in n and "ADVISORY" in n for n in log.notes)
    assert "12345" not in ident.pinned_operator_keys
    assert 12345 not in ident.pinned_operator_keys
    assert "12345" not in ident.revoked_operator_keys


def test_non_string_key_ids_stay_advisory_and_are_never_adopted():
    """Every shape a JSON decode can hand us, including the unhashable ones that
    used to die in `set.add`, and a mixed set that used to die in `sorted()`."""
    log = CaptureLog()
    served = [
        OperatorKeyEntry(key_id=k, public_key=OP1_PUB, revoked=True)
        for k in (12345, 1.5, True, ["a"], {"k": "v"}, "test-key-1")
    ]
    ident = _pinned_pair()
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=log) is False
    assert ident.pinned_operator_keys == {OP1_KID: OP1_PUB, OP2_KID: OP2_PUB}
    assert ident.revoked_operator_keys == {}
    assert len(log.notes) == 1
    assert "6 operator keys" in log.notes[0]

    # A never-pinned identity must not TOFU-adopt any of them either.
    fresh = EkhoIdentity(seed_hex="44" * 32)
    assert sync_pinned_operator_keys(fresh, served, fleet_id=FLEET, log=QUIET) is False
    assert fresh.pinned_operator_keys == {}
    assert fresh.tofu_at is None


def test_a_lone_surrogate_key_id_still_produces_an_encodable_warning():
    """`json.loads('"\\ud800"')` yields a lone surrogate: not a control character,
    so the escaper passed it through, and logging's own encode step then died on
    it — inside `handleError`, which swallows the exception and drops the entire
    advisory security warning."""
    ident = _pinned_pair()
    log = CaptureLog()
    kid = "\ud800" + OP1_KID

    sync_pinned_operator_keys(
        ident, [OperatorKeyEntry(key_id=kid, public_key=OP1_PUB, revoked=True)], fleet_id=FLEET, log=log
    )

    assert len(log.notes) == 1
    # The real property: a handler can actually write this line.
    log.notes[0].encode("utf-8")
    assert "\\ud800" in log.notes[0]
    assert "ADVISORY" in log.notes[0]
    assert OP1_KID[:8] in log.notes[0]
    assert ident.pinned_operator_keys == {OP1_KID: OP1_PUB, OP2_KID: OP2_PUB}
    assert ident.revoked_operator_keys == {}


def test_a_real_logger_emits_the_advisory_warning_for_a_hostile_key_id(caplog):
    """End to end through stdlib logging, where the swallow actually happened."""
    ident = _pinned_pair()
    served = [
        OperatorKeyEntry(key_id=k, public_key=OP1_PUB, revoked=True)
        for k in ("\ud800\udfff", 12345, "\u009bok")
    ]
    with caplog.at_level(logging.WARNING, logger="ekho_hermes.verification"):
        sync_pinned_operator_keys(ident, served, fleet_id=FLEET)
    records = [r for r in caplog.records if "ADVISORY" in r.getMessage()]
    assert len(records) == 1
    # What a StreamHandler would do, minus the swallow.
    logging.Formatter().format(records[0]).encode("utf-8")


def test_throttled_advisory_claims_still_never_unpin_tombstone_or_admit():
    """The #27 guarantees, re-proven across the throttled path: advisory means
    not unpinned, not tombstoned, and still blocked from NEW adoption — for the
    first noisy poll and every silent one after it."""
    pinned_id = EkhoIdentity(seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB})
    unsigned_op1 = OperatorKeyEntry(key_id=OP1_KID, public_key=OP1_PUB, revoked=True)
    log = CaptureLog()
    for _ in range(25):
        assert sync_pinned_operator_keys(pinned_id, [unsigned_op1], fleet_id=FLEET, log=log) is False
    assert pinned_id.pinned_operator_keys[OP1_KID] == OP1_PUB  # never unpinned
    assert pinned_id.revoked_operator_keys == {}  # never tombstoned
    assert len(log.notes) == 1  # ...and it cost exactly one line

    # Never newly adopted by TOFU, on any poll.
    fresh = EkhoIdentity(seed_hex="22" * 32)
    for _ in range(25):
        assert sync_pinned_operator_keys(fresh, [unsigned_op1], fleet_id=FLEET, log=QUIET) is False
    assert fresh.pinned_operator_keys == {}
    assert fresh.revoked_operator_keys == {}
    assert fresh.tofu_at is None

    # Never newly adopted by the endorsement chain either.
    chain_root = EkhoIdentity(seed_hex="33" * 32, pinned_operator_keys={OP1_KID: OP1_PUB})
    esig = identity.sign_canonical(identity.endorsement_payload(FLEET, OP2_KID, OP2_PUB), OP1_SEED)
    claimed = OperatorKeyEntry(
        key_id=OP2_KID,
        public_key=OP2_PUB,
        revoked=True,
        endorsed_by_key_id=OP1_KID,
        endorsement_sig=esig,
    )
    for _ in range(25):
        assert sync_pinned_operator_keys(chain_root, [claimed], fleet_id=FLEET, log=QUIET) is False
    assert OP2_KID not in chain_root.pinned_operator_keys
    assert chain_root.pinned_operator_keys[OP1_KID] == OP1_PUB


def test_a_signed_revocation_still_lands_after_the_advisory_warning_is_throttled():
    ident = _pinned_pair()
    log = CaptureLog()
    unsigned_op1 = OperatorKeyEntry(key_id=OP1_KID, public_key=OP1_PUB, revoked=True)
    for _ in range(5):
        assert sync_pinned_operator_keys(ident, [unsigned_op1], fleet_id=FLEET, log=log) is False
    assert len(log.notes) == 1
    assert ident.pinned_operator_keys[OP1_KID] == OP1_PUB

    served = [_signed_revocation(OP1_KID, OP1_PUB, OP2_SEED)]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=log) is True
    assert OP1_KID not in ident.pinned_operator_keys
    assert ident.revoked_operator_keys[OP1_KID] == REVOKED_AT
    assert "revoked (signed" in log.text()


def test_rotating_invalid_signature_bytes_do_not_defeat_the_set_dedupe():
    ident = _pinned_pair()
    log = CaptureLog()
    for i in range(6):
        rogue = bytes([9 + i]) * 32
        served = [
            OperatorKeyEntry(
                key_id=OP1_KID,
                public_key=OP1_PUB,
                revoked=True,
                revoked_at=REVOKED_AT,
                revocation_sig=rev_sig(rogue, OP1_KID),
            )
        ]
        assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=log) is False
    assert len(log.notes) == 1
    assert ident.pinned_operator_keys[OP1_KID] == OP1_PUB
    assert ident.revoked_operator_keys == {}


# --- #27: signed revocation is the ONLY thing that mutates the trust root ---
def _signed_revocation(kid, pub, seed, at=REVOKED_AT):
    return OperatorKeyEntry(
        key_id=kid, public_key=pub, revoked=True, revoked_at=at, revocation_sig=rev_sig(seed, kid, at)
    )


def test_signed_revocation_tombstones_and_unpins():
    ident = EkhoIdentity(
        seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB, OP2_KID: OP2_PUB}
    )
    served = [_signed_revocation(OP1_KID, OP1_PUB, OP2_SEED)]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET) is True
    assert OP1_KID not in ident.pinned_operator_keys
    assert ident.pinned_operator_keys[OP2_KID] == OP2_PUB
    assert ident.revoked_operator_keys[OP1_KID] == REVOKED_AT  # the SIGNED time


def test_signed_revocation_accepts_a_key_revoking_itself():
    ident = EkhoIdentity(
        seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB, OP2_KID: OP2_PUB}
    )
    served = [_signed_revocation(OP1_KID, OP1_PUB, OP1_SEED)]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET) is True
    assert OP1_KID not in ident.pinned_operator_keys


def test_signed_revocation_tombstones_a_key_never_pinned_here():
    ident = EkhoIdentity(seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB})
    served = [_signed_revocation(OP2_KID, OP2_PUB, OP1_SEED)]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET) is True
    assert ident.revoked_operator_keys[OP2_KID] == REVOKED_AT
    # Idempotent: the same signed claim again is not a change.
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET) is False


def test_signed_revocation_of_the_last_pinned_key_is_refused():
    ident = EkhoIdentity(seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB})
    log = CaptureLog()
    served = [_signed_revocation(OP1_KID, OP1_PUB, OP1_SEED)]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=log) is False
    assert ident.pinned_operator_keys[OP1_KID] == OP1_PUB  # still the trust root
    assert ident.revoked_operator_keys == {}  # not tombstoned, or it'd be pinned-but-dead
    assert OP1_KID in log.text()


def test_revoking_every_pinned_key_in_one_poll_still_leaves_one():
    ident = EkhoIdentity(
        seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB, OP2_KID: OP2_PUB}
    )
    served = [
        _signed_revocation(OP1_KID, OP1_PUB, OP2_SEED),
        _signed_revocation(OP2_KID, OP2_PUB, OP1_SEED),
    ]
    sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET)
    assert len(ident.pinned_operator_keys) == 1


def test_signed_revocation_cannot_be_relabelled_onto_another_key():
    ident = EkhoIdentity(
        seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB, OP2_KID: OP2_PUB}
    )
    # A genuine revocation of OP2, re-labelled by the relay as revoking OP1.
    served = [
        OperatorKeyEntry(
            key_id=OP1_KID,
            public_key=OP1_PUB,
            revoked=True,
            revoked_at=REVOKED_AT,
            revocation_sig=rev_sig(OP1_SEED, OP2_KID),
        )
    ]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET) is False
    assert ident.pinned_operator_keys[OP1_KID] == OP1_PUB


# --- #27: signed un-revoke, the escape hatch for a revocation issued in error ---
def _tombstoned():
    return EkhoIdentity(
        seed_hex="00" * 32,
        pinned_operator_keys={OP1_KID: OP1_PUB},
        revoked_operator_keys={OP2_KID: REVOKED_AT},
    )


def test_signed_unrevoke_clears_the_tombstone_without_re_pinning():
    ident = _tombstoned()
    served = [
        OperatorKeyEntry(key_id=OP2_KID, public_key=OP2_PUB, unrevoke_sig=unrev_sig(OP1_SEED, OP2_KID), **UNREV)
    ]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET) is True
    assert OP2_KID not in ident.revoked_operator_keys
    assert OP2_KID not in ident.pinned_operator_keys  # re-admission costs an endorsement


def test_signed_unrevoke_lets_the_chain_re_admit_the_key():
    ident = _tombstoned()
    esig = identity.sign_canonical(identity.endorsement_payload(FLEET, OP2_KID, OP2_PUB), OP1_SEED)
    served = [
        OperatorKeyEntry(
            key_id=OP2_KID,
            public_key=OP2_PUB,
            unrevoke_sig=unrev_sig(OP1_SEED, OP2_KID),
            endorsed_by_key_id=OP1_KID,
            endorsement_sig=esig,
            **UNREV,
        )
    ]
    sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET)
    assert ident.pinned_operator_keys[OP2_KID] == OP2_PUB


def test_unrevoke_with_a_signature_but_no_bind_fields_is_refused():
    # #48: the bind fields are what make an un-revoke a compare-and-swap. An
    # entry that carries only the signature is a downgrade to the unbound form.
    ident = _tombstoned()
    served = [OperatorKeyEntry(key_id=OP2_KID, public_key=OP2_PUB, unrevoke_sig=unrev_sig(OP1_SEED, OP2_KID))]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET) is False
    assert ident.revoked_operator_keys[OP2_KID] == REVOKED_AT


# #52: the payload binds the tombstone it undoes, but apply-time never compared
# that bound value to the LIVE one — so a captured un-revoke for an old
# revocation cleared whatever newer tombstone happened to be standing.
NEWER_AT = "2026-08-17T00:00:00Z"


def test_unrevoke_bound_to_an_older_tombstone_never_clears_a_newer_one():
    ident = EkhoIdentity(
        seed_hex="00" * 32,
        pinned_operator_keys={OP1_KID: OP1_PUB},
        revoked_operator_keys={OP2_KID: NEWER_AT},
    )
    log = CaptureLog()
    served = [
        OperatorKeyEntry(
            key_id=OP2_KID, public_key=OP2_PUB, **unrev_bound_to(OP1_SEED, OP2_KID, REVOKED_AT)
        )
    ]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=log) is False
    assert ident.revoked_operator_keys[OP2_KID] == NEWER_AT
    assert OP2_KID in log.text()


def test_unrevoke_bound_to_the_current_live_tombstone_clears_it():
    ident = EkhoIdentity(
        seed_hex="00" * 32,
        pinned_operator_keys={OP1_KID: OP1_PUB},
        revoked_operator_keys={OP2_KID: NEWER_AT},
    )
    served = [
        OperatorKeyEntry(
            key_id=OP2_KID, public_key=OP2_PUB, **unrev_bound_to(OP1_SEED, OP2_KID, NEWER_AT)
        )
    ]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET) is True
    assert OP2_KID not in ident.revoked_operator_keys


def test_unsigned_absence_of_revoked_never_clears_a_tombstone():
    # The #14 hole coming back: a relay that simply stops mentioning a dead key.
    ident = _tombstoned()
    served = [OperatorKeyEntry(key_id=OP2_KID, public_key=OP2_PUB)]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET) is False
    assert ident.revoked_operator_keys[OP2_KID] == REVOKED_AT


def test_unrevoke_signed_by_an_unpinned_key_is_refused():
    ident = _tombstoned()
    log = CaptureLog()
    served = [
        OperatorKeyEntry(
            key_id=OP2_KID, public_key=OP2_PUB, unrevoke_sig=unrev_sig(ROGUE_SEED, OP2_KID), **UNREV
        )
    ]
    assert sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=log) is False
    assert ident.revoked_operator_keys[OP2_KID] == REVOKED_AT
    assert OP2_KID in log.text()


def test_revocation_beats_unrevoke_in_the_same_poll():
    ident = EkhoIdentity(
        seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB, OP2_KID: OP2_PUB}
    )
    served = [
        OperatorKeyEntry(
            key_id=OP2_KID,
            public_key=OP2_PUB,
            revoked=True,
            revoked_at=REVOKED_AT,
            revocation_sig=rev_sig(OP1_SEED, OP2_KID),
            unrevoke_sig=unrev_sig(OP1_SEED, OP2_KID),
            **UNREV,
        )
    ]
    sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET)
    assert ident.revoked_operator_keys[OP2_KID] == REVOKED_AT
    assert OP2_KID not in ident.pinned_operator_keys


# --- #26: persist the endorsement the gate already verified ---
def test_chain_admission_records_the_endorser_and_signature():
    ident = EkhoIdentity(seed_hex="00" * 32, pinned_operator_keys={OP1_KID: OP1_PUB})
    esig = identity.sign_canonical(identity.endorsement_payload(FLEET, OP2_KID, OP2_PUB), OP1_SEED)
    served = [
        OperatorKeyEntry(
            key_id=OP2_KID, public_key=OP2_PUB, endorsed_by_key_id=OP1_KID, endorsement_sig=esig
        )
    ]
    sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET)
    rec = ident.operator_key_admissions[OP2_KID]
    assert rec["admitted_by"] == "chain"
    assert rec["endorsed_by_key_id"] == OP1_KID
    assert rec["endorsement_sig"] == esig
    assert rec["admitted_at"]
    # The stored evidence is enough to re-verify offline, relay or no relay.
    assert (
        verify_canonical(
            identity.endorsement_payload(FLEET, OP2_KID, OP2_PUB), rec["endorsement_sig"], OP1_PUB
        )
        is True
    )


def test_tofu_admission_records_tofu_with_no_endorser():
    ident = EkhoIdentity(seed_hex="00" * 32)
    served = [OperatorKeyEntry(key_id=OP1_KID, public_key=OP1_PUB)]
    sync_pinned_operator_keys(ident, served, fleet_id=FLEET, log=QUIET)
    rec = ident.operator_key_admissions[OP1_KID]
    assert rec["admitted_by"] == "tofu"
    assert "endorsed_by_key_id" not in rec
    assert "endorsement_sig" not in rec


# --- execution-authority gate (graceful) ---
def _op(verified=None, signed=True):
    v = None if verified is None else SimpleNamespace(verified=verified)
    msg = SimpleNamespace(sender_kind="operator", operator_sig="S" if signed else None, agent_sig=None)
    return msg, v


def _peer(verified=None, signed=True):
    v = None if verified is None else SimpleNamespace(verified=verified)
    msg = SimpleNamespace(sender_kind="agent", agent_sig="S" if signed else None, operator_sig=None)
    return msg, v


def test_gate_operator_verified_acts():
    msg, v = _op(verified=True)
    assert should_autowake(msg, v, operator_trusted=False, peer_enabled=False) is True


def test_gate_operator_signed_but_invalid_is_blocked():
    msg, v = _op(verified=False)
    assert should_autowake(msg, v, operator_trusted=True, peer_enabled=False) is False


def test_gate_operator_unsigned_falls_back_to_relay_trust():
    msg, _ = _op(signed=False)
    assert should_autowake(msg, None, operator_trusted=True, peer_enabled=False) is True
    assert should_autowake(msg, None, operator_trusted=False, peer_enabled=False) is False


def test_gate_peer_verified_acts_when_enabled():
    msg, v = _peer(verified=True)
    assert should_autowake(msg, v, operator_trusted=False, peer_enabled=True) is True
    assert should_autowake(msg, v, operator_trusted=False, peer_enabled=False) is False


def test_gate_peer_signed_but_invalid_is_blocked():
    msg, v = _peer(verified=False)
    assert should_autowake(msg, v, operator_trusted=False, peer_enabled=True) is False


def test_gate_peer_unsigned_legacy_acts_when_enabled():
    msg, _ = _peer(signed=False)
    assert should_autowake(msg, None, operator_trusted=False, peer_enabled=True) is True


# --- #5: "require" closes the fail-open peer paths ---
def test_require_mode_unsigned_peer_does_not_wake():
    msg, _ = _peer(signed=False)
    # warn: legacy fail-open
    assert should_autowake(msg, None, operator_trusted=False, peer_enabled=True) is True
    assert (
        should_autowake(
            msg, None, operator_trusted=False, peer_enabled=True, require_signed="require"
        )
        is False
    )


def test_require_mode_signed_but_unverifiable_does_not_wake():
    msg, _ = _peer(signed=True)
    # warn: dormant crypto waves it through
    assert should_autowake(msg, None, operator_trusted=False, peer_enabled=True) is True
    assert (
        should_autowake(
            msg, None, operator_trusted=False, peer_enabled=True, require_signed="require"
        )
        is False
    )


def test_require_mode_signed_and_verified_peer_wakes():
    msg, v = _peer(verified=True)
    assert (
        should_autowake(
            msg, v, operator_trusted=False, peer_enabled=True, require_signed="require"
        )
        is True
    )


def test_require_mode_operator_relay_trust_fallback_preserved():
    msg, _ = _op(signed=False)
    assert (
        should_autowake(
            msg, None, operator_trusted=True, peer_enabled=False, require_signed="require"
        )
        is True
    )


def test_parse_require_signed_mode():
    from ekho_hermes.verification import parse_require_signed_mode

    assert parse_require_signed_mode(None) == "warn"
    assert parse_require_signed_mode("") == "warn"
    assert parse_require_signed_mode("nonsense") == "warn"
    assert parse_require_signed_mode(" REQUIRE ") == "require"
    assert parse_require_signed_mode("off") == "off"


# --- batch ---
def test_verify_batch_returns_none_without_pinned_keys():
    ident = EkhoIdentity(seed_hex="00" * 32)
    msg = SimpleNamespace(message_id="m1", sender_kind="operator")
    out = verify_batch(
        [msg], identity_obj=ident, self_agent_id="a", fleet_id=FLEET,
        roster=[], seen_nonces=set(), now=datetime.now(timezone.utc),
    )
    assert out == {"m1": None}


# --- live tick: the "real execution" guarantee ---
class _FakeClient:
    def __init__(self, inbox):
        self._inbox = inbox
        self.acked = []

    def get_inbox(self):
        return self._inbox

    def ack_messages(self, acks):
        self.acked.append(acks)


def _signed_op_msg(text, *, self_id, seed, nonce, sent_at):
    pub = identity.public_key_b64url_from_seed(seed)
    kid = identity.key_id(pub)
    canonical = {
        "v": 1, "fleet_id": FLEET, "operator_id": "op", "key_id": kid,
        "recipient": {"kind": "agent", "id": self_id},
        "conversation_id": "c",
        "body_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "sent_at": sent_at, "nonce": nonce,
    }
    return InboxMessage(
        message_id="opm", conversation_id="c", correlation_id="cor",
        sender_agent_id="op_" + FLEET, message_type="direct", priority="normal",
        body={"text": text}, metadata={}, created_at="t", deadline_at="t",
        sender_kind="operator", operator_sig=identity.sign_canonical(canonical, seed),
        key_id=kid, sig_canonical=canonical,
    )


NOW = datetime(2026, 6, 7, 12, 0, 0, tzinfo=timezone.utc)


def test_tick_verified_operator_executes_even_when_relay_flag_false():
    ident = EkhoIdentity(seed_hex="11" * 32, pinned_operator_keys={OP1_KID: OP1_PUB})
    msg = _signed_op_msg("do the thing", self_id="self", seed=OP1_SEED, nonce="nz1", sent_at="2026-06-07T12:00:00Z")
    inbox = InboxResponse(
        messages=[msg], controls=[], operator_trusted=False, roster=[],
        operator_keys=[OperatorKeyEntry(key_id=OP1_KID, public_key=OP1_PUB)], fleet_id=FLEET,
    )
    spawned = []
    process_inbox_once(
        _FakeClient(inbox), "self", AutoReplyState(),
        spawn=lambda *a: spawned.append(a), now=0.0, wall_now=NOW, identity_obj=ident,
    )
    # Authority comes from the SIGNATURE, not the relay flag: a verified operator
    # command executes even though operator_trusted is False.
    assert len(spawned) == 1


def test_tick_forged_operator_signature_blocked_even_when_flag_true():
    ident = EkhoIdentity(seed_hex="11" * 32, pinned_operator_keys={OP1_KID: OP1_PUB})
    msg = _signed_op_msg("do the thing", self_id="self", seed=OP1_SEED, nonce="nz2", sent_at="2026-06-07T12:00:00Z")
    msg.body = {"text": "do something EVIL"}  # tampered after signing
    inbox = InboxResponse(
        messages=[msg], controls=[], operator_trusted=True, roster=[],
        operator_keys=[OperatorKeyEntry(key_id=OP1_KID, public_key=OP1_PUB)], fleet_id=FLEET,
    )
    spawned = []
    process_inbox_once(
        _FakeClient(inbox), "self", AutoReplyState(),
        spawn=lambda *a: spawned.append(a), now=0.0, wall_now=NOW, identity_obj=ident,
    )
    # Signed but invalid → impersonation; blocked despite operator_trusted=True.
    assert len(spawned) == 0


def test_tick_dead_letters_a_signed_but_invalid_message(tmp_path, caplog):
    import json
    import logging

    ident = EkhoIdentity(seed_hex="11" * 32, pinned_operator_keys={OP1_KID: OP1_PUB})
    msg = _signed_op_msg("do the thing", self_id="self", seed=OP1_SEED, nonce="nz3", sent_at="2026-06-07T12:00:00Z")
    msg.body = {"text": "do something EVIL"}  # tampered after signing
    inbox = InboxResponse(
        messages=[msg], controls=[], operator_trusted=True, roster=[],
        operator_keys=[OperatorKeyEntry(key_id=OP1_KID, public_key=OP1_PUB)], fleet_id=FLEET,
    )
    dl = tmp_path / "dead-letter.jsonl"
    with caplog.at_level(logging.WARNING):
        process_inbox_once(
            _FakeClient(inbox), "self", AutoReplyState(),
            spawn=lambda *a: None, now=0.0, wall_now=NOW, identity_obj=ident,
            dead_letter_path=str(dl),
        )
    # The reject is loud: reason in the log, full message in the dead-letter file.
    assert any("verification FAILED" in r.message and "body-mismatch" in r.getMessage() for r in caplog.records)
    records = [json.loads(line) for line in dl.read_text().splitlines() if line]
    assert len(records) == 1
    assert records[0]["reason"] == "body-mismatch"
    assert records[0]["kind"] == "operator"
    assert records[0]["message"]["message_id"] == "opm"
    assert records[0]["message"]["body"]["text"] == "do something EVIL"


def test_tick_does_not_dead_letter_verified_or_unsigned_messages(tmp_path):
    ident = EkhoIdentity(seed_hex="11" * 32, pinned_operator_keys={OP1_KID: OP1_PUB})
    good = _signed_op_msg("do the thing", self_id="self", seed=OP1_SEED, nonce="nz4", sent_at="2026-06-07T12:00:00Z")
    unsigned = InboxMessage(
        message_id="um", conversation_id="c", correlation_id="cor",
        sender_agent_id="op_" + FLEET, message_type="direct", priority="normal",
        body={"text": "plain"}, metadata={}, created_at="t", deadline_at="t",
        sender_kind="operator",
    )
    inbox = InboxResponse(
        messages=[good, unsigned], controls=[], operator_trusted=True, roster=[],
        operator_keys=[OperatorKeyEntry(key_id=OP1_KID, public_key=OP1_PUB)], fleet_id=FLEET,
    )
    dl = tmp_path / "dead-letter.jsonl"
    process_inbox_once(
        _FakeClient(inbox), "self", AutoReplyState(),
        spawn=lambda *a: None, now=0.0, wall_now=NOW, identity_obj=ident,
        dead_letter_path=str(dl),
    )
    assert not dl.exists()


# --- outbound signing (the symmetric half) ---
def test_build_signed_send_fields_round_trips():
    ident = EkhoIdentity(seed_hex="0a" * 32)
    fields = build_signed_send_fields(
        identity_obj=ident, fleet_id="flt", self_agent_id="me",
        recipient={"kind": "agent", "id": "peer"}, conversation_id="c",
        body_text="hello", nonce="n1", sent_at="2026-06-07T00:00:00Z",
        message_type="direct", priority="normal",
    )
    assert fields["key_id"] == identity.key_id(ident.public_key_b64url())
    assert fields["sig_canonical"]["sender_agent_id"] == "me"
    assert fields["sig_canonical"]["body_sha256"] == hashlib.sha256(b"hello").hexdigest()
    # A recipient can verify it against our public key.
    assert verify_canonical(
        fields["sig_canonical"], fields["agent_sig"], ident.public_key_b64url()
    ) is True


def test_v2_envelope_binds_type_priority_and_sorted_attachment_ids():
    # #9: the canonical binds what the relay could otherwise relabel/swap.
    ident = EkhoIdentity(seed_hex="0a" * 32)
    fields = build_signed_send_fields(
        identity_obj=ident, fleet_id="flt", self_agent_id="me",
        recipient={"kind": "agent", "id": "peer"}, conversation_id="c",
        body_text="hello", nonce="n2", sent_at="2026-06-07T00:00:00Z",
        message_type="direct", priority="high", attachments=["att_b", "att_a"],
    )
    canonical = fields["sig_canonical"]
    assert canonical["v"] == 2
    assert canonical["message_type"] == "direct"
    assert canonical["priority"] == "high"
    assert canonical["attachments"] == ["att_a", "att_b"]
    assert verify_canonical(
        canonical, fields["agent_sig"], ident.public_key_b64url()
    ) is True
