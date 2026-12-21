"""Unit tests for the LingoSpeak plugin against a fake engine.

The fake implements the same engine protocol as the helper subprocess, turning fed
40 ms chunks into tagged frames. These tests pin the generator contract (segment
endings, interruption with no stale frames, bounded queue drop-oldest, teardown)
without a Rust binary, an avatar package, or a network.
"""

from __future__ import annotations

import asyncio
import io
import logging
import math
import os
import struct
import sys
import threading
import time
from array import array
from collections import deque
from types import SimpleNamespace

import pytest
from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd

from livekit.plugins.lingospeak import (
    AvatarWorker,
    HttpServiceReporter,
    LeaseGuard,
    LingospeakAvatarConfig,
    LingospeakAvatarSession,
    LingospeakVideoGenerator,
    MeteringSession,
)
import livekit.plugins.lingospeak._engine as _engine_module
from livekit.plugins.lingospeak._engine import (
    CMD_IDLE,
    CMD_POKE,
    MSG_BATCH_END,
    MSG_FRAME,
    EngineError,
    EngineFrame,
    SubprocessEngine,
    _FRAME_HEADER,
    _HEADER,
    _HELPER_STDERR_LOG_BUDGET,
    _HELPER_STDERR_LOG_MAX_CHARS,
    _HELPER_STDERR_LOG_WINDOW_S,
)
from livekit.plugins.lingospeak.avatar import (
    SEGMENT_END_IDLE_GRACE_FRAMES,
    SEGMENT_START_FEED_FRAMES,
    _CodecAvatarRunner,
)
from livekit.plugins.lingospeak._resample import Resampler, float_to_int16_bytes


class FakeEngine:
    """Each fed 40 ms chunk becomes one frame tagged with its index in the first byte."""

    def __init__(self) -> None:
        self.pending = array("f")
        self.rate = 16000
        self.index = 0
        self.flushed = False
        self.flush_count = 0
        self.interrupts = 0
        self.interrupt_presented: list = []
        self.pump_presented: list = []
        self.idle_presented: list = []
        self.helper_version = None
        self.closes = 0
        self.closing_frames: list = []
        self._closing_pending: list = []
        self.broken = False
        self.states: list[int] = []
        self._replies: deque = deque()
        self._current: list | None = None

    def _current_reply(self) -> list:
        if self._current is None:
            self._current = [deque(), False]
            self._replies.append(self._current)
        return self._current

    def feed(self, samples: array, sample_rate: int) -> None:
        self.rate = sample_rate
        self.pending.extend(samples)
        chunk = int(self.rate * 0.04)
        reply = self._current_reply()
        while len(self.pending) >= chunk:
            piece = self.pending[:chunk]
            del self.pending[:chunk]
            reply[0].append(piece)

    def flush_tail(self) -> None:
        self.flushed = True
        self.flush_count += 1
        reply = self._current_reply()
        if self.pending:
            chunk = int(self.rate * 0.04)
            piece = self.pending[:]
            self.pending = array("f")
            piece.extend([0.0] * (chunk - len(piece)))
            reply[0].append(piece)
        reply[1] = True
        self._current = None

    def interrupt(self, presented=None) -> None:
        self.interrupts += 1
        self.interrupt_presented.append(presented)
        self.pending = array("f")
        self.flushed = False
        self._replies.clear()
        self._current = None
        self._closing_pending = list(self.closing_frames)

    def fed_samples(self) -> array:
        """Every sample fed to the current replies, in feed order."""
        out = array("f")
        for chunks, _closed in self._replies:
            for piece in chunks:
                out.extend(piece)
        out.extend(self.pending)
        return out

    def pump_frames(self, presented=None) -> list[EngineFrame]:
        self.pump_presented.append(presented)
        if self._closing_pending:
            batch = self._closing_pending
            self._closing_pending = []
            return batch
        frames: list[EngineFrame] = []
        while self._replies:
            chunks, closed = self._replies[0]
            if not chunks:
                if closed:
                    self._replies.popleft()
                    continue
                break
            piece = chunks.popleft()
            ends = closed and not chunks
            frames.append(self._frame(piece, ends=ends))
            if ends:
                self._replies.popleft()
        if not self._replies:
            self.flushed = False
        return frames

    def _frame(self, piece: array, *, ends: bool) -> EngineFrame:
        frame = EngineFrame(
            bgra=bytes([self.index % 256]) * (512 * 512 * 4),
            width=512,
            height=512,
            audio_rate=self.rate,
            audio=array("f", piece),
            is_speech=any(abs(s) > 0.05 for s in piece),
            ends_reply=ends,
        )
        self.index += 1
        return frame

    def idle_frame(self, presented=None) -> EngineFrame:
        self.idle_presented.append(presented)
        return EngineFrame(
            bgra=bytes([255]) * (512 * 512 * 4),
            width=512,
            height=512,
            audio_rate=16000,
            audio=array("f", [0.0] * 640),
            idle=True,
        )

    def set_state(self, state_code: int) -> None:
        self.states.append(state_code)

    def close(self) -> None:
        self.closes += 1


def make_generator(fake: FakeEngine, **overrides) -> LingospeakVideoGenerator:
    values = {"avatar_package": "unused", "fps": 1000.0}
    values.update(overrides)
    config = LingospeakAvatarConfig(**values)
    return LingospeakVideoGenerator(config, engine=fake)


def tone_frames(rate: int, seconds: float, frame_ms: int = 100):
    per_frame = rate * frame_ms // 1000
    total = int(rate * seconds)
    sent = 0
    while sent < total:
        n = min(per_frame, total - sent)
        samples = array(
            "f",
            (0.3 * math.sin(2 * math.pi * 300 * (sent + i) / rate) for i in range(n)),
        )
        yield rtc.AudioFrame(float_to_int16_bytes(samples), rate, 1, n)
        sent += n


async def collect_until_segment_end(agen, limit: int = 500):
    items = []
    async for item in agen:
        items.append(item)
        if isinstance(item, AudioSegmentEnd):
            return items
        if len(items) > limit:
            raise AssertionError(f"segment never ended after {limit} items")
    raise AssertionError("generator ended before its segment end")


async def aclose_quietly(agen) -> None:
    try:
        await agen.aclose()
    except Exception:
        pass

def test_segment_ends_when_pump_drains_before_flush_arrives():
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(24000, 0.4):
                await gen.push_audio(frame)
            drained = 0
            while drained < 20:
                item = await asyncio.wait_for(agen.__anext__(), timeout=10)
                assert not isinstance(item, AudioSegmentEnd)
                drained += 1
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            items = await collect_until_segment_end(agen, limit=300)
            assert isinstance(items[-1], AudioSegmentEnd)
            assert items[-1].interrupted is False
        finally:
            await gen.aclose()

    asyncio.run(scenario())

def test_segment_ends_when_idle_draws_fail_after_drain():
    class FailingIdleEngine(FakeEngine):
        def idle_frame(self, presented=None) -> EngineFrame:
            raise EngineError("idle draw timed out")

    async def scenario() -> None:
        fake = FailingIdleEngine()
        gen = make_generator(fake)
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(24000, 0.4):
                await gen.push_audio(frame)
            drained = 0
            while drained < 20:
                item = await asyncio.wait_for(agen.__anext__(), timeout=10)
                assert not isinstance(item, AudioSegmentEnd)
                drained += 1
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            items = await collect_until_segment_end(agen, limit=60)
            assert isinstance(items[-1], AudioSegmentEnd)
            assert items[-1].interrupted is False
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_no_clean_segment_end_when_idle_draws_fail_with_no_audio():
    class IdleThenFailingEngine(FakeEngine):
        def __init__(self):
            super().__init__()
            self.idle_calls = 0

        def idle_frame(self, presented=None) -> EngineFrame:
            self.idle_calls += 1
            if self.idle_calls <= 5:
                return super().idle_frame(presented)
            raise EngineError("idle draw timed out")

    async def scenario() -> None:
        gen = make_generator(IdleThenFailingEngine())
        agen = gen.__aiter__()
        ends = []
        try:
            for _ in range(120):
                try:
                    item = await asyncio.wait_for(agen.__anext__(), timeout=10)
                except (StopAsyncIteration, asyncio.TimeoutError):
                    break
                if isinstance(item, AudioSegmentEnd):
                    ends.append(item)
                    break
        finally:
            await gen.aclose()
        assert all(item.interrupted for item in ends)

    asyncio.run(scenario())


def test_a_segment_yields_paired_frames_then_a_clean_segment_end():
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            for frame in tone_frames(24000, 1.0):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            items = await collect_until_segment_end(gen.__aiter__())
            videos = [i for i in items if isinstance(i, rtc.VideoFrame)]
            audios = [i for i in items if isinstance(i, rtc.AudioFrame)]
            assert len(videos) == 25
            assert sum(a.samples_per_channel for a in audios) == 48000
            assert all(a.sample_rate == 48000 for a in audios)
            end = items[-1]
            assert isinstance(end, AudioSegmentEnd)
            assert end.interrupted is False
            assert fake.flush_count == 1
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_interrupt_leaves_no_stale_frames():
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(24000, 1.0):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            for _ in range(6):
                await agen.__anext__()
            gen.clear_buffer()
            await gen.push_audio(AudioSegmentEnd(interrupted=True))
            rest = []
            while True:
                item = await asyncio.wait_for(agen.__anext__(), timeout=5)
                rest.append(item)
                if isinstance(item, AudioSegmentEnd):
                    break
                if len(rest) > 10:
                    raise AssertionError("stale frames survived the interrupt")
            assert len(rest) == 1
            assert isinstance(rest[0], AudioSegmentEnd)
            assert rest[0].interrupted is True
            assert fake.interrupts >= 1
            assert fake.pump_frames() == []
            idle = await asyncio.wait_for(agen.__anext__(), timeout=5)
            assert isinstance(idle, rtc.VideoFrame)
            assert bytes(idle.data)[0] == 255
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario())


def test_anchored_interrupt_names_the_last_yielded_serial() -> None:
    """With a 0.2.18 helper, a clear interrupts anchored at the last frame
    the generator actually yielded, not the newest pumped one: presentation
    lags the pumped queue, and anchoring at the newest queued picture is
    the diag52 pose jump."""

    async def scenario() -> None:
        fake = FakeEngine()
        fake.helper_version = "0.2.18"
        gen = make_generator(fake)
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(24000, 1.0):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            videos = 0
            while videos < 10:
                item = await asyncio.wait_for(agen.__anext__(), timeout=5)
                if isinstance(item, rtc.VideoFrame):
                    videos += 1
            gen.clear_buffer()
            await asyncio.sleep(0.2)
            assert fake.interrupts >= 1
            assert fake.interrupt_presented[-1] == 9, (
                "the 10th yielded frame carries serial 9 in handout order"
            )
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario())


def test_anchored_helper_drops_the_kept_tail_legacy_preserves_it() -> None:
    """The fade tail a clear would drop is preserved for legacy helpers but
    dropped for anchored ones, whose closing frames anchor at the last
    yielded picture instead. Legacy helpers also get the empty payload."""

    async def scenario(helper_version, expect_preserved: bool) -> None:
        fake = FakeEngine()
        fake.helper_version = helper_version
        gen = make_generator(fake)
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(24000, 0.4):
                await gen.push_audio(frame)
            silent = array("f", [0.0] * 3840)
            await gen.push_audio(
                rtc.AudioFrame(
                    float_to_int16_bytes(silent), 24000, 1, len(silent)
                )
            )
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            await asyncio.wait_for(agen.__anext__(), timeout=5)
            gen.clear_buffer()
            await asyncio.sleep(0.2)
            if expect_preserved:
                assert len(gen._closing_tail) > 0, "legacy helper keeps the tail"
                assert fake.interrupt_presented[-1] is None
            else:
                assert len(gen._closing_tail) == 0, "anchored helper drops the tail"
                assert fake.interrupt_presented[-1] == 0
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario(None, True))
    asyncio.run(scenario("0.2.17", True))
    asyncio.run(scenario("0.2.18", False))


def test_idle_requests_name_the_last_yielded_serial_only_on_0_2_19() -> None:
    """Idle draws anchor at the last yielded picture on 0.2.19+: the first
    idle request after one speech frame names serial 0, the next names the
    first idle frame's serial. Pokes carry the empty payload: a poke's
    idle-fallback frame queues behind buffered speech, so it must fade
    from the newest handed-out picture, not the last yielded one
    (diag54). Helpers older than 0.2.19, 0.2.18 included, get the legacy
    empty payload on both commands even though 0.2.18 already anchors
    interrupts."""

    async def scenario(helper_version, expect_anchored: bool) -> None:
        fake = FakeEngine()
        fake.helper_version = helper_version
        gen = make_generator(fake)
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(24000, 0.04):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            items = await collect_until_segment_end(agen)
            videos = [i for i in items if isinstance(i, rtc.VideoFrame)]
            assert len(videos) == 1
            idles = []
            while len(idles) < 2:
                item = await asyncio.wait_for(agen.__anext__(), timeout=5)
                if isinstance(item, rtc.VideoFrame):
                    idles.append(item)
            assert all(bytes(i.data)[0] == 255 for i in idles)
            if expect_anchored:
                # Index 0 is the loop-start warmup idle draw (nothing
                # yielded yet, so no anchor); it consumes handed-out
                # serial 1 (discarded after tagging), so the direct
                # idles after it anchor at the last yielded serials
                # 0 then 2.
                assert fake.idle_presented[0] is None
                assert fake.idle_presented[1:3] == [0, 2]
                assert fake.pump_presented[0] is None
                assert all(p is None for p in fake.pump_presented)
            else:
                assert fake.idle_presented
                assert all(p is None for p in fake.idle_presented)
                assert all(p is None for p in fake.pump_presented)
                assert all(p is None for p in fake.interrupt_presented)
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario("0.2.19", True))
    asyncio.run(scenario("0.2.18", False))
    asyncio.run(scenario("0.2.17", False))
    asyncio.run(scenario(None, False))


