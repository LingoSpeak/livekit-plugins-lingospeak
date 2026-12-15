"""P1.7 listening-state contract tests against a fake engine.

Pins the helper bytes for `set_state`, the Agents-mode auto-wiring from
user/agent state events, the bound-sender-only `lingospeak.set_state`
RPC, and speech-wins ordering (never listening while speaking).
"""

from __future__ import annotations

import asyncio
import math
import threading
from array import array
from types import SimpleNamespace

import pytest

from livekit.plugins.lingospeak import (
    RPC_SET_STATE,
    AvatarWorker,
    LingospeakAvatarConfig,
    LingospeakAvatarSession,
)
from livekit.plugins.lingospeak._engine import (
    CMD_SHUTDOWN,
    CMD_STATE,
    STATE_IDLE,
    STATE_LISTENING,
    STATE_THINKING,
    SubprocessEngine,
    _HEADER,
)
from livekit.plugins.lingospeak.avatar import _make_runner, _register_set_state_rpc
from test_unit import FakeEngine, collect_until_segment_end, make_generator
from test_wire_contract import BOUND, OTHER, FakeRoom

STATE_CODES = {"idle": STATE_IDLE, "listening": STATE_LISTENING, "thinking": STATE_THINKING}


async def settle(predicate, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not met within timeout")


def tone_samples(rate: int, seconds: float) -> array:
    total = int(rate * seconds)
    return array(
        "f",
        (0.3 * math.sin(2 * math.pi * 300 * i / rate) for i in range(total)),
    )


class FakeAgentSession:
    """Minimal AgentSession surface the wiring uses: state attrs, on/emit."""

    def __init__(self) -> None:
        self.user_state = "listening"
        self.agent_state = "initializing"
        self._handlers: dict[str, list] = {}

    def on(self, event: str, callback):
        handlers = self._handlers.setdefault(event, [])
        handlers.append(callback)

        def unsubscribe() -> None:
            if callback in handlers:
                handlers.remove(callback)

        return unsubscribe

    def emit_user_state(self, new_state: str) -> None:
        old = self.user_state
        self.user_state = new_state
        for cb in list(self._handlers.get("user_state_changed", [])):
            cb(SimpleNamespace(old_state=old, new_state=new_state))

    def emit_agent_state(self, new_state: str) -> None:
        old = self.agent_state
        self.agent_state = new_state
        for cb in list(self._handlers.get("agent_state_changed", [])):
            cb(SimpleNamespace(old_state=old, new_state=new_state))


def test_helper_command_numbers_free_six_for_state() -> None:
    assert CMD_STATE == 6
    assert CMD_SHUTDOWN == 11


def test_subprocess_engine_sends_state_command_bytes() -> None:
    class FakeStdin:
        def __init__(self) -> None:
            self.data = bytearray()

        def write(self, chunk: bytes) -> None:
            self.data.extend(chunk)

        def flush(self) -> None:
            pass

    stdin = FakeStdin()
    engine = object.__new__(SubprocessEngine)
    engine._lock = threading.Lock()
    engine._closed = False
    engine._proc = SimpleNamespace(stdin=stdin, poll=lambda: None)

    for name, code in STATE_CODES.items():
        stdin.data.clear()
        engine.set_state(code)
        assert bytes(stdin.data) == _HEADER.pack(CMD_STATE, 1) + bytes([code]), name

    with pytest.raises(ValueError, match="unknown avatar state code"):
        engine.set_state(3)


def test_generator_set_state_sends_codes_and_rejects_unknown() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            gen.set_state("listening")
            await settle(lambda: fake.states == [STATE_LISTENING])
            gen.set_state("thinking")
            await settle(lambda: fake.states == [STATE_LISTENING, STATE_THINKING])
            gen.set_state("idle")
            await settle(
                lambda: fake.states == [STATE_LISTENING, STATE_THINKING, STATE_IDLE]
            )
            assert gen.current_state == "idle"
            with pytest.raises(ValueError, match="unknown avatar state"):
                gen.set_state("bogus")  # type: ignore[arg-type]
            await asyncio.sleep(0.05)
            assert fake.states == [STATE_LISTENING, STATE_THINKING, STATE_IDLE]
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_speech_wins_listening_is_deferred_until_segment_ends() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            await gen.push_pcm(tone_samples(16000, 0.12), 16000)
            gen.set_state("listening")
            await asyncio.sleep(0.05)
            assert STATE_LISTENING not in fake.states
            assert gen._sent_state == "idle"

            await gen.flush_segment()
            await collect_until_segment_end(gen.__aiter__())
            await settle(lambda: fake.states and fake.states[-1] == STATE_LISTENING)
            assert fake.states == [STATE_LISTENING]
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_agents_events_wire_user_speaking_and_agent_thinking() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        session = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused")
        )
        session._generator = gen
        agent_session = FakeAgentSession()
        try:
            session._wire_agent_state_events(agent_session)
            await asyncio.sleep(0.02)
            assert fake.states == []

            agent_session.emit_user_state("speaking")
            await settle(lambda: fake.states == [STATE_LISTENING])

            agent_session.emit_agent_state("thinking")
            await asyncio.sleep(0.05)
            assert fake.states == [STATE_LISTENING]

            agent_session.emit_user_state("listening")
            await settle(lambda: fake.states == [STATE_LISTENING, STATE_THINKING])

            agent_session.emit_agent_state("speaking")
            await settle(
                lambda: fake.states == [STATE_LISTENING, STATE_THINKING, STATE_IDLE]
            )

            session._unwire_agent_state_events()
            agent_session.emit_user_state("speaking")
            await asyncio.sleep(0.05)
            assert fake.states == [STATE_LISTENING, STATE_THINKING, STATE_IDLE]
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_agents_wiring_speech_wins_while_avatar_speaks() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        session = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused")
        )
        session._generator = gen
        agent_session = FakeAgentSession()
        try:
            session._wire_agent_state_events(agent_session)
            await gen.push_pcm(tone_samples(16000, 0.12), 16000)
            agent_session.emit_user_state("speaking")
            await asyncio.sleep(0.05)
            assert STATE_LISTENING not in fake.states

            await gen.flush_segment()
            await collect_until_segment_end(gen.__aiter__())
            await settle(lambda: fake.states and fake.states[-1] == STATE_LISTENING)
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_session_and_worker_set_state_require_start() -> None:
    session = LingospeakAvatarSession(LingospeakAvatarConfig(avatar_package="unused"))
    with pytest.raises(RuntimeError, match="not started"):
        session.set_state("listening")
    worker = AvatarWorker(
        LingospeakAvatarConfig(avatar_package="unused", sender_identity=BOUND)
    )
    with pytest.raises(RuntimeError, match="not started"):
        worker.set_state("listening")


