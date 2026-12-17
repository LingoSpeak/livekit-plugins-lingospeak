"""P1.7 listening-state contract tests against a fake engine.

Pins the helper bytes for `set_state`, the Agents-mode auto-wiring from
user/agent state events, the bound-sender-only `lingospeak.set_state`
RPC, and speech-wins ordering (never listening while speaking).
"""

from __future__ import annotations

import asyncio
import math
import os
import sys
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
    MIN_HELPER_VERSION_FOR_STATE,
    STATE_IDLE,
    STATE_LISTENING,
    STATE_THINKING,
    SubprocessEngine,
    _HEADER,
    _parse_version_tuple,
)
from livekit.plugins.lingospeak.avatar import (
    _BoundedDataStreamAudioReceiver,
    _make_runner,
    _register_set_state_rpc,
)
from test_unit import FakeEngine, collect_until_segment_end, make_generator
from test_wire_contract import AVATAR, BOUND, OTHER, FakeRoom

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
        # Real AgentSession contract (livekit-agents 1.9.2): on()
        # returns the callback itself; off() unregisters it.
        self._handlers.setdefault(event, []).append(callback)
        return callback

    def off(self, event: str, callback) -> None:
        handlers = self._handlers.get(event, [])
        if callback in handlers:
            handlers.remove(callback)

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
    import os

    read_fd, write_fd = os.pipe()
    try:
        os.set_blocking(read_fd, False)

        class FakeStdin:
            def fileno(self) -> int:
                return write_fd

        stdin = FakeStdin()
        engine = object.__new__(SubprocessEngine)
        engine._lock = threading.Lock()
        engine._closed = False
        engine._broken = False
        engine._io_timeout = 10.0
        engine._state_supported = True
        engine._warned_legacy_state = False
        engine.helper_version = "0.2.10"
        engine._proc = SimpleNamespace(stdin=stdin, poll=lambda: None)

        for name, code in STATE_CODES.items():
            engine.set_state(code)
            assert os.read(read_fd, 4096) == _HEADER.pack(CMD_STATE, 1) + bytes([code]), name

        with pytest.raises(ValueError, match="unknown avatar state code"):
            engine.set_state(3)
    finally:
        os.close(read_fd)
        os.close(write_fd)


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


class FakeSenderParticipant:
    """Bound agent participant recording `perform_rpc` calls."""

    def __init__(self) -> None:
        self.identity = BOUND
        self.rpc_handlers: dict = {}
        self.calls: list[tuple[str, str, str]] = []
        self.fail_next = 0

    def register_rpc_method(self, method: str, handler) -> None:
        self.rpc_handlers[method] = handler

    def unregister_rpc_method(self, method: str) -> None:
        self.rpc_handlers.pop(method, None)

    async def perform_rpc(self, *, destination_identity, method, payload, response_timeout=None):
        self.calls.append((destination_identity, method, payload))
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError("rpc unavailable")
        return "ok"


class FakeSenderRoom(FakeRoom):
    def __init__(self) -> None:
        super().__init__(connected=False)
        self.local_participant = FakeSenderParticipant()


