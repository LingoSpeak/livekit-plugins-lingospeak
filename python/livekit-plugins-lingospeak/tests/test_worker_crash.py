"""Worker crash behaviour: a dead engine helper ends the session, bounded.

The fake engine dies on command (every call raises EngineError, as the
subprocess engine does after the helper process is killed). The generator
must stop within the consecutive-error budget, yield at most one
interrupted segment end, flush exactly one final metered interval and
fire the fatal callback once; the standalone worker then disconnects its
room so `wait_closed()` returns, and the Agents session shuts its job
down (or closes itself outside a job). Transient failures below the
budget recover without any of that.
"""

from __future__ import annotations

import asyncio
import math
from array import array
from types import SimpleNamespace

import pytest
from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd

from livekit.plugins.lingospeak import (
    AvatarWorker,
    LeaseGuard,
    LingospeakAvatarConfig,
    LingospeakAvatarSession,
    LingospeakVideoGenerator,
    MeteringSession,
)
from livekit.plugins.lingospeak._engine import EngineError, EngineFrame
from livekit.plugins.lingospeak.avatar import ENGINE_ERROR_BUDGET
from livekit.plugins.lingospeak.metering import HostedLease
from livekit.plugins.lingospeak._resample import float_to_int16_bytes


class DyingEngine:
    """Works until `die()` is called, then every call raises EngineError."""

    def __init__(self) -> None:
        self.pending = array("f")
        self.rate = 16000
        self.flushed = False
        self.dead = False
        self.closes = 0
        self.feed_calls = 0

    def die(self) -> None:
        self.dead = True

    def _check(self) -> None:
        if self.dead:
            raise EngineError("the helper exited unexpectedly (EOF)")

    def feed(self, samples: array, sample_rate: int) -> None:
        self._check()
        self.feed_calls += 1
        self.rate = sample_rate
        self.pending.extend(samples)

    def flush_tail(self) -> None:
        self._check()
        self.flushed = True

    def interrupt(self, presented=None) -> None:
        self._check()
        self.pending = array("f")
        self.flushed = False

    def pump_frames(self, presented=None) -> list[EngineFrame]:
        self._check()
        chunk = int(self.rate * 0.04)
        frames: list[EngineFrame] = []
        while len(self.pending) >= chunk:
            piece = self.pending[:chunk]
            del self.pending[:chunk]
            frames.append(self._frame(piece, ends=False))
        if self.flushed:
            self.flushed = False
            if self.pending:
                piece = self.pending[:]
                self.pending = array("f")
                piece.extend([0.0] * (chunk - len(piece)))
                frames.append(self._frame(piece, ends=True))
            elif frames:
                frames[-1].ends_reply = True
        return frames

    def _frame(self, piece: array, *, ends: bool) -> EngineFrame:
        return EngineFrame(
            bgra=bytes([7]) * (16 * 16 * 4),
            width=16,
            height=16,
            audio_rate=self.rate,
            audio=array("f", piece),
            is_speech=any(abs(s) > 0.05 for s in piece),
            ends_reply=ends,
        )

    def idle_frame(self, presented=None) -> EngineFrame:
        self._check()
        return EngineFrame(
            bgra=bytes([255]) * (16 * 16 * 4),
            width=16,
            height=16,
            audio_rate=16000,
            audio=array("f", [0.0] * 640),
            idle=True,
        )

    def close(self) -> None:
        self.closes += 1


class DieOnSecondPumpEngine(DyingEngine):
    """Draws two speech frames, then dies on the next pump (mid-reply kill)."""

    def __init__(self) -> None:
        super().__init__()
        self.pump_calls = 0

    def pump_frames(self, presented=None) -> list[EngineFrame]:
        self.pump_calls += 1
        if self.pump_calls == 3:
            self.die()
        if self.dead:
            raise EngineError("the helper exited unexpectedly (EOF)")
        if self.pump_calls == 2:
            chunk = int(self.rate * 0.04)
            piece = array("f", [0.3] * chunk)
            return [self._frame(piece, ends=False), self._frame(piece, ends=False)]
        return []


class FlakyEngine(DyingEngine):
    """Fails the next `failures_left` pump/idle calls, then works again."""

    def __init__(self) -> None:
        super().__init__()
        self.failures_left = 0

    def _check(self) -> None:
        if self.failures_left > 0:
            self.failures_left -= 1
            raise EngineError("transient engine failure")
        super()._check()