def test_poke_and_idle_carry_the_presented_serial_payload() -> None:
    """The subprocess wire sends the presented serial as 8-byte
    little-endian on CMD_POKE and CMD_IDLE, and the legacy empty payload
    when no serial is given."""
    engine = object.__new__(SubprocessEngine)
    engine._lock = threading.Lock()
    written: list = []
    engine._write_message = lambda kind, payload=b"", deadline=None: written.append((kind, payload))  # type: ignore[method-assign]
    engine._read_message = lambda deadline, phase, bound: (MSG_BATCH_END, b"")  # type: ignore[method-assign]

    assert engine.pump_frames() == []
    assert engine.pump_frames(41) == []

    bgra = bytes(16 * 16 * 4)
    audio = array("f", [0.0] * 640)
    payload = _FRAME_HEADER.pack(16, 16, 16000, 640, 4) + bgra + audio.tobytes()
    messages = iter([(MSG_FRAME, payload), (MSG_BATCH_END, b"")])
    engine._read_message = lambda deadline, phase, bound: next(messages)  # type: ignore[method-assign]
    assert engine.idle_frame(7).idle
    messages = iter([(MSG_FRAME, payload), (MSG_BATCH_END, b"")])
    engine._read_message = lambda deadline, phase, bound: next(messages)  # type: ignore[method-assign]
    assert engine.idle_frame().idle

    assert written == [
        (CMD_POKE, b""),
        (CMD_POKE, struct.pack("<Q", 41)),
        (CMD_IDLE, struct.pack("<Q", 7)),
        (CMD_IDLE, b""),
    ]


def test_queue_cap_bounds_the_burst_without_dropping_speech():
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake, max_queued_frames=5)
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(24000, 1.0):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            items = []
            max_queue = 0
            while True:
                item = await asyncio.wait_for(agen.__anext__(), timeout=5)
                items.append(item)
                max_queue = max(max_queue, len(gen._queue))
                if isinstance(item, AudioSegmentEnd):
                    break
            videos = [i for i in items if isinstance(i, rtc.VideoFrame)]
            assert [bytes(v.data)[0] for v in videos] == list(range(25))
            assert gen.stats["frames_dropped"] == 0
            assert max_queue <= 5
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario())


def test_teardown_releases_the_engine_once_and_closes_the_iterator():
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        await gen.aclose()
        await gen.aclose()
        assert fake.closes == 1
        await gen.push_audio(
            rtc.AudioFrame(float_to_int16_bytes(array("f", [0.1] * 480)), 48000, 1, 480)
        )
        items = [item async for item in gen.__aiter__()]
        assert items == []

    asyncio.run(scenario())


def test_generator_aclose_shuts_executor_when_metering_close_raises():
    async def scenario() -> None:
        gen = make_generator(FakeEngine())

        class FailingMetering:
            async def aclose(self) -> None:
                raise KeyboardInterrupt

        gen.metering = FailingMetering()
        with pytest.raises(KeyboardInterrupt):
            await gen.aclose()
        with pytest.raises(RuntimeError, match="cannot schedule new futures after shutdown"):
            gen._executor.submit(lambda: None)

    asyncio.run(scenario())


def test_avatar_worker_aclose_attempts_every_release_step():
    closed: list[str] = []

    class FakeRunner:
        async def aclose(self) -> None:
            closed.append("runner")
            raise RuntimeError("runner failed")

    class FakeGenerator:
        async def aclose(self) -> None:
            closed.append("generator")

    class FakeRoom:
        def isconnected(self) -> bool:
            return True

        async def disconnect(self) -> None:
            closed.append("room")

    async def scenario() -> None:
        worker = AvatarWorker(SimpleNamespace())
        worker._runner = FakeRunner()
        worker._generator = FakeGenerator()
        worker._room = FakeRoom()
        with pytest.raises(RuntimeError, match="runner failed"):
            await worker.aclose()
        assert closed == ["runner", "generator", "room"]
        assert worker._runner is None
        assert worker._generator is None
        assert worker._room is None
        await worker.aclose()

    asyncio.run(scenario())


def test_resampler_exact_ratios_and_tail():
    ramp16 = array("f", (i / 640 for i in range(640)))
    resampler = Resampler(16000, 48000)
    out = resampler.process(ramp16)
    out.extend(resampler.finish())
    assert len(out) == 1920
    assert out[0] == pytest.approx(0.0)
    assert out[3] == pytest.approx(1 / 640)
    assert out[-1] == pytest.approx(639 / 640)

    ramp24 = array("f", (i / 960 for i in range(960)))
    resampler24 = Resampler(24000, 48000)
    out24 = resampler24.process(ramp24)
    out24.extend(resampler24.finish())
    assert len(out24) == 1920
    assert out24[1] == pytest.approx(0.5 / 960)
    assert out24[-1] == pytest.approx(959 / 960)

    passthrough = Resampler(48000, 48000)
    assert passthrough.process(array("f", [0.25])) == array("f", [0.25])
    assert passthrough.finish() == array("f")


def test_session_start_requires_configured_room_credentials(monkeypatch):
    monkeypatch.delenv("LIVEKIT_URL", raising=False)
    monkeypatch.delenv("LIVEKIT_TOKEN", raising=False)

    class FakeRoom:
        def isconnected(self):
            return False

        def on(self, *args):
            pass

        def off(self, *args):
            pass

        local_participant = SimpleNamespace(identity="agent-1")

    class FakeAgentSession:
        def on(self, *args):
            pass

        def off(self, *args):
            pass

    async def scenario() -> None:
        session = LingospeakAvatarSession(LingospeakAvatarConfig(avatar_package="unused"))
        assert session.avatar_identity == "lingospeak-avatar"
        assert session.provider == "lingospeak"
        try:
            with pytest.raises(ValueError, match="never"):
                await session.start(FakeAgentSession(), FakeRoom())
        finally:
            await session.aclose()

    asyncio.run(scenario())


def test_config_reads_only_named_environment_variables(monkeypatch):
    monkeypatch.setenv("LIVEKIT_URL", "wss://example.invalid")
    monkeypatch.setenv("LIVEKIT_TOKEN", "test-token-value")
    config = LingospeakAvatarConfig(avatar_package="unused")
    assert config.resolved_url() == "wss://example.invalid"
    assert config.resolved_token() == "test-token-value"
    explicit = LingospeakAvatarConfig(avatar_package="unused", url="wss://other.invalid")
    assert explicit.resolved_url() == "wss://other.invalid"


def test_subprocess_engine_refuses_a_binary_that_exits_before_ready():
    with pytest.raises(EngineError, match="exited before ready"):
        SubprocessEngine("/usr/bin/false", "unused.lsavatar")

    with pytest.raises(EngineError, match="cannot start"):
        SubprocessEngine("/nonexistent/lingospeak-avatar-helper", "unused.lsavatar")


def _make_stderr_engine(payload: bytes) -> SubprocessEngine:
    engine = object.__new__(SubprocessEngine)
    engine._proc = SimpleNamespace(stderr=io.BytesIO(payload))
    engine._stderr_lines = deque(maxlen=50)
    engine._stderr_log_window_start = time.monotonic()
    engine._stderr_log_count = 0
    engine._stderr_log_suppressed = 0
    return engine


def test_helper_stderr_lines_forward_to_plugin_log_at_info_capped(caplog) -> None:
    """Anchor decision lines reach the plugin logger at INFO, each
    capped, blank lines skipped, and the error tail keeps the lines."""
    anchor = "avatar-anchor kind=interrupt serial=7 outcome=miss anchor=none"
    long_line = "avatar-anchor kind=idle serial=1 outcome=hit " + "x" * 2000
    payload = f"{anchor}\n{long_line}\n\n".encode()
    engine = _make_stderr_engine(payload)

    with caplog.at_level(logging.INFO, logger="livekit.plugins.lingospeak"):
        engine._drain_stderr()

    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert len(infos) == 2
    assert any(anchor in message for message in infos)
    capped = [message for message in infos if "kind=idle" in message]
    assert len(capped) == 1
    assert capped[0].endswith("[truncated]")
    assert "x" * 600 not in capped[0]
    assert (
        len(capped[0])
        <= len("lingospeak helper stderr: ")
        + _HELPER_STDERR_LOG_MAX_CHARS
        + len("…[truncated]")
    )
    tail = engine._stderr_tail()
    assert anchor in tail
    assert long_line[:60] in tail


def test_helper_stderr_forwarding_is_rate_limited_with_summary(caplog) -> None:
    """Over-budget lines in one window are suppressed and counted, then
    summarized once when the next window opens; the tail is unaffected."""
    overflow = 40
    lines = "".join(
        f"helper stderr line {i}\n" for i in range(_HELPER_STDERR_LOG_BUDGET + overflow)
    )
    engine = _make_stderr_engine(lines.encode())

    with caplog.at_level(logging.INFO, logger="livekit.plugins.lingospeak"):
        engine._drain_stderr()

    forwarded = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and "helper stderr line " in r.getMessage()
    ]
    assert len(forwarded) == _HELPER_STDERR_LOG_BUDGET
    assert engine._stderr_log_suppressed == overflow
    assert f"helper stderr line {_HELPER_STDERR_LOG_BUDGET + overflow - 1}" in (
        engine._stderr_tail()
    )

    caplog.clear()
    engine._proc.stderr = io.BytesIO(
        b"avatar-anchor kind=idle serial=9 outcome=hit anchor=9\n"
    )
    engine._stderr_log_window_start -= _HELPER_STDERR_LOG_WINDOW_S + 1
    with caplog.at_level(logging.INFO, logger="livekit.plugins.lingospeak"):
        engine._drain_stderr()

    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any(f"suppressed {overflow} lines" in message for message in messages)
    assert any(
        "avatar-anchor kind=idle serial=9 outcome=hit anchor=9" in message
        for message in messages
    )
    assert engine._stderr_log_suppressed == 0
_FAKE_HELPER = '''
import os, signal, struct, sys, time
HEADER = struct.Struct("<BI")
FRAME_HDR = struct.Struct("<IIIIB")
inp, out = sys.stdin.buffer, sys.stdout.buffer
def send(kind, payload=b""):
    out.write(HEADER.pack(kind, len(payload)) + payload); out.flush()
def read_exact(n):
    buf = b""
    while len(buf) < n:
        chunk = inp.read(n - len(buf))
        if not chunk: return None
        buf += chunk
    return buf
def idle_payload():
    w = h = 4; count = 640
    return FRAME_HDR.pack(w, h, 16000, count, 4) + bytes(w*h*4) + b"\\x00" * (count*4)
send(10)
while True:
    hdr = read_exact(HEADER.size)
    if hdr is None: break
    kind, length = HEADER.unpack(hdr)
    if length: read_exact(length)
    if kind == 6: break
    if kind == 4:
        mode = os.environ.get("LINGOSPEAK_FAKE_HELPER_MODE")
        if mode == "wedge_ignore_term":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            while True: time.sleep(3600)
        if mode == "wedge":
            while True: time.sleep(3600)
        send(8)
    elif kind == 5:
        send(7, idle_payload()); send(8)
'''


def _write_fake_helper(tmp_path) -> str:
    helper = tmp_path / "fake_helper.py"
    helper.write_text(f"#!{sys.executable}\n" + _FAKE_HELPER)
    helper.chmod(0o755)
    return str(helper)


def _reap_helper(engine) -> None:
    proc = engine._proc
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=5)


def test_subprocess_engine_pump_times_out_when_helper_never_answers(tmp_path, monkeypatch):
    monkeypatch.setenv("LINGOSPEAK_FAKE_HELPER_MODE", "wedge")
    engine = SubprocessEngine(_write_fake_helper(tmp_path), "unused.lsavatar", io_timeout=0.5)
    try:
        start = time.monotonic()
        with pytest.raises(EngineError, match="timed out"):
            engine.pump_frames()
        elapsed = time.monotonic() - start
        assert 0.4 <= elapsed < 2.0
        start = time.monotonic()
        with pytest.raises(EngineError):
            engine.feed(array("f", [0.0] * 640), 16000)
        assert time.monotonic() - start < 1.0
        start = time.monotonic()
        engine.close()
        assert time.monotonic() - start < 8.0
        assert engine._proc.poll() is not None
    finally:
        engine.close()
        _reap_helper(engine)