def test_datastream_sender_wires_agent_state_to_set_state_rpc() -> None:
    async def scenario() -> None:
        agent_session = FakeAgentSession()
        room = FakeSenderRoom()
        avatar = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused")
        )
        avatar.create_audio_output(room)
        avatar.attach_to_agent_session(agent_session, room)
        with pytest.raises(RuntimeError, match="already attached"):
            avatar.attach_to_agent_session(agent_session, room)
        await asyncio.sleep(0.02)
        # Initial wired state is idle, the worker default: no RPC sent.
        assert room.local_participant.calls == []

        agent_session.emit_user_state("speaking")
        await settle(
            lambda: room.local_participant.calls
            == [(AVATAR, RPC_SET_STATE, "listening")]
        )

        # Listening wins over agent thinking; unchanged state is not resent.
        agent_session.emit_agent_state("thinking")
        await asyncio.sleep(0.05)
        assert room.local_participant.calls == [(AVATAR, RPC_SET_STATE, "listening")]

        agent_session.emit_user_state("listening")
        await settle(
            lambda: room.local_participant.calls[-1]
            == (AVATAR, RPC_SET_STATE, "thinking")
        )
        agent_session.emit_agent_state("speaking")
        await settle(
            lambda: room.local_participant.calls[-1] == (AVATAR, RPC_SET_STATE, "idle")
        )

        # A failed RPC is not raised and not marked sent; the next state
        # change retries the still-desired listening state.
        room.local_participant.fail_next = 1
        agent_session.emit_user_state("speaking")
        await settle(lambda: len(room.local_participant.calls) == 4)
        await asyncio.sleep(0.05)
        assert avatar._sender_sent_state == "idle"
        agent_session.emit_agent_state("thinking")
        await settle(lambda: avatar._sender_sent_state == "listening")
        assert room.local_participant.calls[-2:] == [
            (AVATAR, RPC_SET_STATE, "listening"),
            (AVATAR, RPC_SET_STATE, "listening"),
        ]

        # Hand-driven set_state sends the same RPC, deduplicated.
        avatar.set_state("thinking")
        await settle(lambda: avatar._sender_sent_state == "thinking")
        calls_after_manual = list(room.local_participant.calls)
        avatar.set_state("thinking")
        await asyncio.sleep(0.05)
        assert room.local_participant.calls == calls_after_manual
        with pytest.raises(ValueError, match="unknown avatar state"):
            avatar.set_state("bogus")  # type: ignore[arg-type]

        avatar.detach_from_agent_session()
        agent_session.emit_user_state("listening")
        await asyncio.sleep(0.05)
        assert room.local_participant.calls == calls_after_manual

    asyncio.run(scenario())


def test_detach_unregisters_handlers_from_real_agent_session() -> None:
    from livekit.agents.voice.agent_session import AgentSession

    async def scenario() -> None:
        agent_session = AgentSession()
        room = FakeSenderRoom()
        avatar = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused")
        )
        avatar.attach_to_agent_session(agent_session, room)
        for event in ("user_state_changed", "agent_state_changed"):
            assert len(agent_session._events.get(event, {})) == 1
        agent_session.emit(
            "user_state_changed", SimpleNamespace(new_state="speaking")
        )
        assert avatar._user_state == "speaking"

        avatar.detach_from_agent_session()
        for event in ("user_state_changed", "agent_state_changed"):
            assert agent_session._events.get(event, {}) == {}
        agent_session.emit(
            "user_state_changed", SimpleNamespace(new_state="listening")
        )
        assert avatar._user_state == "speaking"
        avatar.detach_from_agent_session()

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
            assert isinstance(receiver, _BoundedDataStreamAudioReceiver)
        finally:
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())


FAKE_HELPER = '''
import struct, sys
pkg = sys.argv[sys.argv.index("--package") + 1]
payload = open(pkg + ".ready", "rb").read()
out = sys.stdout.buffer
out.write(struct.pack("<BI", 10, len(payload)) + payload)
out.flush()
log = open(pkg + ".log", "w")
while True:
    header = sys.stdin.buffer.read(5)
    if len(header) < 5:
        break
    kind, length = struct.unpack("<BI", header)
    data = sys.stdin.buffer.read(length) if length else b""
    log.write(f"{kind} {length} {data.hex()}\\n")
    log.flush()
    if kind in (6, 11) and length == 0:
        break
    if kind == 11:
        break
sys.exit(0)
'''


def _fake_helper(tmp_path, ready_payload: bytes):
    script = tmp_path / "fake_helper.py"
    script.write_text("#!" + sys.executable + "\n" + FAKE_HELPER)
    script.chmod(0o755)
    package = tmp_path / "pkg.lsavatar"
    package.write_bytes(b"")
    (tmp_path / "pkg.lsavatar.ready").write_bytes(ready_payload)
    return script, package


