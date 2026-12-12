"""Unit tests for the LingoSpeak plugin against a fake engine.

The fake implements the same engine protocol as the helper subprocess, turning fed
40 ms chunks into tagged frames. These tests pin the generator contract (segment
endings, interruption with no stale frames, bounded queue drop-oldest, teardown)
without a Rust binary, an avatar package, or a network.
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
    LingospeakAvatarConfig,
    LingospeakAvatarSession,
    LingospeakVideoGenerator,
)
from livekit.plugins.lingospeak._engine import EngineError, EngineFrame, SubprocessEngine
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
        self.closes = 0

    def feed(self, samples: array, sample_rate: int) -> None:
        self.rate = sample_rate
        self.pending.extend(samples)

    def flush_tail(self) -> None:
        self.flushed = True
        self.flush_count += 1

    def interrupt(self) -> None:
        self.interrupts += 1
        self.pending = array("f")
        self.flushed = False

    def pump_frames(self) -> list[EngineFrame]:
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

    def idle_frame(self) -> EngineFrame:
        return EngineFrame(
            bgra=bytes([255]) * (512 * 512 * 4),
            width=512,
            height=512,
            audio_rate=16000,
            audio=array("f", [0.0] * 640),
            idle=True,
        )

    def close(self) -> None:
        self.closes += 1


def make_generator(fake: FakeEngine, **overrides) -> LingospeakVideoGenerator:
    config = LingospeakAvatarConfig(avatar_package="unused", fps=1000.0, **overrides)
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


def test_backpressure_drops_oldest_and_keeps_the_newest():
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake, max_queued_frames=5)
        try:
            for frame in tone_frames(24000, 1.0):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            items = await collect_until_segment_end(gen.__aiter__())
            videos = [i for i in items if isinstance(i, rtc.VideoFrame)]
            assert len(videos) == 5
            assert gen.stats["frames_dropped"] >= 20
            assert bytes(videos[0].data)[0] == 20
        finally:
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