def test_subprocess_engine_close_kills_helper_that_ignores_sigterm(tmp_path, monkeypatch):
    monkeypatch.setenv("LINGOSPEAK_FAKE_HELPER_MODE", "wedge_ignore_term")
    engine = SubprocessEngine(_write_fake_helper(tmp_path), "unused.lsavatar", io_timeout=0.5)
    try:
        start = time.monotonic()
        with pytest.raises(EngineError, match="timed out"):
            engine.pump_frames()
        assert time.monotonic() - start < 2.0
        start = time.monotonic()
        engine.close()
        assert time.monotonic() - start < 8.0
        assert engine._proc.poll() is not None
    finally:
        engine.close()
        _reap_helper(engine)


def test_subprocess_engine_roundtrip_with_answering_helper(tmp_path, monkeypatch):
    monkeypatch.setenv("LINGOSPEAK_FAKE_HELPER_MODE", "ok")
    engine = SubprocessEngine(_write_fake_helper(tmp_path), "unused.lsavatar", io_timeout=5.0)
    try:
        engine.feed(array("f", [0.0] * 640), 16000)
        assert engine.pump_frames() == []
        frame = engine.idle_frame()
        assert frame.idle and frame.width == 4
    finally:
        engine.close()


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


def _pipe_engine(monkeypatch, select_fn, *, io_timeout: float = 10.0):
    """A SubprocessEngine over real pipe fds, driven by a fake clock and select.

    ``select_fn(clock, rlist, wlist, timeout)`` is scripted by each test and
    returns the ``(readable, writable, exceptional)`` triple; the recorded
    select timeouts are the simulated waits, so no test sleeps in real time.
    Returns ``(engine, clock, timeouts, fds)``; the caller closes the fds.
    """
    stdin_read, stdin_write = os.pipe()
    stdout_read, stdout_write = os.pipe()
    clock = _FakeClock()
    timeouts: list = []

    def recording_select(rlist, wlist, _xlist, timeout=None):
        timeouts.append(timeout)
        return select_fn(clock, rlist, wlist, timeout)

    monkeypatch.setattr(
        _engine_module, "time", SimpleNamespace(monotonic=clock.monotonic)
    )
    monkeypatch.setattr(
        _engine_module, "select", SimpleNamespace(select=recording_select)
    )
    engine = object.__new__(SubprocessEngine)
    engine._lock = threading.Lock()
    engine._closed = False
    engine._broken = False
    engine._io_timeout = io_timeout
    engine._stderr_lines = deque(maxlen=50)
    engine.helper_version = None
    engine._state_supported = False
    engine._warned_legacy_state = False
    engine._proc = SimpleNamespace(
        stdin=SimpleNamespace(fileno=lambda: stdin_write),
        stdout=SimpleNamespace(fileno=lambda: stdout_read),
        poll=lambda: None,
    )
    return engine, clock, timeouts, (stdin_read, stdin_write, stdout_read, stdout_write)


def _close_pipe_fds(fds) -> None:
    for fd in fds:
        os.close(fd)


@pytest.mark.parametrize("op,cmd", [("pump_frames", CMD_POKE), ("idle_frame", CMD_IDLE)])
def test_poke_and_idle_deadline_covers_write_plus_read(monkeypatch, op, cmd):
    """One deadline per op: a slow write eats the budget, the read gets the rest.

    The write select advances the fake clock 6 s (of the 10 s io_timeout) and
    reports writable; the read select then reports nothing, as a select that
    waited out its timeout would. The engine must ask select for the remaining
    4 s of the same deadline, not a fresh 10 s — a stalled read after the slow
    write still fails within the 10 s bound.
    """

    def select_fn(clock, rlist, wlist, timeout):
        if wlist:
            clock.now += 6.0
            return [], list(wlist), []
        return [], [], []

    engine, clock, timeouts, fds = _pipe_engine(monkeypatch, select_fn)
    try:
        with pytest.raises(
            EngineError,
            match="timed out after 10s waiting for a response from the helper",
        ):
            getattr(engine, op)()
        assert engine.broken
        assert timeouts == [10.0, 4.0]
        os.set_blocking(fds[0], False)
        assert os.read(fds[0], 64) == _HEADER.pack(cmd, 0)
    finally:
        _close_pipe_fds(fds)


def test_blocking_write_times_out_naming_write_phase(monkeypatch):
    def select_fn(clock, rlist, wlist, timeout):
        clock.now += timeout or 0.0  # the simulated wait expires in full
        return [], [], []

    engine, clock, timeouts, fds = _pipe_engine(monkeypatch, select_fn, io_timeout=3.0)
    try:
        with pytest.raises(
            EngineError, match="timed out after 3s waiting to write to the helper"
        ):
            engine.feed(array("f", [0.0] * 640), 16000)
        assert engine.broken
        assert timeouts == [3.0]
        assert clock.now == 3.0
    finally:
        _close_pipe_fds(fds)


def test_startup_read_timeout_names_startup_bound(monkeypatch):
    readable_calls = 0

    def select_fn(clock, rlist, wlist, timeout):
        nonlocal readable_calls
        if rlist:
            readable_calls += 1
            # The ready bytes start arriving, then the message stalls.
            return (list(rlist), [], []) if readable_calls == 1 else ([], [], [])
        return [], list(wlist), []

    engine, clock, timeouts, fds = _pipe_engine(monkeypatch, select_fn)
    try:
        with pytest.raises(
            EngineError,
            match="timed out after 60s waiting for the startup ready message",
        ):
            engine._await_ready(60.0)
        assert timeouts == [0.5, 60.0]
    finally:
        _close_pipe_fds(fds)


def test_oversized_helper_message_length_is_refused_before_allocation(monkeypatch):
    def select_fn(clock, rlist, wlist, timeout):
        return list(rlist), list(wlist), []

    engine, clock, timeouts, fds = _pipe_engine(monkeypatch, select_fn)
    try:
        os.write(fds[3], _HEADER.pack(MSG_FRAME, 0xFFFFFFFF))
        with pytest.raises(EngineError, match="over the .* byte bound"):
            engine.pump_frames()
        assert engine.broken
    finally:
        _close_pipe_fds(fds)


def test_short_helper_frame_payload_is_engine_error_and_breaks_stream(monkeypatch):
    def select_fn(clock, rlist, wlist, timeout):
        return list(rlist), list(wlist), []

    engine, clock, timeouts, fds = _pipe_engine(monkeypatch, select_fn)
    try:
        os.write(fds[3], _HEADER.pack(MSG_FRAME, 3) + b"abc")
        with pytest.raises(EngineError, match="malformed frame"):
            engine.pump_frames()
        assert engine.broken
    finally:
        _close_pipe_fds(fds)


def test_generator_survives_engine_feed_failure():
    class RaisingEngine(FakeEngine):
        def feed(self, samples, sample_rate):
            raise EngineError("helper wedged")

    async def scenario() -> None:
        gen = make_generator(RaisingEngine())
        frame = next(tone_frames(16000, 0.04))
        await gen.push_audio(frame)  # must not raise out of the receiver loop
        items = await asyncio.wait_for(
            collect_until_segment_end(gen.__aiter__()), timeout=5
        )
        assert isinstance(items[-1], AudioSegmentEnd)
        assert items[-1].interrupted is True
        await gen.aclose()

    asyncio.run(scenario())


def test_generator_survives_engine_flush_failure():
    class RaisingFlushEngine(FakeEngine):
        def flush_tail(self):
            raise EngineError("helper wedged on flush")

    async def scenario() -> None:
        gen = make_generator(RaisingFlushEngine())
        await gen.push_audio(next(tone_frames(16000, 0.04)))
        await gen.flush_segment()  # must not raise out of the flush path
        items = await asyncio.wait_for(
            collect_until_segment_end(gen.__aiter__()), timeout=5
        )
        assert isinstance(items[-1], AudioSegmentEnd)
        assert items[-1].interrupted is True
        await gen.aclose()

    asyncio.run(scenario())


def test_generator_survives_buffered_feed_failure_on_flush():
    class RaisingFeedEngine(FakeEngine):
        def feed(self, samples, sample_rate):
            raise EngineError("helper wedged")

    async def scenario() -> None:
        gen = make_generator(RaisingFeedEngine())
        # 20 ms stays buffered (under one 40 ms chunk), so the first feed
        # attempt happens inside the flush, not the push.
        await gen.push_audio(next(tone_frames(16000, 0.02)))
        await gen.flush_segment()  # must not raise out of the flush path
        items = await asyncio.wait_for(
            collect_until_segment_end(gen.__aiter__()), timeout=5
        )
        assert isinstance(items[-1], AudioSegmentEnd)
        assert items[-1].interrupted is True
        await gen.aclose()

    asyncio.run(scenario())


def test_generator_ends_after_broken_idle_failure_without_spinning(caplog):
    class BrokenIdleEngine(FakeEngine):
        def idle_frame(self, presented=None) -> EngineFrame:
            raise EngineError("the helper is broken after a timed-out or failed io operation")

    engine = BrokenIdleEngine()
    engine.broken = True
    gen = make_generator(engine)

    async def scenario() -> None:
        agen = gen.__aiter__()
        try:
            start = time.monotonic()
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(agen.__anext__(), timeout=3)
            assert time.monotonic() - start < 3
        finally:
            await gen.aclose()

    with caplog.at_level(logging.WARNING, logger="livekit.plugins.lingospeak"):
        asyncio.run(scenario())
    records = [r for r in caplog.records if r.name == "livekit.plugins.lingospeak"]
    assert len(records) == 1
    assert "broken" in records[0].getMessage()
    assert gen.stats["engine_errors"] == 1


def test_generator_ends_after_anchored_broken_idle_failure(caplog):
    """An anchored helper (0.2.18+) whose idle draw fails ends the
    generator instead of spinning: no idle frames are presented after
    the failure and exactly one engine error is counted."""

    class AnchoredBrokenIdleEngine(FakeEngine):
        def idle_frame(self, presented=None) -> EngineFrame:
            raise EngineError("the helper is broken after a timed-out or failed io operation")

    engine = AnchoredBrokenIdleEngine()
    engine.broken = True
    engine.helper_version = "0.2.18"
    gen = make_generator(engine)

    async def scenario() -> None:
        agen = gen.__aiter__()
        try:
            start = time.monotonic()
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(agen.__anext__(), timeout=3)
            assert time.monotonic() - start < 3
        finally:
            await gen.aclose()

    with caplog.at_level(logging.WARNING, logger="livekit.plugins.lingospeak"):
        asyncio.run(scenario())
    records = [r for r in caplog.records if r.name == "livekit.plugins.lingospeak"]
    assert len(records) == 1
    assert "broken" in records[0].getMessage()
    assert gen.stats["engine_errors"] == 1
    assert gen.stats["idle_frames"] == 0


def test_generator_recovers_from_transient_idle_failure():
    class FlakyIdleEngine(FakeEngine):
        def __init__(self) -> None:
            super().__init__()
            self.idle_calls = 0

        def idle_frame(self, presented=None) -> EngineFrame:
            self.idle_calls += 1
            if self.idle_calls < 3:
                raise EngineError("transient idle failure")
            return super().idle_frame()

    async def scenario() -> None:
        gen = make_generator(FlakyIdleEngine())
        agen = gen.__aiter__()
        try:
            item = await asyncio.wait_for(agen.__anext__(), timeout=5)
            assert isinstance(item, rtc.VideoFrame)
            assert bytes(item.data)[0] == 255
            # The loop-start warmup idle draw absorbs the first
            # transient failure uncounted (warmth only); the second
            # failure is the loop draw's, counted once, then recovery.
            assert gen.stats["engine_errors"] == 1
            assert gen.stats["idle_frames"] == 1
        finally:
            await gen.aclose()

    asyncio.run(scenario())


import inspect

from livekit.plugins.lingospeak import HostedLease, ReportOutcome