def _received(tmp_path) -> list[tuple[int, int, str]]:
    log_path = tmp_path / "pkg.lsavatar.log"
    if not log_path.exists():
        return []
    rows = []
    for line in log_path.read_text().splitlines():
        kind, length, hexdata = line.split(" ", 2) if line.count(" ") >= 2 else (*line.split(" "), "")
        rows.append((int(kind), int(length), hexdata))
    return rows


def test_legacy_helper_gets_no_state_and_empty6_shutdown(tmp_path, caplog) -> None:
    import logging as _logging

    binary, package = _fake_helper(tmp_path, b"")
    engine = SubprocessEngine(binary, package, startup_timeout=5)
    try:
        assert engine.helper_version is None
        with caplog.at_level(_logging.WARNING, logger="livekit.plugins.lingospeak"):
            engine.set_state(STATE_LISTENING)
            engine.set_state(STATE_IDLE)
        warnings = [r for r in caplog.records if "0.2.8" in r.getMessage()]
        assert len(warnings) == 1
    finally:
        engine.close()
    assert _received(tmp_path) == [(6, 0, "")]


def test_old_version_helper_runs_legacy(tmp_path) -> None:
    binary, package = _fake_helper(tmp_path, b'{"v":"0.2.7"}')
    engine = SubprocessEngine(binary, package, startup_timeout=5)
    try:
        assert engine.helper_version == "0.2.7"
        engine.set_state(STATE_LISTENING)
    finally:
        engine.close()
    assert _received(tmp_path) == [(6, 0, "")]


def test_new_helper_with_state_cap_gets_state_and_shutdown11(tmp_path) -> None:
    binary, package = _fake_helper(
        tmp_path, b'{"v":"0.2.10","caps":["state"]}'
    )
    engine = SubprocessEngine(binary, package, startup_timeout=5)
    try:
        assert engine.helper_version == "0.2.10"
        engine.set_state(STATE_LISTENING)
    finally:
        engine.close()
    assert _received(tmp_path) == [(6, 1, "01"), (11, 0, "")]


def test_new_version_without_caps_falls_back_to_version(tmp_path) -> None:
    binary, package = _fake_helper(tmp_path, b'{"v":"0.2.9"}')
    engine = SubprocessEngine(binary, package, startup_timeout=5)
    try:
        engine.set_state(STATE_THINKING)
    finally:
        engine.close()
    assert _received(tmp_path) == [(6, 1, "02"), (11, 0, "")]


def test_caps_without_state_stays_legacy(tmp_path) -> None:
    binary, package = _fake_helper(tmp_path, b'{"v":"0.2.10","caps":[]}')
    engine = SubprocessEngine(binary, package, startup_timeout=5)
    try:
        engine.set_state(STATE_LISTENING)
    finally:
        engine.close()
    assert _received(tmp_path) == [(6, 0, "")]


def required_helper_version() -> tuple[int, int, int]:
    """Minimum helper version the real-helper tests require.

    Single source inside this repo: MIN_HELPER_VERSION_FOR_STATE from
    _engine, the minimum the plugin itself requires for state.
    LINGOSPEAK_HELPER_VERSION may raise that floor, never lower it;
    when set it must parse as MAJOR.MINOR.PATCH, otherwise this fails
    loudly instead of falling through to the floor.
    """
    env = os.environ.get("LINGOSPEAK_HELPER_VERSION")
    if env is None:
        return MIN_HELPER_VERSION_FOR_STATE
    parsed = _parse_version_tuple(env)
    assert parsed is not None, (
        f"LINGOSPEAK_HELPER_VERSION={env!r} is not a helper version "
        "(expected MAJOR.MINOR.PATCH)"
    )
    return max(parsed, MIN_HELPER_VERSION_FOR_STATE)


