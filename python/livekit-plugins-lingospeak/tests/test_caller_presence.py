"""Caller presence wiring from room participants into hosted metering."""

from __future__ import annotations

import time
from types import SimpleNamespace

from livekit import rtc

from livekit.plugins.lingospeak.avatar import (
    LingospeakAvatarConfig,
    _is_caller_participant,
    _unwire_caller_presence,
    _wire_caller_presence,
)
from livekit.plugins.lingospeak.metering import (
    HostedLease,
    LeaseGuard,
    MeteringSession,
    NullReporter,
)

AVATAR = "lingospeak-avatar"
AGENT = "agent-bound"
CALLER = "caller-1"


class _FakeRoom:
    def __init__(self, remote_participants):
        self.local_participant = SimpleNamespace(identity=AVATAR)
        self.remote_participants = remote_participants
        self._handlers: dict[str, list] = {}

    def on(self, event, callback):
        self._handlers.setdefault(event, []).append(callback)

    def off(self, event, callback):
        handlers = self._handlers.get(event, [])
        if callback in handlers:
            handlers.remove(callback)

    def fire(self, event, participant):
        for callback in list(self._handlers.get(event, [])):
            callback(participant)


def _participant(identity, kind):
    return SimpleNamespace(identity=identity, kind=kind)


def _caller():
    return _participant(CALLER, rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD)


def _agent():
    return _participant(AGENT, rtc.ParticipantKind.PARTICIPANT_KIND_AGENT)


def _metering_session() -> MeteringSession:
    lease = HostedLease.from_dict(
        {
            "lease_id": "lease-1",
            "epoch": 1,
            "fence": 1,
            "room": "room-1",
            "worker_id": AVATAR,
            "stop_after_ms": 3600000,
        }
    )
    guard = LeaseGuard(lease, enabled=True)
    return MeteringSession(guard, NullReporter(), drain_timeout_s=0.1)


def _config() -> LingospeakAvatarConfig:
    return LingospeakAvatarConfig(
        avatar_package="unused", identity=AVATAR, sender_identity=AGENT
    )


def test_caller_participant_classification_by_kind_and_identity():
    standard = rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD
    agent_kind = rtc.ParticipantKind.PARTICIPANT_KIND_AGENT
    assert _is_caller_participant(
        _caller(), local_identity=AVATAR, sender_identity=AGENT
    )
    assert not _is_caller_participant(
        _agent(), local_identity=AVATAR, sender_identity=AGENT
    )
    assert not _is_caller_participant(
        _participant(AVATAR, standard), local_identity=AVATAR, sender_identity=AGENT
    )
    # Without a kind, identity decides: the bound sender is the agent,
    # anyone else remote is a caller.
    assert _is_caller_participant(
        SimpleNamespace(identity=CALLER),
        local_identity=AVATAR,
        sender_identity=AGENT,
    )
    assert not _is_caller_participant(
        SimpleNamespace(identity=AGENT),
        local_identity=AVATAR,
        sender_identity=AGENT,
    )


def test_presence_wiring_follows_caller_events_only():
    session = _metering_session()
    room = _FakeRoom({CALLER: _caller(), AGENT: _agent()})
    handlers = _wire_caller_presence(room, _config(), session)
    assert handlers
    assert session.accumulator.caller_connected is True

    room.fire("participant_disconnected", _agent())
    assert session.accumulator.caller_connected is True

    room.fire("participant_disconnected", _caller())
    assert session.accumulator.caller_connected is False
    assert session.accumulator.caller_disconnected_s is not None

    room.fire("participant_connected", _agent())
    assert session.accumulator.caller_connected is False

    room.fire("participant_connected", _caller())
    assert session.accumulator.caller_connected is True
    assert session.accumulator.caller_disconnected_s is None

    room.fire("participant_disconnected", _caller())
    assert session.accumulator.caller_connected is False

    _unwire_caller_presence(handlers)
    room.fire("participant_connected", _caller())
    assert session.accumulator.caller_connected is False


def test_presence_wiring_seeds_disconnected_when_only_agent_present():
    session = _metering_session()
    room = _FakeRoom({AGENT: _agent()})
    handlers = _wire_caller_presence(room, _config(), session)
    assert handlers
    assert session.accumulator.caller_connected is False
    _unwire_caller_presence(handlers)


def test_presence_wiring_is_noop_without_metering():
    room = _FakeRoom({CALLER: _caller()})
    assert _wire_caller_presence(room, _config(), None) == []
    assert room._handlers == {}


def test_config_metering_session_carries_caller_presence_parameters():
    lease = HostedLease.from_dict(
        {
            "lease_id": "lease-1",
            "epoch": 1,
            "fence": 1,
            "room": "room-1",
            "worker_id": AVATAR,
            "stop_after_ms": 3600000,
            "expires_at_unix_ms": int(time.time() * 1000) + 3600000,
        }
    )
    defaults = LingospeakAvatarConfig(
        avatar_package="unused",
        identity=AVATAR,
        sender_identity=AGENT,
        hosted_lease=lease,
        interval_reporter=NullReporter(),
    )
    default_session = defaults.create_metering_session()
    assert default_session is not None
    assert default_session.accumulator.caller_disconnect_grace_s == 5.0
    assert default_session.accumulator.caller_gone_end_s == 60.0

    custom = LingospeakAvatarConfig(
        avatar_package="unused",
        identity=AVATAR,
        sender_identity=AGENT,
        hosted_lease=lease,
        interval_reporter=NullReporter(),
        caller_disconnect_grace_s=2.5,
        caller_gone_end_s=30.0,
    )
    custom_session = custom.create_metering_session()
    assert custom_session is not None
    assert custom_session.accumulator.caller_disconnect_grace_s == 2.5
    assert custom_session.accumulator.caller_gone_end_s == 30.0