class RecordingReporter:
    """Records reported intervals and acks every report and renewal."""

    def __init__(self) -> None:
        self.intervals = []
        self.raw_reports = []
        self.renewals = []
        self.calls = []

    def _ack(self):
        for kwargs in ({"accepted": True}, {"ok": True}, {"status": "accepted"}):
            try:
                return ReportOutcome(**kwargs)
            except Exception:
                continue
        mapping = {
            "accepted": True,
            "ok": True,
            "success": True,
            "delivered": True,
            "acknowledged": True,
            "acked": True,
            "status": "accepted",
            "outcome": "accepted",
            "result": "accepted",
            "charged_mc": 0,
            "charge_mc": 0,
            "cost_mc": 0,
            "balance_mc": 10**12,
            "remaining_mc": 10**12,
            "remaining_balance_mc": 10**12,
            "balance": 10**12,
            "lease_id": "lease-test-1",
            "epoch": 1,
            "fence": 1,
            "expires_at_unix_ms": 4102444800000,
            "stop_after_ms": 3600000,
        }
        kwargs = {}
        try:
            parameters = inspect.signature(ReportOutcome).parameters
        except (TypeError, ValueError):
            parameters = {}
        for name, parameter in parameters.items():
            if parameter.kind in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            ):
                continue
            if name in mapping:
                kwargs[name] = mapping[name]
            elif parameter.default is inspect.Parameter.empty:
                kwargs[name] = 0
        try:
            return ReportOutcome(**kwargs)
        except Exception:
            pass
        lease = SimpleNamespace(**mapping)
        return SimpleNamespace(
            **mapping,
            lease=lease,
            room="room-test",
            session_id="session-test",
            worker_id="worker-test",
            dispatch_job_id="job-test",
            rate_revision=1,
        )

    def _envelope(self, value):
        if isinstance(value, dict):
            for key in ("interval", "envelope", "body", "payload"):
                nested = self._envelope(value.get(key)) if key in value else None
                if nested is not None:
                    return nested
            return dict(value)
        for name in ("to_dict", "as_dict", "dict"):
            method = getattr(value, name, None)
            if callable(method):
                try:
                    result = method()
                except Exception:
                    continue
                if isinstance(result, dict):
                    return result
        for name in ("envelope", "body", "interval"):
            attr = getattr(value, name, None)
            if isinstance(attr, dict):
                return dict(attr)
        asdict = getattr(value, "_asdict", None)
        if callable(asdict):
            try:
                result = asdict()
            except Exception:
                result = None
            if isinstance(result, dict):
                return result
        fields = (
            "lease_id",
            "epoch",
            "fence",
            "seq",
            "served_ms",
            "speaking_ms",
            "worker_id",
            "room",
            "dispatch_job_id",
            "rate_revision",
            "occurred_at_ms",
            "monotonic_ms",
            "final",
            "charged_mc",
        )
        collected = {name: getattr(value, name) for name in fields if hasattr(value, name)}
        if collected:
            return collected
        try:
            values = vars(value)
        except TypeError:
            return None
        if isinstance(values, dict) and values:
            return dict(values)
        return None

    def _record(self, name, args, kwargs):
        self.calls.append((name, args, kwargs))
        if name == "report":
            self.raw_reports.append((args, kwargs))
        if name in ("renew", "renew_lease"):
            self.renewals.append((args, kwargs))
        candidates = list(args) + list(kwargs.values())
        for candidate in candidates:
            envelope = self._envelope(candidate)
            if envelope is not None and ("served_ms" in envelope or "seq" in envelope):
                self.intervals.append(envelope)
                break

    async def report(self, *args, **kwargs):
        self._record("report", args, kwargs)
        return self._ack()

    async def renew(self, *args, **kwargs):
        self._record("renew", args, kwargs)
        return self._ack()

    async def renew_lease(self, *args, **kwargs):
        self._record("renew_lease", args, kwargs)
        return self._ack()

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        async def _recorded_call(*args, **kwargs):
            self._record(name, args, kwargs)
            return self._ack()

        return _recorded_call


class TestHostedMetering:
    """Hosted metering integration against a fake engine and a recording reporter."""

    @staticmethod
    def _clear_env(monkeypatch) -> None:
        for name in (
            "LINGOSPEAK_HOSTED_BILLING",
            "LINGOSPEAK_HOSTED_LEASE_JSON",
            "LINGOSPEAK_BILLING_SERVICE_URL",
            "LINGOSPEAK_SERVICE_TOKEN",
        ):
            monkeypatch.delenv(name, raising=False)

    @staticmethod
    def _lease_dict(**overrides):
        payload = {
            "lease_id": "lease-test-1",
            "epoch": 1,
            "fence": 1,
            "room": "room-test",
            "session_id": "session-test",
            "worker_id": "worker-test",
            "dispatch_job_id": "job-test",
            "rate_revision": 1,
            "expires_at_unix_ms": 4102444800000,
            "stop_after_ms": 60000,
        }
        payload.update(overrides)
        return payload

    @staticmethod
    def _lease(**overrides) -> HostedLease:
        return HostedLease.from_dict(TestHostedMetering._lease_dict(**overrides))

    @staticmethod
    def _metered_generator(fake, reporter, **config_overrides):
        config_overrides.setdefault("fps", 50.0)
        config_overrides.setdefault("interval_reporter", reporter)
        config = LingospeakAvatarConfig(
            avatar_package="unused",
            hosted_billing=True,
            **config_overrides,
        )
        return LingospeakVideoGenerator(config, engine=fake)

    @staticmethod
    def _stat(session, name):
        stats = getattr(session, "stats", None)
        if isinstance(stats, dict):
            return stats.get(name)
        if stats is not None:
            return getattr(stats, name, None)
        return getattr(session, name, None)

    @staticmethod
    def _value_from(source, names, scale=1.0):
        if source is None:
            return None
        for name in names:
            if isinstance(source, dict):
                if name in source:
                    return source[name] * scale
            elif hasattr(source, name):
                return getattr(source, name) * scale
        return None

    @staticmethod
    def _total_served_s(session):
        direct = TestHostedMetering._value_from(
            session, ("total_served_s", "served_s")
        )
        if direct is not None:
            return direct
        from_stats = TestHostedMetering._value_from(
            getattr(session, "stats", None),
            ("total_served_s", "served_s", "total_served_seconds"),
        )
        if from_stats is not None:
            return from_stats
        from_stats_ms = TestHostedMetering._value_from(
            getattr(session, "stats", None), ("total_served_ms", "served_ms")
        )
        if from_stats_ms is not None:
            return from_stats_ms / 1000.0
        for attr in ("accumulator", "_accumulator"):
            accumulator = getattr(session, attr, None)
            found = TestHostedMetering._value_from(
                accumulator, ("total_served_s", "served_s", "total_served_seconds")
            )
            if found is not None:
                return found
            found_ms = TestHostedMetering._value_from(
                accumulator, ("total_served_ms", "served_ms")
            )
            if found_ms is not None:
                return found_ms / 1000.0
        return None

    def test_default_config_has_no_metering_and_flow_unchanged(self, monkeypatch):
        self._clear_env(monkeypatch)

        async def scenario() -> None:
            fake = FakeEngine()
            gen = make_generator(fake)
            try:
                assert gen.metering is None
                assert gen.stats["lease_stops"] == 0
                assert gen.stats["lease_dropped_audio"] == 0
                for frame in tone_frames(24000, 1.0):
                    await gen.push_audio(frame)
                await gen.push_audio(AudioSegmentEnd(interrupted=False))
                items = await collect_until_segment_end(gen.__aiter__())
                videos = [i for i in items if isinstance(i, rtc.VideoFrame)]
                assert len(videos) == 25
                assert isinstance(items[-1], AudioSegmentEnd)
                assert items[-1].interrupted is False
            finally:
                await gen.aclose()

        asyncio.run(scenario())

    def test_metered_segment_reports_intervals_without_charged_mc(self, monkeypatch):
        self._clear_env(monkeypatch)

        async def scenario() -> None:
            fake = FakeEngine()
            reporter = RecordingReporter()
            gen = self._metered_generator(
                fake,
                reporter,
                hosted_lease=self._lease(),
                meter_report_interval_s=0.2,
            )
            agen = gen.__aiter__()
            try:
                for frame in tone_frames(24000, 1.0):
                    await gen.push_audio(frame)
                await gen.push_audio(AudioSegmentEnd(interrupted=False))
                items = await collect_until_segment_end(agen)
                assert isinstance(items[-1], AudioSegmentEnd)
                assert items[-1].interrupted is False
            finally:
                await aclose_quietly(agen)
                await gen.aclose()
            assert gen.metering is not None
            emitted = self._stat(gen.metering, "intervals_emitted")
            assert len(reporter.intervals) >= 1
            assert emitted is None or emitted >= 1
            total_served = sum(env.get("served_ms") or 0 for env in reporter.intervals)
            assert total_served > 0
            for env in reporter.intervals:
                assert (env.get("speaking_ms") or 0) <= (env.get("served_ms") or 0)
                assert env.get("charged_mc") is None
            seqs = [env["seq"] for env in reporter.intervals if "seq" in env]
            if seqs:
                assert seqs[0] == 1
                assert all(
                    later - earlier == 1
                    for earlier, later in zip(seqs, seqs[1:])
                )

        asyncio.run(scenario())

    def test_billing_without_lease_fails_at_construction(self, monkeypatch):
        self._clear_env(monkeypatch)
        with pytest.raises(RuntimeError, match="no hosted lease"):
            self._metered_generator(
                FakeEngine(),
                RecordingReporter(),
                hosted_lease=None,
                meter_report_interval_s=0.2,
            )

        async def scenario() -> None:
            fake = FakeEngine()
            reporter = RecordingReporter()
            session = MeteringSession(LeaseGuard(None, enabled=True), reporter)
            config = LingospeakAvatarConfig(
                avatar_package="unused", fps=50.0, hosted_billing=True
            )
            gen = LingospeakVideoGenerator(config, engine=fake, metering=session)
            try:
                assert gen.metering is not None
                assert gen.metering.enabled
                for frame in tone_frames(24000, 1.0):
                    await gen.push_audio(frame)
                await gen.push_audio(AudioSegmentEnd(interrupted=False))

                async def drain():
                    return [item async for item in gen.__aiter__()]

                items = await asyncio.wait_for(drain(), timeout=2)
                assert items == []
                assert len(fake.pending) == 0
                assert fake.pump_frames() == []
                assert reporter.intervals == []
            finally:
                await gen.aclose()

        asyncio.run(scenario())

    def test_generator_construction_failure_spawns_no_engine(self, monkeypatch):
        self._clear_env(monkeypatch)
        spawns = []

        def counting_create_engine(_config):
            spawns.append(1)
            return FakeEngine()

        monkeypatch.setattr(
            LingospeakAvatarConfig, "create_engine", counting_create_engine
        )
        config = LingospeakAvatarConfig(
            avatar_package="unused", hosted_lease=self._lease()
        )
        with pytest.raises(RuntimeError, match="no metering reporter"):
            LingospeakVideoGenerator(config)
        assert spawns == []

    def test_validate_treats_passed_stop_after_as_expired(self, monkeypatch):
        self._clear_env(monkeypatch)
        for stop_after_ms in (0, -5):
            config = LingospeakAvatarConfig(
                avatar_package="unused",
                hosted_lease=self._lease(stop_after_ms=stop_after_ms),
                interval_reporter=RecordingReporter(),
            )
            with pytest.raises(RuntimeError, match="already expired"):
                config.validate_hosted_start()

    def test_expiry_mid_stream_ends_iteration_without_hanging(self, monkeypatch):
        self._clear_env(monkeypatch)

        async def scenario() -> None:
            fake = FakeEngine()
            reporter = RecordingReporter()
            gen = self._metered_generator(
                fake,
                reporter,
                fps=1000.0,
                hosted_lease=self._lease(stop_after_ms=1),
                meter_report_interval_s=5.0,
            )
            try:
                for frame in tone_frames(24000, 1.0):
                    await gen.push_audio(frame)
                await gen.push_audio(AudioSegmentEnd(interrupted=False))

                async def drain():
                    return [item async for item in gen.__aiter__()]

                items = await asyncio.wait_for(drain(), timeout=5)
                assert isinstance(items, list)
                assert (
                    gen.stats["lease_stops"] >= 1
                    or gen.stats["lease_dropped_audio"] >= 1
                )
                for env in reporter.intervals:
                    assert (env.get("speaking_ms") or 0) <= (env.get("served_ms") or 0)
            finally:
                await gen.aclose()

        asyncio.run(scenario())

    def test_interruption_queued_frames_are_not_counted(self, monkeypatch):
        self._clear_env(monkeypatch)

        async def scenario() -> None:
            fake = FakeEngine()
            reporter = RecordingReporter()
            gen = self._metered_generator(
                fake,
                reporter,
                fps=1000.0,
                hosted_lease=self._lease(),
                meter_report_interval_s=5.0,
            )
            agen = gen.__aiter__()
            try:
                for frame in tone_frames(24000, 1.0):
                    await gen.push_audio(frame)
                await gen.push_audio(AudioSegmentEnd(interrupted=False))
                for _ in range(6):
                    await agen.__anext__()
                gen.clear_buffer()
            finally:
                await aclose_quietly(agen)
                await gen.aclose()
            total_served = self._total_served_s(gen.metering)
            if total_served is None:
                total_served = (
                    sum(env.get("served_ms") or 0 for env in reporter.intervals)
                    / 1000.0
                )
            expected = gen.stats["frames_yielded"] * 0.04
            assert total_served <= expected + 0.04
            assert total_served >= expected - 0.04
            assert total_served < 0.5

        asyncio.run(scenario())

    def test_hosted_billing_env_kill_switch_and_start_validation(self, monkeypatch):
        self._clear_env(monkeypatch)
        config = LingospeakAvatarConfig(avatar_package="unused", hosted_billing=True)
        monkeypatch.setenv("LINGOSPEAK_HOSTED_BILLING", "off")
        assert config.hosted_billing_enabled() is False
        config.validate_hosted_start()
        monkeypatch.setenv("LINGOSPEAK_HOSTED_BILLING", "on")
        assert config.hosted_billing_enabled() is True
        with pytest.raises(RuntimeError, match="no hosted lease"):
            config.validate_hosted_start()
        monkeypatch.delenv("LINGOSPEAK_HOSTED_BILLING")
        leased = LingospeakAvatarConfig(
            avatar_package="unused",
            hosted_lease=self._lease(),
            interval_reporter=RecordingReporter(),
        )
        assert leased.hosted_billing_enabled() is True
        leased.validate_hosted_start()
        expired = LingospeakAvatarConfig(
            avatar_package="unused",
            hosted_lease=self._lease(expires_at_unix_ms=1),
        )
        with pytest.raises(RuntimeError, match="already expired"):
            expired.validate_hosted_start()

    def test_enabled_without_reporter_or_service_env_fails_loudly(self, monkeypatch):
        self._clear_env(monkeypatch)
        config = LingospeakAvatarConfig(
            avatar_package="unused", hosted_lease=self._lease()
        )
        with pytest.raises(RuntimeError, match="no metering reporter"):
            config.validate_hosted_start()
        with pytest.raises(RuntimeError, match="no metering reporter"):
            config.create_metering_session()
        with pytest.raises(RuntimeError, match="no metering reporter"):
            LingospeakVideoGenerator(config, engine=FakeEngine())

    def test_enabled_with_service_env_pair_builds_http_reporter(self, monkeypatch):
        self._clear_env(monkeypatch)
        monkeypatch.setenv("LINGOSPEAK_BILLING_SERVICE_URL", "https://service.test")
        monkeypatch.setenv("LINGOSPEAK_SERVICE_TOKEN", "synthetic-token-for-test")
        config = LingospeakAvatarConfig(
            avatar_package="unused", hosted_lease=self._lease()
        )
        config.validate_hosted_start()
        session = config.create_metering_session()
        assert session is not None
        assert isinstance(session.reporter, HttpServiceReporter)

    def test_partial_service_env_fails_loudly(self, monkeypatch):
        self._clear_env(monkeypatch)
        monkeypatch.setenv("LINGOSPEAK_BILLING_SERVICE_URL", "https://service.test")
        config = LingospeakAvatarConfig(
            avatar_package="unused", hosted_lease=self._lease()
        )
        with pytest.raises(RuntimeError, match="no metering reporter"):
            config.validate_hosted_start()
        with pytest.raises(RuntimeError, match="no metering reporter"):
            config.create_metering_session()

    def test_disabled_with_lease_and_no_reporter_stays_noop(self, monkeypatch):
        self._clear_env(monkeypatch)
        monkeypatch.setenv("LINGOSPEAK_HOSTED_BILLING", "off")
        config = LingospeakAvatarConfig(
            avatar_package="unused", hosted_lease=self._lease()
        )
        config.validate_hosted_start()
        assert config.create_metering_session() is None

    def test_resolved_hosted_lease_env_json_and_invalid_json(self, monkeypatch):
        import json

        self._clear_env(monkeypatch)
        config = LingospeakAvatarConfig(avatar_package="unused")
        assert config.resolved_hosted_lease() is None
        monkeypatch.setenv(
            "LINGOSPEAK_HOSTED_LEASE_JSON", json.dumps(self._lease_dict())
        )
        lease = config.resolved_hosted_lease()
        assert lease is not None
        assert lease.lease_id == "lease-test-1"
        assert config.hosted_billing_enabled() is True
        monkeypatch.setenv("LINGOSPEAK_HOSTED_LEASE_JSON", "{not json")
        with pytest.raises(ValueError):
            config.resolved_hosted_lease()
        monkeypatch.setenv("LINGOSPEAK_HOSTED_LEASE_JSON", "{}")
        with pytest.raises(ValueError):
            config.resolved_hosted_lease()