class RecordingReporter:
    def __init__(self) -> None:
        self.intervals = []
        self.renew_calls = 0

    async def report(self, interval):
        self.intervals.append(interval)
        return None


def make_metering(reporter: RecordingReporter) -> MeteringSession:
    lease = HostedLease(
        lease_id="lease-crash-1",
        epoch=1,
        fence=1,
        room="ses_crash",
        session_id="ses_crash",
        worker_id="lingospeak-avatar",
        dispatch_job_id="job-1",
        rate_revision="rev1",
        expires_at_unix_ms=4_102_444_800_000,
        stop_after_ms=3_600_000,
    )
    return MeteringSession(
        LeaseGuard(lease, enabled=True),
        reporter,
        report_interval_s=60.0,
        drain_timeout_s=1.0,
    )


def make_generator(engine, *, metering=None, on_fatal=None):
    config = LingospeakAvatarConfig(avatar_package="unused", fps=1000.0)
    if metering is not None:
        return LingospeakVideoGenerator(
            config, engine=engine, metering=metering, on_engine_fatal=on_fatal
        )
    return LingospeakVideoGenerator(config, engine=engine, on_engine_fatal=on_fatal)


async def collect_bounded(agen, timeout_s: float = 5.0, limit: int = 2000):
    items = []

    async def _collect() -> None:
        async for item in agen:
            items.append(item)
            if len(items) > limit:
                raise AssertionError("generator yielded without bound after engine death")

    await asyncio.wait_for(_collect(), timeout=timeout_s)
    return items


def tone(rate: int, seconds: float):
    n = int(rate * seconds)
    samples = array("f", (0.3 * math.sin(2 * math.pi * 300 * i / rate) for i in range(n)))
    return rtc.AudioFrame(float_to_int16_bytes(samples), rate, 1, n)


def test_idle_engine_death_ends_generator_and_flushes_final_once() -> None:
    async def scenario() -> None:
        engine = DyingEngine()
        reporter = RecordingReporter()
        metering = make_metering(reporter)
        fatal_calls: list[str] = []
        gen = make_generator(
            engine, metering=metering, on_fatal=lambda: fatal_calls.append("fatal")
        )
        agen = gen.__aiter__()

        async def die_soon() -> None:
            await asyncio.sleep(0.15)
            engine.die()

        killer = asyncio.create_task(die_soon())
        items = await collect_bounded(agen)
        await killer
        assert gen.stats["engine_fatal"] == 1
        assert gen.stats["engine_errors"] >= ENGINE_ERROR_BUDGET
        assert fatal_calls == ["fatal"]
        finals = [iv for iv in reporter.intervals if iv.final]
        assert len(finals) == 1
        # No interval accrues after the crash: reporter stays frozen.
        count_at_death = len(reporter.intervals)
        await asyncio.sleep(0.2)
        assert len(reporter.intervals) == count_at_death
        assert all(iv.speaking_ms == 0 for iv in reporter.intervals)
        await gen.aclose()
        assert metering._closed

    asyncio.run(scenario())


def test_mid_speech_engine_death_yields_one_interrupted_end_then_stops() -> None:
    async def scenario() -> None:
        engine = DieOnSecondPumpEngine()
        reporter = RecordingReporter()
        metering = make_metering(reporter)
        fatal_calls: list[str] = []
        gen = make_generator(
            engine, metering=metering, on_fatal=lambda: fatal_calls.append("fatal")
        )
        await gen.push_audio(tone(16000, 0.2))
        await gen.push_audio(AudioSegmentEnd(interrupted=False))

        items: list = []
        video_seen = 0

        async def consume_until_death_stops() -> None:
            nonlocal video_seen
            async for item in gen:
                items.append(item)
                if isinstance(item, rtc.VideoFrame):
                    video_seen += 1
                if len(items) > 2000:
                    raise AssertionError("generator yielded without bound after engine death")

        await asyncio.wait_for(consume_until_death_stops(), timeout=5.0)
        assert video_seen >= 2
        ends = [i for i in items if isinstance(i, AudioSegmentEnd)]
        assert len(ends) == 1
        assert ends[0].interrupted is True
        assert fatal_calls == ["fatal"]
        finals = [iv for iv in reporter.intervals if iv.final]
        assert len(finals) == 1
        final_speaking = finals[0].speaking_ms
        count_at_death = len(reporter.intervals)
        await asyncio.sleep(0.2)
        assert len(reporter.intervals) == count_at_death
        assert [iv.speaking_ms for iv in reporter.intervals if iv.final] == [final_speaking]
        await gen.aclose()

    asyncio.run(scenario())