def test_set_state_rpc_accepts_only_bound_sender_and_known_states() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        config = LingospeakAvatarConfig(
            avatar_package="unused", sender_identity=BOUND
        )
        gen = make_generator(fake, sender_identity=BOUND)
        room = FakeRoom()
        try:
            _register_set_state_rpc(room, config, gen)
            handler = room.local_participant.rpc_handlers[RPC_SET_STATE]

            unbound = SimpleNamespace(caller_identity=OTHER, payload="listening")
            bound = SimpleNamespace(caller_identity=BOUND, payload="listening")
            unknown = SimpleNamespace(caller_identity=BOUND, payload="bogus")
            empty = SimpleNamespace(caller_identity=BOUND, payload="")

            assert handler(unbound) == "reject"
            assert handler(unknown) == "reject"
            assert handler(empty) == "reject"
            await asyncio.sleep(0.05)
            assert fake.states == []

            assert handler(bound) == "ok"
            await settle(lambda: fake.states == [STATE_LISTENING])

            thinking = SimpleNamespace(caller_identity=BOUND, payload="thinking")
            assert handler(thinking) == "ok"
            await settle(lambda: fake.states == [STATE_LISTENING, STATE_THINKING])
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_make_runner_registers_the_set_state_rpc() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        config = LingospeakAvatarConfig(
            avatar_package="unused", sender_identity=BOUND
        )
        room = FakeRoom()
        runner, receiver, gen = _make_runner(room, config, engine=fake)
        try:
            handler = room.local_participant.rpc_handlers[RPC_SET_STATE]
            bound = SimpleNamespace(caller_identity=BOUND, payload="thinking")
            assert handler(bound) == "ok"
            await settle(lambda: fake.states == [STATE_THINKING])
            assert runner is not None
        finally:
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())