def test_warmup_frames_after_interrupt_are_not_enqueued() -> None:
    import threading

    class BlockingWarmupEngine(FakeEngine):
        """The first pump blocks until released, then returns one stale frame."""

        def __init__(self) -> None:
            super().__init__()
            self.pump_started = threading.Event()
            self.release_pump = threading.Event()
            self._blocked = False

        def pump_frames(self, presented=None):  # type: ignore[override]
            if not self._blocked:
                self._blocked = True
                self.pump_started.set()
                self.release_pump.wait(timeout=5)
                self.pump_presented.append(presented)
                return [self._frame(array("f", [0.3] * 640), ends=False)]
            return super().pump_frames(presented)

    async def scenario() -> None:
        fake = BlockingWarmupEngine()
        gen = make_generator(fake)
        try:
            await gen.push_pcm(array("f", [0.3] * 1920), 16000)
            agen = gen.__aiter__()

            async def first_item():
                return await agen.__anext__()

            await gen.flush_segment()
            task = asyncio.ensure_future(first_item())
            deadline = asyncio.get_running_loop().time() + 5
            while not fake.pump_started.is_set():
                assert asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0.005)
            assert gen.clear() == 0
            fake.release_pump.set()
            end = await asyncio.wait_for(task, timeout=5)
            assert isinstance(end, AudioSegmentEnd)
            assert end.interrupted is True
            # The stale warmup frame must not surface after the interrupted
            # end: the next item is an idle frame (all-255 BGRA), not the
            # stale speech frame (tagged 0 in its first byte).
            nxt = await asyncio.wait_for(agen.__anext__(), timeout=5)
            assert isinstance(nxt, rtc.VideoFrame)
            assert nxt.data[0] == 255
            await aclose_quietly(agen)
        finally:
            fake.release_pump.set()
            await gen.aclose()

    asyncio.run(scenario())


def test_creation_thread_prewarm_frames_skip_the_first_pump() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            warm_frame = fake._frame(array("f", [0.3] * 640), ends=False)
            gen._pre_warm_frames = [warm_frame]
            frames, _idle = await gen._warmup()
            assert frames == [warm_frame]
            assert fake.pump_presented == []
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_creation_thread_prewarm_idle_skips_warmup_idle_draw() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            warm_frame = fake._frame(array("f", [0.3] * 640), ends=False)
            gen._pre_warm_frames = [warm_frame]
            prewarm_idle = fake.idle_frame()
            gen._pre_warm_idle = prewarm_idle
            fake.idle_presented.clear()
            frames, idle = await gen._warmup()
            assert frames == [warm_frame]
            assert idle is prewarm_idle
            assert fake.idle_presented == []
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_prewarm_idle_failure_falls_through_to_warmup_draw() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            warm_frame = fake._frame(array("f", [0.3] * 640), ends=False)
            gen._pre_warm_frames = [warm_frame]
            gen._pre_warm_idle_failed = True
            frames, idle = await gen._warmup()
            assert frames == [warm_frame]
            assert idle is not None and idle.idle
            assert len(fake.idle_presented) == 1
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_creation_thread_predraws_idle_after_pump(monkeypatch) -> None:
    from livekit.plugins.lingospeak import avatar as avatar_module

    async def scenario() -> None:
        fake = FakeEngine()
        monkeypatch.setattr(
            LingospeakAvatarConfig, "create_engine", lambda self: fake
        )
        config = LingospeakAvatarConfig(avatar_package="unused")
        task = avatar_module._start_generator_creation(config, engine=None)
        assert task is not None
        gen = await asyncio.wait_for(task, timeout=5)
        try:
            assert len(fake.idle_presented) == 1
            prewarm_idle = gen._pre_warm_idle
            assert prewarm_idle is not None
            frames, idle = await gen._warmup()
            assert idle is prewarm_idle
            assert len(fake.idle_presented) == 1
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_creation_thread_prewarm_error_replays_through_warmup() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            gen._pre_warm_error = EngineError("helper died")
            with pytest.raises(EngineError, match="helper died"):
                await gen._warmup()
            assert fake.pump_presented == []
        finally:
            await gen.aclose()

    asyncio.run(scenario())


class GatedPumpEngine(FakeEngine):
    """Pump returns nothing until released, then the normal frames."""

    def __init__(self) -> None:
        super().__init__()
        self.released = False

    def pump_frames(self, presented=None) -> list[EngineFrame]:  # type: ignore[override]
        if not self.released:
            self.pump_presented.append(presented)
            return []
        return super().pump_frames(presented)


class EndsReplyEngine(FakeEngine):
    """The first pumped chunk already ends the reply, before any flush."""

    def __init__(self) -> None:
        super().__init__()
        self._sent_ends = False

    def pump_frames(self, presented=None) -> list[EngineFrame]:  # type: ignore[override]
        self.pump_presented.append(presented)
        if self._sent_ends or not self._replies or not self._replies[0][0]:
            return []
        piece = self._replies[0][0].popleft()
        self._sent_ends = True
        return [self._frame(piece, ends=True)]


def _record_playback(gen: LingospeakVideoGenerator, events: list) -> None:
    gen.on("playback_started", lambda ev: events.append(("started",)))
    gen.on(
        "playback_finished",
        lambda ev: events.append(("finished", ev.interrupted, ev.playback_position)),
    )


def test_empty_pump_mid_segment_holds_idle_frames_before_speech() -> None:
    async def scenario() -> None:
        fake = GatedPumpEngine()
        gen = make_generator(fake)
        events: list = []
        _record_playback(gen, events)
        agen = gen.__aiter__()
        received: list = []
        consumer = None

        async def consume() -> None:
            async for item in agen:
                received.append(item)
                if isinstance(item, AudioSegmentEnd):
                    break

        try:
            for frame in tone_frames(24000, 0.2):
                await gen.push_audio(frame)
            consumer = asyncio.create_task(consume())
            # The pump stays gated, so the loop keeps drawing idle frames
            # for the producer segment. The frames themselves are held,
            # not yielded: the segment has not presented its first frame
            # yet, so yielding one would present a frame for the segment
            # before its first audio frame. Each held frame's pace slot
            # instead fills with a paired cover repeat (silence plus the
            # idle picture), so presentation keeps its cadence instead
            # of stalling for the held count until the first speech
            # pair. No playback event is charged to the repeats.
            deadline = time.monotonic() + 5
            while gen.stats["idle_frames"] < 3 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert gen.stats["idle_frames"] >= 3
            await asyncio.sleep(0.1)
            snapshot = list(received)
            assert snapshot, "held pace slots yielded nothing"
            assert isinstance(snapshot[0], rtc.AudioFrame)
            audios = [i for i in snapshot if isinstance(i, rtc.AudioFrame)]
            videos = [i for i in snapshot if isinstance(i, rtc.VideoFrame)]
            assert all(not any(a.data) for a in audios)
            assert all(bytes(v.data)[0] == 255 for v in videos)
            # Pairs land silence-first; a snapshot can catch the last
            # pair between its two yields.
            assert len(audios) - len(videos) in (0, 1)
            assert events == []
            fake.released = True
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            await asyncio.wait_for(consumer, timeout=5)
            consumer = None
            videos = [i for i in received if isinstance(i, rtc.VideoFrame)]
            speech_videos = [v for v in videos if bytes(v.data)[0] != 255]
            assert len(speech_videos) == 5
            # Presentation starts at the first speech pair: the first
            # speech audio is immediately followed by its speech video,
            # with no idle video landing between them. The cover repeats
            # before it pair silence-first, so both tracks advanced
            # together through the held slots.
            first_speech_audio = next(
                i
                for i, item in enumerate(received)
                if isinstance(item, rtc.AudioFrame) and any(item.data)
            )
            assert isinstance(received[first_speech_audio + 1], rtc.VideoFrame)
            assert bytes(received[first_speech_audio + 1].data)[0] != 255
            assert events == [("started",), ("finished", False, 0.2)]
        finally:
            await gen.aclose()
            if consumer is not None:
                await asyncio.gather(consumer, return_exceptions=True)
            await aclose_quietly(agen)

    asyncio.run(scenario())


def test_flush_after_ends_reply_yield_ends_the_segment() -> None:
    async def scenario() -> None:
        fake = EndsReplyEngine()
        gen = make_generator(fake)
        events: list = []
        _record_playback(gen, events)
        agen = gen.__aiter__()
        try:
            await gen.push_audio(next(tone_frames(24000, 0.04)))
            audio = await asyncio.wait_for(agen.__anext__(), timeout=5)
            video = await asyncio.wait_for(agen.__anext__(), timeout=5)
            assert isinstance(audio, rtc.AudioFrame)
            assert isinstance(video, rtc.VideoFrame)
            # The post-reply idle frame is paired with a silence frame so
            # the audio track's cumulative time advances with the video.
            silence = await asyncio.wait_for(agen.__anext__(), timeout=5)
            assert isinstance(silence, rtc.AudioFrame)
            assert not any(silence.data)
            idle = await asyncio.wait_for(agen.__anext__(), timeout=5)
            assert isinstance(idle, rtc.VideoFrame)
            assert bytes(idle.data)[0] == 255
            assert events == [("started",)]
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            end = await asyncio.wait_for(agen.__anext__(), timeout=5)
            assert isinstance(end, AudioSegmentEnd)
            assert end.interrupted is False
            assert events == [("started",), ("finished", False, 0.04)]
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario())


def test_ends_reply_without_flush_ends_after_bounded_idle() -> None:
    async def scenario() -> None:
        fake = EndsReplyEngine()
        gen = make_generator(fake)
        events: list = []
        _record_playback(gen, events)
        agen = gen.__aiter__()
        try:
            await gen.push_audio(next(tone_frames(24000, 0.04)))
            items = []
            while True:
                item = await asyncio.wait_for(agen.__anext__(), timeout=5)
                items.append(item)
                if isinstance(item, AudioSegmentEnd):
                    break
                assert len(items) < 200
            idle_videos = [
                i
                for i in items
                if isinstance(i, rtc.VideoFrame) and bytes(i.data)[0] == 255
            ]
            assert len(idle_videos) == SEGMENT_END_IDLE_GRACE_FRAMES
            assert items[-1].interrupted is False
            assert events == [("started",), ("finished", False, 0.04)]
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario())