def test_transient_engine_errors_below_budget_recover() -> None:
    async def scenario() -> None:
        engine = FlakyEngine()
        fatal_calls: list[str] = []
        gen = make_generator(engine, on_fatal=lambda: fatal_calls.append("fatal"))
        agen = gen.__aiter__()

        async def fail_twice_then_observe() -> None:
            engine.failures_left = ENGINE_ERROR_BUDGET - 1
            seen_idle = 0
            async for item in agen:
                if isinstance(item, rtc.VideoFrame):
                    seen_idle += 1
                    if seen_idle >= 3:
                        return
            raise AssertionError("generator ended during transient failures")

        await asyncio.wait_for(fail_twice_then_observe(), timeout=5.0)
        assert fatal_calls == []
        assert gen.stats["engine_fatal"] == 0
        await gen.aclose()

    asyncio.run(scenario())


def test_feed_after_death_is_counted_not_raised() -> None:
    async def scenario() -> None:
        engine = DyingEngine()
        gen = make_generator(engine)
        engine.die()
        # Push paths swallow EngineError (counted); the runner read task
        # must not die silently on the first dead feed.
        await gen.push_audio(tone(16000, 0.08))
        await gen.push_audio(AudioSegmentEnd(interrupted=False))
        assert gen.stats["engine_errors"] >= 1
        items = await collect_bounded(gen.__aiter__())
        assert gen.stats["engine_fatal"] == 1
        # Nothing ever played, so no segment end is owed; the iteration
        # simply stops (the fatal callback ends the session around it).
        assert items == []
        await gen.aclose()

    asyncio.run(scenario())


def test_avatar_worker_disconnects_room_on_engine_death() -> None:
    async def scenario() -> None:
        disconnected: list[str] = []

        class FakeRoom:
            def __init__(self) -> None:
                self._connected = True

            def isconnected(self) -> bool:
                return self._connected

            async def disconnect(self) -> None:
                self._connected = False
                disconnected.append("room")

        worker = AvatarWorker(SimpleNamespace())
        worker._room = FakeRoom()
        worker._disconnected = asyncio.Event()
        worker._handle_generator_fatal()
        await asyncio.wait_for(worker.wait_closed(), timeout=5.0)
        assert disconnected == ["room"]

    asyncio.run(scenario())


def test_avatar_session_fatal_shuts_job_down() -> None:
    async def scenario() -> None:
        shutdowns: list[str] = []

        class FakeJobContext:
            @staticmethod
            def shutdown(reason: str = "") -> None:
                shutdowns.append(reason)

        import livekit.agents.job as job_module

        original = job_module.get_job_context

        def fake_get_job_context(required: bool = True):
            return FakeJobContext

        job_module.get_job_context = fake_get_job_context
        try:
            session = LingospeakAvatarSession(SimpleNamespace())
            session._handle_generator_fatal()
            await asyncio.sleep(0.1)
        finally:
            job_module.get_job_context = original
        assert shutdowns == ["avatar engine failed"]

    asyncio.run(scenario())


def test_avatar_session_fatal_without_job_closes_itself() -> None:
    async def scenario() -> None:
        closed: list[str] = []

        class FakeRunner:
            async def aclose(self) -> None:
                closed.append("runner")

        class FakeGenerator:
            async def aclose(self) -> None:
                closed.append("generator")

        class FakeRoom:
            def isconnected(self) -> bool:
                return True

            async def disconnect(self) -> None:
                closed.append("room")

        session = LingospeakAvatarSession(SimpleNamespace())
        session._runner = FakeRunner()
        session._generator = FakeGenerator()
        session._worker_room = FakeRoom()
        session._started = True
        # Base-class aclose needs room/agent_session None-safe handling:
        # both default to None here, so super().aclose() is a no-op tail.
        session._handle_generator_fatal()
        deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline and not closed:
            await asyncio.sleep(0.02)
        assert closed == ["runner", "generator", "room"]
        assert session._generator is None

    asyncio.run(scenario())