def assert_helper_at_least_required_version(reported: str | None) -> None:
    """Gate a real helper on the required version: at least the floor must pass.

    A newer helper therefore runs these tests instead of failing an
    equality check against a previous version; an older or unreported
    version fails. This never skips: callers reach it only when a real
    helper is present.
    """
    required = required_helper_version()
    parsed = _parse_version_tuple(reported)
    assert parsed is not None and parsed >= required, (
        f"helper version {reported!r} is below the required helper "
        f"{'.'.join(str(part) for part in required)}"
    )


def test_required_helper_version_env_unparsable_fails_loudly(monkeypatch) -> None:
    # A set-but-unparsable env pin fails; it never falls through to the floor.
    for bad in ("garbage", "0.2", ""):
        monkeypatch.setenv("LINGOSPEAK_HELPER_VERSION", bad)
        with pytest.raises(AssertionError, match="LINGOSPEAK_HELPER_VERSION"):
            required_helper_version()
        with pytest.raises(AssertionError):
            assert_helper_at_least_required_version("9.9.9")


def test_required_helper_version_lower_equal_higher(monkeypatch) -> None:
    monkeypatch.setenv("LINGOSPEAK_HELPER_VERSION", "9.8.7")
    assert required_helper_version() == (9, 8, 7)
    # Lower than the required version fails.
    with pytest.raises(AssertionError):
        assert_helper_at_least_required_version("9.8.6")
    # Equal to, and higher than, the required version pass.
    assert_helper_at_least_required_version("9.8.7")
    assert_helper_at_least_required_version("9.8.8")
    assert_helper_at_least_required_version("10.0.0")
    # Missing and unparsable reported versions fail.
    for reported in (None, "garbage"):
        with pytest.raises(AssertionError):
            assert_helper_at_least_required_version(reported)


def test_required_helper_version_defaults_to_engine_minimum(monkeypatch) -> None:
    monkeypatch.delenv("LINGOSPEAK_HELPER_VERSION", raising=False)
    assert required_helper_version() == MIN_HELPER_VERSION_FOR_STATE
    floor = ".".join(str(part) for part in MIN_HELPER_VERSION_FOR_STATE)
    assert_helper_at_least_required_version(floor)
    above = ".".join(
        str(part)
        for part in (
            MIN_HELPER_VERSION_FOR_STATE[0],
            MIN_HELPER_VERSION_FOR_STATE[1],
            MIN_HELPER_VERSION_FOR_STATE[2] + 1,
        )
    )
    assert_helper_at_least_required_version(above)


def test_required_helper_version_env_never_lowers_floor(monkeypatch) -> None:
    monkeypatch.setenv("LINGOSPEAK_HELPER_VERSION", "0.0.1")
    assert required_helper_version() == MIN_HELPER_VERSION_FOR_STATE


def test_real_helper_ready_bytes_enable_state() -> None:
    """Against a real helper artifact, when provided.

    Set LINGOSPEAK_HELPER_BIN to the downloaded helper binary and
    LINGOSPEAK_AVATAR_PACKAGE to a real avatar package; skipped
    otherwise (CI has neither). When a helper is present this never
    skips on version: it asserts the reported version is at least
    required_helper_version() (see assert_helper_at_least_required_version).
    """
    binary = os.environ.get("LINGOSPEAK_HELPER_BIN")
    package = os.environ.get("LINGOSPEAK_AVATAR_PACKAGE")
    if not binary or not package:
        pytest.skip("LINGOSPEAK_HELPER_BIN / LINGOSPEAK_AVATAR_PACKAGE not set")
    engine = SubprocessEngine(binary, package, startup_timeout=60)
    try:
        assert_helper_at_least_required_version(engine.helper_version)
        assert engine._state_supported
        engine.set_state(STATE_LISTENING)
    finally:
        engine.close()