def test_no_idle_frames_while_speech_frames_are_available() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        events: list = []
        _record_playback(gen, events)
        try:
            for frame in tone_frames(24000, 1.0):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            items = await collect_until_segment_end(gen.__aiter__())
            videos = [i for i in items if isinstance(i, rtc.VideoFrame)]
            assert len(videos) == 25
            assert all(bytes(v.data)[0] != 255 for v in videos)
            assert gen.stats["idle_frames"] == 0
            assert events == [("started",), ("finished", False, 1.0)]
        finally:
            await gen.aclose()

    asyncio.run(scenario())


class TailEngine(FakeEngine):
    """Flush appends five silent fade-tail chunks; the last ends the reply."""

    def flush_tail(self) -> None:
        super().flush_tail()
        reply = self._replies[-1]
        chunk = int(self.rate * 0.04)
        for _ in range(5):
            reply[0].append(array("f", [0.0] * chunk))


def _prefed_implicit_generator(fake: FakeEngine) -> LingospeakVideoGenerator:
    """A generator whose warmup frames create a pending segment with no producer."""
    chunk = array("f", [0.3] * 960)
    fake.feed(chunk, 24000)
    fake.feed(chunk, 24000)
    fake.flush_tail()
    return make_generator(fake)


def test_idle_frames_keep_yielding_while_segment_pending_without_producer() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = _prefed_implicit_generator(fake)
        agen = gen.__aiter__()
        try:
            items = []
            videos = []
            while len(videos) < 4:
                item = await asyncio.wait_for(agen.__anext__(), timeout=5)
                items.append(item)
                if isinstance(item, rtc.VideoFrame):
                    videos.append(item)
            assert len(videos) == 4
            assert bytes(videos[0].data)[0] != 255
            assert bytes(videos[1].data)[0] != 255
            assert all(bytes(v.data)[0] == 255 for v in videos[2:])
            assert gen._producer_segment is None
            assert gen._segments
            assert not gen._segments[0].end_pending
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario())


def test_stale_pending_segment_expires_after_grace_without_producer() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = _prefed_implicit_generator(fake)
        events: list = []
        _record_playback(gen, events)
        agen = gen.__aiter__()
        try:
            items = await collect_until_segment_end(agen)
            idle_videos = [
                i
                for i in items
                if isinstance(i, rtc.VideoFrame) and bytes(i.data)[0] == 255
            ]
            assert len(idle_videos) == SEGMENT_END_IDLE_GRACE_FRAMES
            assert items[-1].interrupted is False
            assert events == [("started",), ("finished", False, 0.08)]
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario())


def test_short_replies_back_to_back_present_fade_tail_before_rest() -> None:
    async def scenario() -> None:
        fake = TailEngine()
        gen = make_generator(fake)
        events: list = []
        _record_playback(gen, events)
        agen = gen.__aiter__()
        try:
            turns = []
            for _ in range(5):
                for frame in tone_frames(24000, 0.2):
                    await gen.push_audio(frame)
                await gen.push_audio(AudioSegmentEnd(interrupted=False))
                turns.append(await collect_until_segment_end(agen))
            for items in turns:
                videos = [i for i in items if isinstance(i, rtc.VideoFrame)]
                audios = [i for i in items if isinstance(i, rtc.AudioFrame)]
                assert len(videos) == 10
                assert len(audios) == 10
                # Five tail audios follow the speech audios; the first tail
                # frame still carries resampler decay from the speech chunk.
                assert sum(1 for a in audios[5:] if not any(a.data)) == 4
                assert items[-1].interrupted is False
            tags = [
                bytes(v.data)[0]
                for items in turns
                for v in items
                if isinstance(v, rtc.VideoFrame)
            ]
            longest = 1
            run = 1
            for previous, current in zip(tags, tags[1:]):
                run = run + 1 if current == previous else 1
                longest = max(longest, run)
            assert longest <= 25
            assert [e for e in events if e[0] == "finished"] == [
                ("finished", False, 0.4)
            ] * 5
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario())


def test_fade_and_ends_reply_frames_survive_queue_pressure() -> None:
    async def scenario() -> None:
        fake = TailEngine()
        gen = make_generator(fake, max_queued_frames=12)
        agen = gen.__aiter__()
        try:
            for _ in range(2):
                for frame in tone_frames(24000, 0.2):
                    await gen.push_audio(frame)
                await gen.push_audio(AudioSegmentEnd(interrupted=False))
            first = await collect_until_segment_end(agen)
            silent_first = [
                a
                for a in first
                if isinstance(a, rtc.AudioFrame) and not any(a.data)
            ]
            assert len(silent_first) == 4
            assert first[-1].interrupted is False
            second = await collect_until_segment_end(agen)
            assert second[-1].interrupted is False
            silent_second = [
                a
                for a in second
                if isinstance(a, rtc.AudioFrame) and not any(a.data)
            ]
            assert len(silent_second) == 4
            assert gen.stats["frames_dropped"] == 0
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario())


def test_debug_frame_logging_only_when_debug_enabled(caplog) -> None:
    async def scenario():
        fake = EndsReplyEngine()
        gen = make_generator(fake)
        agen = gen.__aiter__()
        try:
            await gen.push_audio(next(tone_frames(24000, 0.04)))
            for _ in range(3):
                await asyncio.wait_for(agen.__anext__(), timeout=5)
        finally:
            await aclose_quietly(agen)
            await gen.aclose()
        return gen

    with caplog.at_level(logging.DEBUG, logger="livekit.plugins.lingospeak"):
        gen = asyncio.run(scenario())
    messages = [record.getMessage() for record in caplog.records]
    assert any("kind=idle" in message for message in messages)
    assert any("kind=ends_reply" in message for message in messages)
    assert gen._debug_frames is True

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="livekit.plugins.lingospeak"):
        quiet_gen = asyncio.run(scenario())
    assert not any(
        "lingospeak frame yield" in record.getMessage() for record in caplog.records
    )
    assert quiet_gen._debug_frames is False


def test_debug_instrumentation_survives_all_counter_paths(caplog) -> None:
    """Every debug counter path runs with DEBUG on.

    Regression: `_debug_forward_counts` started as an empty dict, so the
    first `_debug_count` raised KeyError and killed the forward loop.
    """

    class _Sync:
        def __init__(self):
            self.pushed = []

        async def push(self, frame, timestamp=None):
            self.pushed.append(frame)

    class _Receiver:
        def __init__(self):
            self.finished = []

        def notify_playback_started(self):
            return None

        def notify_playback_finished(self, playback_position=0.0, interrupted=False):
            self.finished.append((playback_position, interrupted))
            return None

    def _video() -> rtc.VideoFrame:
        return rtc.VideoFrame(2, 2, rtc.VideoBufferType.RGBA, bytes(16))

    with caplog.at_level(logging.DEBUG, logger="livekit.plugins.lingospeak"):

        async def queued_turns() -> LingospeakVideoGenerator:
            fake = TailEngine()
            gen = make_generator(fake, max_queued_frames=12)
            agen = gen.__aiter__()
            try:
                for _ in range(2):
                    for frame in tone_frames(24000, 0.2):
                        await gen.push_audio(frame)
                    await gen.push_audio(AudioSegmentEnd(interrupted=False))
                await collect_until_segment_end(agen)
                await collect_until_segment_end(agen)
                for _ in range(2):
                    await asyncio.wait_for(agen.__anext__(), timeout=5)
            finally:
                await aclose_quietly(agen)
                await gen.aclose()
            return gen

        async def many_chunks() -> LingospeakVideoGenerator:
            fake = TailEngine()
            gen = make_generator(fake, max_queued_frames=12)
            agen = gen.__aiter__()
            try:
                for _ in range(20):
                    await gen.push_audio(rtc.AudioFrame(bytes(2 * 960), 24000, 1, 960))
                await gen.push_audio(AudioSegmentEnd(interrupted=False))
                await collect_until_segment_end(agen)
            finally:
                await aclose_quietly(agen)
                await gen.aclose()
            return gen

        gen1 = asyncio.run(queued_turns())
        gen2 = asyncio.run(many_chunks())
        assert gen1.stats["frames_dropped"] == 0
        assert gen2.stats["frames_dropped"] == 0

        async def forward() -> dict:
            frames = [
                _video(),
                _video(),
                _video(),
                AudioSegmentEnd(interrupted=True),
                _video(),
                AudioSegmentEnd(interrupted=False),
            ]

            class _Gen:
                def __aiter__(self_inner):
                    return self_inner._iterate()

                async def _iterate(self_inner):
                    for frame in frames:
                        yield frame

            runner = object.__new__(_CodecAvatarRunner)
            runner._video_gen = _Gen()
            runner._av_sync = _Sync()
            runner._audio_recv = _Receiver()
            runner._video_publication = object()
            runner._playback_position = 0.0
            runner._audio_playing = True
            runner._tasks = set()
            runner._held_video_frames = deque()
            runner._debug_frames = True
            runner._debug_forward_counts = {}
            await runner._forward_video()
            return runner._debug_forward_counts

        counts = asyncio.run(forward())

    assert counts == {
        "video_received": 4,
        "video_pushed": 2,
        "video_flushed": 1,
        "video_dropped_held": 1,
    }
    messages = [record.getMessage() for record in caplog.records]
    assert any("kind=speech" in message for message in messages)
    assert any("kind=idle" in message for message in messages)
    assert not any("enqueue drop" in message for message in messages)
    assert any("forward segment end" in message for message in messages)


class SlowPumpEngine(FakeEngine):
    """Pump renders at a fixed rate, so one poke blocks for its whole batch."""

    def __init__(self, seconds_per_frame: float = 0.002) -> None:
        super().__init__()
        self.seconds_per_frame = seconds_per_frame
        self.big_pump_started = threading.Event()

    def pump_frames(self, presented=None):  # type: ignore[override]
        frames = super().pump_frames(presented)
        if len(frames) >= 40:
            self.big_pump_started.set()
        if frames:
            time.sleep(self.seconds_per_frame * len(frames))
        return frames


def _is_idle_video(item) -> bool:
    return isinstance(item, rtc.VideoFrame) and bytes(item.data)[0] == 255


async def _cancel_quietly(task) -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def test_yield_gap_after_normal_segment_end_stays_within_two_frame_intervals():
    async def scenario() -> None:
        fake = SlowPumpEngine()
        gen = make_generator(fake, fps=25.0)
        agen = gen.__aiter__()
        producer = None
        try:
            await gen.push_audio(next(tone_frames(24000, 0.04)))
            for _ in range(2):
                await asyncio.wait_for(agen.__anext__(), timeout=5)

            async def produce() -> None:
                for frame in tone_frames(24000, 2.4):
                    await gen.push_audio(frame)
                await gen.push_audio(AudioSegmentEnd(interrupted=False))

            producer = asyncio.create_task(produce())
            stamps = [time.monotonic()]
            seen_end = False
            idle_after_end = 0
            while True:
                item = await asyncio.wait_for(agen.__anext__(), timeout=10)
                stamps.append(time.monotonic())
                if isinstance(item, AudioSegmentEnd):
                    assert item.interrupted is False
                    seen_end = True
                elif seen_end and _is_idle_video(item):
                    idle_after_end += 1
                    if idle_after_end >= 3:
                        break
                assert len(stamps) < 500
            await producer
            gaps = [b - a for a, b in zip(stamps, stamps[1:])]
            assert max(gaps) <= 0.08, [round(gap, 3) for gap in gaps if gap > 0.08]
        finally:
            if producer is not None:
                await _cancel_quietly(producer)
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario())


def test_yield_gap_after_interrupted_end_stays_within_two_frame_intervals():
    async def scenario() -> None:
        fake = SlowPumpEngine()
        gen = make_generator(fake, fps=25.0)
        agen = gen.__aiter__()
        producer = None
        watcher = None
        cleared_at: list[float] = []
        try:
            await gen.push_audio(next(tone_frames(24000, 0.04)))
            for _ in range(2):
                await asyncio.wait_for(agen.__anext__(), timeout=5)

            async def produce() -> None:
                for frame in tone_frames(24000, 4.8):
                    await gen.push_audio(frame)

            producer_holder: list = []

            async def interrupt_soon() -> None:
                while gen._queue or getattr(gen, "_pending", None):
                    await asyncio.sleep(0.002)
                deadline = time.monotonic() + 0.3
                while not fake.big_pump_started.is_set():
                    if time.monotonic() >= deadline:
                        break
                    await asyncio.sleep(0.002)
                if producer_holder:
                    await _cancel_quietly(producer_holder[0])
                cleared_at.append(time.monotonic())
                gen.clear_buffer()

            producer = asyncio.create_task(produce())
            producer_holder.append(producer)
            watcher = asyncio.create_task(interrupt_soon())
            stamps = []
            items = []
            idle_after_end = 0
            seen_end = False
            while True:
                item = await asyncio.wait_for(agen.__anext__(), timeout=10)
                stamps.append(time.monotonic())
                items.append(item)
                assert len(items) < 600, "interrupted segment end never arrived"
                if isinstance(item, AudioSegmentEnd):
                    assert item.interrupted is True
                    seen_end = True
                elif seen_end and _is_idle_video(item):
                    idle_after_end += 1
                    if idle_after_end >= 2:
                        break
            assert cleared_at, "interrupt watcher never fired"
            end_index = next(
                index
                for index, item in enumerate(items)
                if isinstance(item, AudioSegmentEnd)
            )
            assert stamps[end_index] - cleared_at[0] <= 0.08
            gaps = [
                b - a
                for a, b in zip(stamps[end_index:], stamps[end_index + 1 :])
            ]
            assert not gaps or max(gaps) <= 0.08, [round(g, 3) for g in gaps if g > 0.08]
        finally:
            if watcher is not None:
                await _cancel_quietly(watcher)
            if producer is not None:
                await _cancel_quietly(producer)
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario())


