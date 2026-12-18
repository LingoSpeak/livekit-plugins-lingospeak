"""Worker/session starts overlap generator creation with the room connect.

Generator construction creates the subprocess engine and blocks until
the helper reports ready (package and encoder load). The receiver,
RPC registration, and runner assembly touch the room and the event
loop, so only the generator is created in a thread while the room
connects; assembly stays on the loop after the connect through the
real `_make_runner`. These tests use the real `_make_runner` against
FakeRoom (no monkeypatched assembly) for both `AvatarWorker.start`
and `LingospeakAvatarSession.start`, plus the supplied-engine path.
"""

from __future__ import annotations

import asyncio
import threading
import types

import pytest
from livekit import rtc

from livekit.plugins.lingospeak import (
    AvatarWorker,
    LingospeakAvatarConfig,
    LingospeakVideoGenerator,
    LingospeakAvatarSession,
)
from livekit.plugins.lingospeak import avatar as avatar_module
from test_customer_playback import _StartFakeAgentSession, _StartFakeRoom
from test_unit import FakeEngine
from test_wire_contract import AVATAR, BOUND, FakeLocalParticipant, FakeRoom


class _PublishParticipant(FakeLocalParticipant):
    async def publish_track(self, track, options=None):
        return types.SimpleNamespace(sid="TR_overlap", track=track)


class _BlockingRoom(FakeRoom):
    """FakeRoom whose connect blocks until the scenario releases it."""

    def __init__(self, *, connected: bool = True) -> None:
        super().__init__(connected=connected)
        self.local_participant = _PublishParticipant(AVATAR)
        # The real receiver's start() waits for the bound sender to be
        # present; the session path binds AVATAR, the worker path BOUND.
        active = rtc.ParticipantState.PARTICIPANT_STATE_ACTIVE
        self.remote_participants[AVATAR] = types.SimpleNamespace(
            identity=AVATAR,
            state=active,
            kind=rtc.ParticipantKind.PARTICIPANT_KIND_AGENT,
        )
        self.connect_release = threading.Event()
        self.connect_entered = asyncio.Event()

    async def connect(self, url, token) -> None:
        self.connect_entered.set()
        await asyncio.get_running_loop().run_in_executor(
            None, self.connect_release.wait, 10
        )
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False


class _BlockingGenerator(LingospeakVideoGenerator):
    """Real generator whose construction blocks until released."""

    entered = threading.Event()
    release = threading.Event()

    def __init__(self, config, *, engine=None, on_engine_fatal=None):
        type(self).entered.set()
        assert type(self).release.wait(timeout=10)
        super().__init__(config, engine=FakeEngine(), on_engine_fatal=on_engine_fatal)


def _blocking_generator_class():
    _BlockingGenerator.entered = threading.Event()
    _BlockingGenerator.release = threading.Event()
    return _BlockingGenerator


def test_worker_start_overlaps_generator_creation_with_connect(monkeypatch) -> None:
    rooms: list[_BlockingRoom] = []

    def _room_factory() -> _BlockingRoom:
        room = _BlockingRoom()
        rooms.append(room)
        return room

    monkeypatch.setattr(rtc, "Room", _room_factory)
    monkeypatch.setattr(
        avatar_module, "LingospeakVideoGenerator", _blocking_generator_class()
    )

    async def scenario() -> None:
        worker = AvatarWorker(
            LingospeakAvatarConfig(avatar_package="unused", sender_identity=BOUND)
        )
        try:
            task = asyncio.create_task(
                worker.start(url="wss://127.0.0.1:7880", token="worker-token")
            )
            for _ in range(200):
                if rooms:
                    break
                await asyncio.sleep(0.01)
            room = rooms[0]
            await asyncio.wait_for(room.connect_entered.wait(), timeout=5)
            for _ in range(200):
                if _BlockingGenerator.entered.is_set():
                    break
                await asyncio.sleep(0.01)
            assert _BlockingGenerator.entered.is_set(), (
                "generator creation never started during connect"
            )
            room.connect_release.set()
            _BlockingGenerator.release.set()
            await asyncio.wait_for(task, timeout=10)
            assert worker._started is True
            assert isinstance(worker._generator, _BlockingGenerator)
            # Real _make_runner assembly ran on the loop after connect:
            # the framework receiver registered its byte-stream handler
            # and the set-state RPC was registered on the participant.
            assert room.byte_stream_handlers
            assert avatar_module.RPC_SET_STATE in room.local_participant.rpc_handlers
        finally:
            await worker.aclose()

    asyncio.run(scenario())


def test_session_start_overlaps_generator_creation_with_connect(monkeypatch) -> None:
    rooms: list[_BlockingRoom] = []

    def _room_factory() -> _BlockingRoom:
        room = _BlockingRoom()
        rooms.append(room)
        return room

    monkeypatch.setattr(rtc, "Room", _room_factory)
    monkeypatch.setattr(
        avatar_module, "LingospeakVideoGenerator", _blocking_generator_class()
    )

    async def scenario() -> None:
        session = LingospeakAvatarSession(
            LingospeakAvatarConfig(
                avatar_package="unused",
                url="wss://127.0.0.1:7880",
                token="worker-token",
                publish_audio=False,
            )
        )
        try:
            task = asyncio.create_task(
                session.start(_StartFakeAgentSession(), _StartFakeRoom())
            )
            for _ in range(200):
                if rooms:
                    break
                await asyncio.sleep(0.01)
            room = rooms[0]
            await asyncio.wait_for(room.connect_entered.wait(), timeout=5)
            for _ in range(200):
                if _BlockingGenerator.entered.is_set():
                    break
                await asyncio.sleep(0.01)
            assert _BlockingGenerator.entered.is_set(), (
                "generator creation never started during connect"
            )
            room.connect_release.set()
            _BlockingGenerator.release.set()
            await asyncio.wait_for(task, timeout=10)
            assert session._started is True
            assert isinstance(session._generator, _BlockingGenerator)
            assert room.byte_stream_handlers
            assert avatar_module.RPC_SET_STATE in room.local_participant.rpc_handlers
        finally:
            await session.aclose()

    asyncio.run(scenario())


def test_worker_start_uses_supplied_engine_without_creating_one(monkeypatch) -> None:
    class _ImmediateRoom(FakeRoom):
        def __init__(self) -> None:
            super().__init__()
            self.local_participant = _PublishParticipant(AVATAR)

        async def connect(self, url, token) -> None:
            self._connected = True

        async def disconnect(self) -> None:
            self._connected = False

    def _forbidden_create_engine(self) -> FakeEngine:
        raise AssertionError("create_engine called despite a supplied engine")

    monkeypatch.setattr(rtc, "Room", _ImmediateRoom)
    monkeypatch.setattr(
        LingospeakAvatarConfig, "create_engine", _forbidden_create_engine
    )

    supplied = FakeEngine()

    async def scenario() -> None:
        worker = AvatarWorker(
            LingospeakAvatarConfig(avatar_package="unused", sender_identity=BOUND)
        )
        try:
            await worker.start(
                url="wss://127.0.0.1:7880", token="worker-token", engine=supplied
            )
            assert worker._generator._engine is supplied
        finally:
            await worker.aclose()

    asyncio.run(scenario())