def test_downstream_suspension_resume_drops_no_speech_and_never_bursts_past_cap():
    async def scenario() -> None:
        fake = SlowPumpEngine()
        gen = make_generator(fake, fps=25.0, max_queued_frames=8)
        agen = gen.__aiter__()
        producer = None
        try:
            await gen.push_audio(next(tone_frames(24000, 0.04)))
            items = [
                await asyncio.wait_for(agen.__anext__(), timeout=5) for _ in range(2)
            ]

            async def produce() -> None:
                for frame in tone_frames(24000, 2.4):
                    await gen.push_audio(frame)
                await gen.push_audio(AudioSegmentEnd(interrupted=False))

            producer = asyncio.create_task(produce())
            for _ in range(3):
                items.append(await asyncio.wait_for(agen.__anext__(), timeout=10))
            await asyncio.sleep(0.5)
            max_queue = 0
            while True:
                item = await asyncio.wait_for(agen.__anext__(), timeout=10)
                items.append(item)
                max_queue = max(max_queue, len(gen._queue))
                if isinstance(item, AudioSegmentEnd):
                    assert item.interrupted is False
                    break
                assert len(items) < 500
            await producer
            videos = [i for i in items if isinstance(i, rtc.VideoFrame)]
            tags = [bytes(v.data)[0] for v in videos if bytes(v.data)[0] != 255]
            assert tags == list(range(61))
            assert gen.stats["frames_dropped"] == 0
            assert max_queue <= 8
        finally:
            if producer is not None:
                await _cancel_quietly(producer)
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario())


class _RacingPokeEngine(FakeEngine):
    """Queues speech into the generator during the first idle draw.

    Simulates a background top-up poke whose batch lands while a direct
    idle draw is in flight on the engine executor: the speech frames are
    handed out (tagged) before the idle frame, so yield order must keep
    them ahead of the idle frame.
    """

    def __init__(self) -> None:
        super().__init__()
        self.on_idle = None

    def idle_frame(self, presented=None) -> EngineFrame:  # type: ignore[override]
        hook, self.on_idle = self.on_idle, None
        frame = super().idle_frame(presented)
        if hook is not None:
            hook()
        return frame


def test_direct_idle_never_overtakes_queued_speech() -> None:
    async def scenario() -> None:
        fake = _RacingPokeEngine()
        gen = make_generator(fake)
        agen = gen.__aiter__()

        def queue_speech() -> None:
            frames = [
                EngineFrame(
                    bgra=bytes([7]) * (512 * 512 * 4),
                    width=512,
                    height=512,
                    audio_rate=16000,
                    audio=array("f", [0.3] * 640),
                    is_speech=True,
                )
                for _ in range(2)
            ]
            gen._queue_pumped(frames)

        fake.on_idle = queue_speech
        try:
            items = [
                await asyncio.wait_for(agen.__anext__(), timeout=5) for _ in range(6)
            ]
            tags = [
                bytes(i.data)[0]
                for i in items
                if isinstance(i, rtc.VideoFrame)
            ]
            assert tags[:3] == [7, 7, 255]
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario())


class _LatePumpEngine(FakeEngine):
    """Pump stays empty for the first `empty_pumps` calls, then draws normally."""

    def __init__(self, empty_pumps: int) -> None:
        super().__init__()
        self.empty_pumps = empty_pumps
        self.pump_calls = 0

    def pump_frames(self, presented=None) -> list[EngineFrame]:  # type: ignore[override]
        self.pump_calls += 1
        if self.pump_calls <= self.empty_pumps:
            self.pump_presented.append(presented)
            return []
        return super().pump_frames(presented)


class _BlockingIdleEngine(_LatePumpEngine):
    """Blocks the first idle draw after warmup until released.

    The engine executor is single-threaded, so while the draw is
    blocked no pump can advance: the pump-call count at that point is
    the exact count the wait budget spent before drawing idle.
    """

    def __init__(self) -> None:
        super().__init__(empty_pumps=10**9)
        self.idle_calls = 0
        self.idle_blocked = threading.Event()
        self.idle_release = threading.Event()

    def idle_frame(self, presented=None) -> EngineFrame:  # type: ignore[override]
        self.idle_calls += 1
        if self.idle_calls == 2:  # warmup drew the first idle frame
            self.idle_blocked.set()
            self.idle_release.wait(timeout=10)
        return super().idle_frame(presented)


def test_producer_branch_waits_for_fed_ahead_frames_instead_of_idling() -> None:
    async def scenario() -> None:
        from livekit.plugins.lingospeak import avatar as avatar_module

        fake = _LatePumpEngine(empty_pumps=3)
        gen = make_generator(fake)
        agen = gen.__aiter__()
        try:
            # Eight 40 ms chunks fed ahead of any yield: at least the
            # engine lookahead, so drawable frames are merely in flight.
            for frame in tone_frames(24000, 0.32):
                await gen.push_audio(frame)
            assert gen._fed_ahead() >= avatar_module.ENGINE_LOOKAHEAD_FRAMES
            assert gen._producer_segment is not None
            assert not gen._producer_segment.flushed
            audio = await asyncio.wait_for(agen.__anext__(), timeout=5)
            video = await asyncio.wait_for(agen.__anext__(), timeout=5)
            assert isinstance(audio, rtc.AudioFrame)
            assert isinstance(video, rtc.VideoFrame)
            assert bytes(video.data)[0] != 255
            assert gen.stats["idle_frames"] == 0
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario())


def test_producer_branch_wait_is_bounded_by_frozen_floor_budget() -> None:
    async def scenario() -> None:
        from livekit.plugins.lingospeak import avatar as avatar_module

        fake = _BlockingIdleEngine()
        gen = make_generator(fake)
        agen = gen.__aiter__()
        received: list = []
        consumer = None

        async def consume() -> None:
            async for item in agen:
                received.append(item)

        try:
            for frame in tone_frames(24000, 0.32):
                await gen.push_audio(frame)
            consumer = asyncio.create_task(consume())
            deadline = time.monotonic() + 5
            while not fake.idle_blocked.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert fake.idle_blocked.is_set()
            # Warmup pump + inline pumps: retries happened, bounded by the
            # wait cap, which stays under the 5-identical-pair frozen floor.
            # The blocked draw freezes the count: no pump can run on the
            # single engine executor while the idle draw holds it.
            bound = avatar_module.MIDSEGMENT_PUMP_WAIT_MAX_FRAMES
            assert bound < 5
            assert 3 <= fake.pump_calls <= 3 + bound
            fake.idle_release.set()
            # The drawn idle frame is held, not yielded: the producer
            # segment exists but has not started presenting, so no real
            # frame presents while pumps stay empty. Its pace slot fills
            # with a paired cover repeat (silence plus the idle picture)
            # instead of dropping silently.
            await asyncio.sleep(0.1)
            snapshot = list(received)
            assert snapshot, "held pace slot yielded nothing"
            assert isinstance(snapshot[0], rtc.AudioFrame)
            audios = [i for i in snapshot if isinstance(i, rtc.AudioFrame)]
            videos = [i for i in snapshot if isinstance(i, rtc.VideoFrame)]
            assert all(not any(a.data) for a in audios)
            assert all(bytes(v.data)[0] == 255 for v in videos)
            assert len(audios) - len(videos) in (0, 1)
            assert gen.stats["idle_frames"] >= 1
        finally:
            fake.idle_release.set()
            await gen.aclose()
            if consumer is not None:
                await asyncio.gather(consumer, return_exceptions=True)
            await aclose_quietly(agen)

    asyncio.run(scenario())


def test_frame_yield_info_log_present_and_rate_limited(caplog) -> None:
    from livekit.plugins.lingospeak import avatar as avatar_module

    speech = SimpleNamespace(
        _lingospeak_serial=3, idle=False, is_speech=True, ends_reply=False
    )
    tail = SimpleNamespace(
        _lingospeak_serial=4, idle=False, is_speech=False, ends_reply=True
    )
    idle_fallback = SimpleNamespace(
        _lingospeak_serial=5, idle=True, is_speech=False, ends_reply=False
    )
    direct_idle = SimpleNamespace(
        _lingospeak_serial=6,
        idle=True,
        is_speech=False,
        ends_reply=False,
        _lingospeak_direct_idle=True,
    )

    async def scenario() -> None:
        fake = TailEngine()
        gen = make_generator(fake)
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(24000, 0.2):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            await collect_until_segment_end(agen)
        finally:
            await aclose_quietly(agen)
            await gen.aclose()
        return gen

    with caplog.at_level(logging.INFO, logger="livekit.plugins.lingospeak"):
        gen = asyncio.run(scenario())
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any("kind=speech" in m and "serial=" in m for m in messages)
    assert any("kind=tail" in m for m in messages)
    assert any("producer=" in m for m in messages)
    assert gen._yield_kind(speech) == "speech"
    assert gen._yield_kind(tail) == "tail"
    assert gen._yield_kind(idle_fallback) == "idle-fallback"
    assert gen._yield_kind(direct_idle) == "direct-idle"

    caplog.clear()
    gen._yield_log_window_start = time.monotonic()
    gen._yield_log_count = 0
    gen._yield_log_suppressed = 0
    with caplog.at_level(logging.INFO, logger="livekit.plugins.lingospeak"):
        for _ in range(avatar_module._YIELD_LOG_BUDGET * 3):
            gen._log_frame_yield("speech", speech)
        lines = [
            r.getMessage()
            for r in caplog.records
            if "frame yield kind=" in r.getMessage()
        ]
        assert len(lines) == avatar_module._YIELD_LOG_BUDGET
        gen._yield_log_window_start = time.monotonic() - (
            avatar_module._YIELD_LOG_WINDOW_S + 1
        )
        gen._log_frame_yield("speech", speech)
    messages = [r.getMessage() for r in caplog.records]
    assert any("suppressed" in m for m in messages)


def test_pace_anchors_schedule_despite_sleep_overshoot(monkeypatch):
    async def wake_late(delay):
        end = time.perf_counter() + delay + 0.005
        while time.perf_counter() < end:
            pass

    async def scenario():
        fake = FakeEngine()
        gen = LingospeakVideoGenerator(
            LingospeakAvatarConfig(avatar_package="unused", fps=25.0), engine=fake
        )
        try:
            start = time.monotonic()
            for _ in range(12):
                await gen._pace()
            return gen._next_due - start
        finally:
            await gen.aclose()

    monkeypatch.setattr(asyncio, "sleep", wake_late)
    span = asyncio.run(scenario())
    assert span == pytest.approx(12 * 0.04, abs=0.01)


class LookaheadEngine(FakeEngine):
    """FakeEngine with a helper-style lookahead and pump telemetry.

    A chunk is drawable only once more than `lookahead` chunks are fed
    (or the reply is closed); every pump records (fed_total, batch).
    """

    def __init__(self, lookahead: int = 3) -> None:
        super().__init__()
        self.lookahead = lookahead
        self.fed_total = 0
        self.drawn_total = 0
        self.pump_log: list[tuple[int, int]] = []

    def feed(self, samples, sample_rate) -> None:
        super().feed(samples, sample_rate)
        self.fed_total = self.drawn_total + sum(len(r[0]) for r in self._replies)

    def pump_frames(self, presented=None):
        self.pump_presented.append(presented)
        if self._closing_pending:
            batch = self._closing_pending
            self._closing_pending = []
            self.pump_log.append((self.fed_total, len(batch)))
            return batch
        frames: list[EngineFrame] = []
        while self._replies:
            chunks, closed = self._replies[0]
            if not chunks:
                if closed:
                    self._replies.popleft()
                    continue
                break
            if self.fed_total - self.drawn_total <= self.lookahead and not closed:
                break
            piece = chunks.popleft()
            self.drawn_total += 1
            ends = closed and not chunks
            frames.append(self._frame(piece, ends=ends))
            if ends:
                self._replies.popleft()
        if not self._replies:
            self.flushed = False
        self.pump_log.append((self.fed_total, len(frames)))
        return frames


def test_segment_start_gate_bounds_first_pump_batch():
    async def scenario() -> None:
        fake = LookaheadEngine(lookahead=3)
        gen = make_generator(fake)
        agen = gen.__aiter__()

        async def consume():
            items = []
            async for item in agen:
                items.append(item)
                if isinstance(item, AudioSegmentEnd):
                    return items
            return items

        async def push_all():
            for frame in tone_frames(16000, 1.0, frame_ms=40):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))

        consume_task = asyncio.ensure_future(consume())
        try:
            for _ in range(200):
                if gen._generating:
                    break
                await asyncio.sleep(0.005)
            assert gen._generating
            await asyncio.wait_for(push_all(), timeout=20)
            items = await asyncio.wait_for(consume_task, timeout=20)
            assert isinstance(items[-1], AudioSegmentEnd)
            assert items[-1].interrupted is False
            first_fed, first_batch = next(
                (fed, batch) for fed, batch in fake.pump_log if batch > 0
            )
            # The poke that draws the first presented frame ran with at
            # most the segment-start frontier fed, so the first frame
            # waits for that small batch draw, not a full-batch draw.
            assert first_fed <= SEGMENT_START_FEED_FRAMES
            assert first_batch <= SEGMENT_START_FEED_FRAMES - fake.lookahead
            # Every fed chunk still presents exactly once.
            speech_audio = [
                item
                for item in items
                if isinstance(item, rtc.AudioFrame)
                and not getattr(item, "_lingospeak_silence", False)
            ]
            assert len(speech_audio) == 25
            assert fake.drawn_total == 25
        finally:
            await gen.aclose()
            if not consume_task.done():
                consume_task.cancel()

    asyncio.run(scenario())


def test_segment_start_gate_blocks_only_head_unstarted_frontier():
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            seg = gen._producer_for_push()
            seg.fed_chunks = SEGMENT_START_FEED_FRAMES
            assert gen._segment_start_gate_blocks(seg)
            seg.fed_chunks -= 1
            assert not gen._segment_start_gate_blocks(seg)
            seg.fed_chunks = SEGMENT_START_FEED_FRAMES
            seg.started = True
            assert not gen._segment_start_gate_blocks(seg)
            seg.started = False
            seg.flushed = True
            assert not gen._segment_start_gate_blocks(seg)
            seg.flushed = False
            pipelined = gen._new_segment()
            gen._producer_segment = pipelined
            pipelined.fed_chunks = SEGMENT_START_FEED_FRAMES
            assert not gen._segment_start_gate_blocks(pipelined)
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_segment_start_gate_wait_expires_sticky(monkeypatch):
    from livekit.plugins.lingospeak import avatar as avatar_module

    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            seg = gen._producer_for_push()
            seg.fed_chunks = SEGMENT_START_FEED_FRAMES
            gen._generating = True
            monkeypatch.setattr(avatar_module, "SEGMENT_START_GATE_MAX_S", 0.15)
            start = time.monotonic()
            await asyncio.wait_for(gen._wait_segment_start_gate(seg), timeout=5)
            assert time.monotonic() - start >= 0.15
            assert seg.start_gate_expired
            assert not gen._segment_start_gate_blocks(seg)
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_segment_start_gate_wait_releases_on_start():
    from livekit.plugins.lingospeak import avatar as avatar_module

    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            seg = gen._producer_for_push()
            seg.fed_chunks = SEGMENT_START_FEED_FRAMES
            gen._generating = True

            async def start_later() -> None:
                await asyncio.sleep(0.1)
                seg.started = True
                gen._release_segment_start_gate()

            starter = asyncio.ensure_future(start_later())
            start = time.monotonic()
            await asyncio.wait_for(gen._wait_segment_start_gate(seg), timeout=5)
            assert time.monotonic() - start < avatar_module.SEGMENT_START_GATE_MAX_S
            assert not seg.start_gate_expired
            await starter
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_segment_start_gate_stalls_producer_until_first_yield(monkeypatch):
    """Push-path pin for the frontier gate, deterministic by construction.

    With generation running but the consumer parked (the loop suspended
    at a yield, so nothing can poke or interleave), a burst producer
    must stall at the frontier with its push still pending; resuming
    the consumer lets the first speech frame yield, which lifts the
    gate and the same push completes at the full reply. Without the
    gate call in the push path the burst runs to the feed credit
    (25 fed, push done) while the consumer is still parked. The gate
    expiry is parked far away so the stall assertion cannot race the
    sticky escape; the frontier itself is untouched.
    """
    from livekit.plugins.lingospeak import avatar as avatar_module

    async def scenario() -> None:
        monkeypatch.setattr(avatar_module, "SEGMENT_START_GATE_MAX_S", 30.0)
        fake = LookaheadEngine(lookahead=3)
        gen = make_generator(fake)
        agen = gen.__aiter__()
        push_task = None
        drain_task = None
        try:
            # Generation running, consumer parked at a yield.
            first = await asyncio.wait_for(agen.__anext__(), timeout=10)
            assert first is not None
            for _ in range(200):
                if gen._generating:
                    break
                await asyncio.sleep(0.005)
            assert gen._generating

            async def push_all() -> None:
                for frame in tone_frames(16000, 1.0, frame_ms=40):
                    await gen.push_audio(frame)

            push_task = asyncio.ensure_future(push_all())
            for _ in range(1000):
                if fake.fed_total >= SEGMENT_START_FEED_FRAMES:
                    break
                await asyncio.sleep(0.005)
            assert fake.fed_total == SEGMENT_START_FEED_FRAMES
            await asyncio.sleep(0.2)
            seg = gen._producer_segment
            assert seg is not None
            assert not push_task.done()
            assert fake.fed_total == SEGMENT_START_FEED_FRAMES
            assert seg.fed_chunks == SEGMENT_START_FEED_FRAMES
            assert not seg.started

            async def drain():
                items = []
                async for item in agen:
                    items.append(item)
                    if isinstance(item, AudioSegmentEnd):
                        return items
                return items

            drain_task = asyncio.ensure_future(drain())
            await asyncio.wait_for(push_task, timeout=20)
            push_task = None
            assert fake.fed_total == 25
            assert seg.started
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            items = await asyncio.wait_for(drain_task, timeout=20)
            drain_task = None
            assert isinstance(items[-1], AudioSegmentEnd)
            assert items[-1].interrupted is False
            assert fake.drawn_total == 25
        finally:
            await gen.aclose()
            for task in (push_task, drain_task):
                if task is not None and not task.done():
                    task.cancel()

    asyncio.run(scenario())


class StreamingEngine(FakeEngine):
    """FakeEngine whose poke streams each frame to `on_frame` as drawn.

    The first streamed frame of a poke holds the batch open on
    `batch_gate` until the test releases it, so a test can observe
    presentation before the poke returns.
    """

    supports_frame_streaming = True

    def __init__(self) -> None:
        super().__init__()
        self.batch_gate = threading.Event()
        self.pump_holding = threading.Event()
        self.pump_returned = threading.Event()
        self.streamed = 0

    def pump_frames(self, presented=None, on_frame=None):
        self.pump_presented.append(presented)
        if self._closing_pending:
            batch = self._closing_pending
            self._closing_pending = []
            return batch
        frames: list[EngineFrame] = []
        held = False
        while self._replies:
            chunks, closed = self._replies[0]
            if not chunks:
                if closed:
                    self._replies.popleft()
                    continue
                break
            piece = chunks.popleft()
            ends = closed and not chunks
            frame = self._frame(piece, ends=ends)
            frames.append(frame)
            if on_frame is not None:
                self.streamed += 1
                on_frame(frame)
                if not held:
                    held = True
                    self.pump_returned.clear()
                    self.pump_holding.set()
                    # Bounded so a failed assert cannot wedge the suite
                    # on the single engine executor thread.
                    self.batch_gate.wait(timeout=10)
            if ends:
                self._replies.popleft()
        if not self._replies:
            self.flushed = False
        self.pump_returned.set()
        return frames


def _speech_audio(items) -> list:
    return [
        item
        for item in items
        if isinstance(item, rtc.AudioFrame)
        and not getattr(item, "_lingospeak_silence", False)
    ]


def test_streaming_poke_yields_first_frame_before_batch_completes():
    async def scenario() -> None:
        fake = StreamingEngine()
        gen = make_generator(fake)
        items: list = []
        ended = asyncio.Event()

        drained_at_end: list[tuple[int, int]] = []

        async def consume() -> None:
            async for item in gen:
                items.append(item)
                if isinstance(item, AudioSegmentEnd):
                    drained_at_end.append((len(gen._queue), len(gen._pending)))
                    ended.set()
                    return

        async def push_all() -> None:
            for frame in tone_frames(16000, 0.4, frame_ms=40):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))

        consume_task = asyncio.ensure_future(consume())
        # Let presentation start (idle yields) before audio arrives, as
        # in a real call where the mic path takes over a second; pushing
        # at t=0 races the first idle draw against the first poke for
        # the single engine executor.
        for _ in range(200):
            if items:
                break
            await asyncio.sleep(0.005)
        assert items
        push_task = asyncio.ensure_future(push_all())
        try:
            for _ in range(400):
                if _speech_audio(items):
                    break
                await asyncio.sleep(0.005)
            # The first speech frame presents while the poke still holds
            # the rest of its batch open on the engine thread.
            assert _speech_audio(items)
            assert fake.pump_holding.is_set()
            assert not fake.pump_returned.is_set()
            fake.batch_gate.set()
            await asyncio.wait_for(push_task, timeout=20)
            await asyncio.wait_for(ended.wait(), timeout=20)
            # Every streamed frame presents exactly once: no loss, no
            # duplicate queueing of the returned batch. The drained
            # queues at segment end are the guard a re-queued batch
            # would trip (it would sit behind the ends-reply frame,
            # still queued when the end presents).
            assert len(_speech_audio(items)) == 10
            assert fake.streamed == 10
            assert drained_at_end == [(0, 0)]
        finally:
            fake.batch_gate.set()
            await gen.aclose()
            for task in (push_task, consume_task):
                if not task.done():
                    task.cancel()

    asyncio.run(scenario())


def test_streaming_poke_interrupt_drops_frames_drawn_after_it():
    async def scenario() -> None:
        fake = StreamingEngine()
        gen = make_generator(fake)
        items: list = []
        ended = asyncio.Event()

        async def consume() -> None:
            async for item in gen:
                items.append(item)
                if isinstance(item, AudioSegmentEnd):
                    ended.set()
                    return

        async def push_all() -> None:
            for frame in tone_frames(16000, 0.4, frame_ms=40):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))

        consume_task = asyncio.ensure_future(consume())
        for _ in range(200):
            if items:
                break
            await asyncio.sleep(0.005)
        assert items
        push_task = asyncio.ensure_future(push_all())
        try:
            for _ in range(400):
                if _speech_audio(items):
                    break
                await asyncio.sleep(0.005)
            assert _speech_audio(items)
            assert fake.pump_holding.is_set()
            yielded_at_interrupt = len(_speech_audio(items))
            gen.clear()
            fake.batch_gate.set()
            await asyncio.wait_for(ended.wait(), timeout=20)
            # Frames the held poke drew across the interrupt never
            # present; the segment ends interrupted. The poke did go
            # on to stream more frames after the gate released (the
            # interrupt discards unfed audio, so not all ten draw),
            # but only the pre-interrupt yield (plus at most one
            # frame already popped and pacing) presents.
            assert len(_speech_audio(items)) <= yielded_at_interrupt + 1
            assert len(_speech_audio(items)) < 10
            assert fake.streamed > len(_speech_audio(items))
            assert items[-1].interrupted is True
        finally:
            fake.batch_gate.set()
            await gen.aclose()
            for task in (push_task, consume_task):
                if not task.done():
                    task.cancel()

    asyncio.run(scenario())


class _GatedPopleftDeque(deque):
    """Deque whose first loop-role `popleft` pauses mid-move until released.

    Holds the interleaving open at exactly the point where an unlocked
    `_top_up_queue` has popped a frame but not yet appended it, which
    is where a concurrent streaming callback moving the next frame
    swaps adjacent frames in `_queue`.
    """

    def __init__(self, *args, entered, gate):
        super().__init__(*args)
        self._entered = entered
        self._gate = gate
        self._armed = True

    def popleft(self):
        result = super().popleft()
        if self._armed and threading.current_thread().name == "loop-role":
            self._armed = False
            self._entered.set()
            self._gate.wait(timeout=5)
        return result


def test_top_up_queue_never_swaps_frames_under_streaming_callback():
    class Sentinel:
        pass

    def scenario(initial, loop_call, extra, expected):
        fake = FakeEngine()
        gen = make_generator(fake)
        entered = threading.Event()
        gate = threading.Event()
        gen._pending = _GatedPopleftDeque(
            list(initial), entered=entered, gate=gate
        )
        gen._queue = deque()
        outcome: dict = {}

        def loop_role():
            try:
                loop_call(gen)
            except Exception as exc:  # noqa: BLE001 - surfaced below
                outcome["loop_error"] = exc

        def callback_role():
            entered.wait(timeout=5)
            with gen._stream_lock:
                gen._pending.append(extra)
                gen._top_up_queue()

        loop_thread = threading.Thread(
            target=loop_role, name="loop-role", daemon=True
        )
        loop_thread.start()
        assert entered.wait(timeout=5)
        callback_thread = threading.Thread(
            target=callback_role, name="callback-role", daemon=True
        )
        callback_thread.start()
        # Give the callback its chance to move its frame while the loop
        # thread is paused between popleft and append. With the lock
        # held across the loop thread's move, the callback waits and
        # its frame lands behind, never ahead.
        time.sleep(0.3)
        gate.set()
        loop_thread.join(timeout=5)
        callback_thread.join(timeout=5)
        assert not loop_thread.is_alive()
        assert not callback_thread.is_alive()
        assert "loop_error" not in outcome
        assert list(gen._queue) == expected

    first, second, third = Sentinel(), Sentinel(), Sentinel()
    # Loop-top top-up over already-pending frames.
    scenario(
        [first, second], lambda gen: gen._top_up_queue(), third, [first, second, third]
    )
    # Pumped-batch extend plus top-up (`_queue_pumped`).
    scenario(
        [first],
        lambda gen: gen._queue_pumped([second]),
        third,
        [first, second, third],
    )
