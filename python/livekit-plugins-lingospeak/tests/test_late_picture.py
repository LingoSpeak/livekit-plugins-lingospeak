"""A late picture must not interrupt the reply's sound.

The fake engine draws each picture just before its slot, like a helper that keeps up,
ends every reply on a silent fade tail, and pauses before chosen pictures. The sound has to run on unchanged, without inserted
silence or repeated samples, and the pictures have to get back in step.
"""

from __future__ import annotations

import asyncio
import logging
import time
from array import array

import pytest
from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd

from livekit.plugins.lingospeak import LingospeakAvatarConfig, LingospeakVideoGenerator
from livekit.plugins.lingospeak._engine import EngineError, EngineFrame
from livekit.plugins.lingospeak._resample import (
    Resampler,
    float_to_int16_bytes,
    int16_to_float,
)
from livekit.plugins.lingospeak.avatar import HELD_SOUND_MAX_FRAMES

RATE = 24000
CHUNK = RATE // 25
SLOT_SAMPLES = 48000 // 25
# The helper draws this many silent pictures past a flushed reply's audio.
TAIL = 10


class PausingEngine:
    """One picture per poke, drawn shortly before its slot unless paused."""

    helper_version = None
    broken = False

    def __init__(self, pauses: dict[int, float]) -> None:
        self.pauses = dict(pauses)
        self.resumed: list[float] = []
        self.interrupt(None)

    def feed(self, samples, sample_rate):
        if not self.replies or self.replies[-1][1]:
            self.replies.append([[], False])
        self.replies[-1][0].extend(
            samples[i : i + CHUNK] for i in range(0, len(samples), CHUNK)
        )

    def flush_tail(self):
        self.replies[-1][0].extend(array("f", bytes(4 * CHUNK)) for _ in range(TAIL))
        self.replies[-1][1] = True

    def interrupt(self, presented=None):
        self.replies: list[list] = []
        self.position = 0
        self.drawn = 0
        self.started_at = None

    def pump_frames(self, presented=None):
        chunks, flushed = self.replies[0] if self.replies else ([], False)
        k = self.position
        if len(chunks) < k + (1 if flushed else 3):
            return [self.idle_frame()]
        if self.started_at is None:
            self.started_at = time.monotonic()
        pause = self.pauses.pop(self.drawn, None)
        if pause is not None:
            time.sleep(pause)
            self.resumed.append(time.monotonic())
        due = self.started_at + self.drawn * 0.04 - 0.03
        time.sleep(max(0.002, due - time.monotonic()))
        self.drawn += 1
        self.position += 1
        ends = flushed and self.position == len(chunks)
        speech = not flushed or k < len(chunks) - TAIL
        frame = self._frame(k, chunks[k], speech=speech, ends=ends)
        if ends:
            self.replies.pop(0)
            self.position = 0
        return [frame]

    def idle_frame(self, presented=None):
        return self._frame(255, array("f", bytes(4 * CHUNK)), idle=True)

    def _frame(self, tag, audio, *, speech=False, idle=False, ends=False):
        return EngineFrame(
            bgra=bytes([tag]) * 16,
            width=2,
            height=2,
            audio_rate=RATE,
            audio=array("f", audio),
            is_speech=speech,
            idle=idle,
            ends_reply=ends,
        )

    def set_state(self, state_code):
        pass

    def close(self):
        pass


def _speech(chunks: int, start: int = 0) -> bytes:
    """A ramp, so that a repeated, dropped or silenced stretch changes the stream."""
    return array(
        "h", (1000 + (start + i) % 20000 for i in range(chunks * CHUNK))
    ).tobytes()


def _published(pcm: bytes) -> bytes:
    """What a reply publishes: its own audio, then the silent fade tail."""
    pcm += bytes(TAIL * CHUNK * 2)
    resampler = Resampler(RATE, 48000)
    samples = resampler.process(int16_to_float(pcm))
    samples.extend(resampler.finish())
    return float_to_int16_bytes(samples)


async def _push(gen, pcm: bytes) -> None:
    step = CHUNK * 2 * 2
    for i in range(0, len(pcm), step):
        data = pcm[i : i + step]
        await gen.push_audio(rtc.AudioFrame(data, RATE, 1, len(data) // 2))


class _Run:
    """The generator's output as (time, item), and its playback_finished events."""

    def __init__(self, engine):
        config = LingospeakAvatarConfig(avatar_package="unused", width=2, height=2)
        self.gen = LingospeakVideoGenerator(config, engine=engine)
        self.items: list = []
        self.finished: list = []
        self.ended = asyncio.Event()
        self.gen.on("playback_finished", self.finished.append)

    async def __aenter__(self):
        async def consume():
            async for item in self.gen:
                self.items.append((time.monotonic(), item))
                if isinstance(item, AudioSegmentEnd):
                    self.ended.set()

        self.consumer = asyncio.create_task(consume())
        await asyncio.sleep(0.1)
        return self

    async def __aexit__(self, *exc):
        await self.gen.aclose()
        self.consumer.cancel()
        await asyncio.gather(self.consumer, return_exceptions=True)

    def sound(self):
        """The published audio from the first sample of reply sound to the last."""
        frames = [item for _, item in self.items if isinstance(item, rtc.AudioFrame)]
        silent = [hasattr(f, "_lingospeak_silence") for f in frames]
        first = silent.index(False)
        last = len(silent) - 1 - silent[::-1].index(False)
        inside = frames[first : last + 1]
        return (
            b"".join(bytes(f.data) for f in inside if not hasattr(f, "_lingospeak_silence")),
            sum(silent[first : last + 1]),
        )

    def mouth(self):
        """(time, sound slot, picture shown) for every picture from the first one."""
        samples = 0
        out = []
        for when, item in self.items:
            if isinstance(item, AudioSegmentEnd):
                break
            if isinstance(item, rtc.AudioFrame) and not hasattr(item, "_lingospeak_silence"):
                samples += item.samples_per_channel
            elif isinstance(item, rtc.VideoFrame) and samples:
                out.append((when, round(samples / SLOT_SAMPLES) - 1, item.data[0]))
        return out


def test_late_pictures_leave_the_sound_whole_and_the_mouth_catches_up():
    pcm = _speech(75)

    async def scenario():
        engine = PausingEngine({12: 0.08, 30: 0.2, 48: 0.6})
        async with _Run(engine) as run:
            await _push(run.gen, pcm)
            await run.gen.flush_segment()
            await asyncio.wait_for(run.ended.wait(), timeout=10)
        return engine, run

    engine, run = asyncio.run(scenario())
    sound, silent = run.sound()
    assert silent == 0
    assert sound == _published(pcm)
    mouth = run.mouth()
    stats = run.gen.stats
    assert stats["held_sound_frames"] >= 15
    assert stats["late_pictures_dropped"] == stats["held_sound_frames"]
    # Held, never ahead, and in step again soon after each pause.
    assert all(picture <= slot for _, slot, picture in mouth)
    for resumed in engine.resumed:
        assert all(
            picture == slot
            for when, slot, picture in mouth
            if resumed + 0.4 < when < resumed + 0.6
        )
    assert mouth[-1][1] == mouth[-1][2] == 74 + TAIL
    assert [e.playback_position for e in run.finished] == [pytest.approx(3.4)]
    assert not run.finished[0].interrupted


def test_interrupt_under_a_held_picture_leaves_no_audio_behind():
    first, second = _speech(75), _speech(25, start=7000)

    async def scenario():
        engine = PausingEngine({10: 0.6})
        async with _Run(engine) as run:
            await _push(run.gen, first[: 40 * CHUNK * 2])
            while run.gen.stats["held_sound_frames"] < 4:
                await asyncio.sleep(0.005)
            heard_ms = run.gen.clear()
            await asyncio.wait_for(run.ended.wait(), timeout=5)
            before = len(run.items)
            run.ended.clear()
            await asyncio.sleep(0.8)
            await _push(run.gen, second)
            await run.gen.flush_segment()
            await asyncio.wait_for(run.ended.wait(), timeout=10)
        return run, heard_ms, before

    run, heard_ms, before = asyncio.run(scenario())
    cut = next(
        i for i, (_, item) in enumerate(run.items) if isinstance(item, AudioSegmentEnd)
    )
    heard = [
        item
        for _, item in run.items[:cut]
        if isinstance(item, rtc.AudioFrame) and not hasattr(item, "_lingospeak_silence")
    ]
    assert heard_ms == len(heard) * 40
    assert run.finished[0].interrupted
    assert run.finished[0].playback_position == pytest.approx(heard_ms / 1000)
    after = b"".join(
        bytes(item.data)
        for _, item in run.items[before:]
        if isinstance(item, rtc.AudioFrame) and not hasattr(item, "_lingospeak_silence")
    )
    assert after == _published(second)


def test_a_stuck_engine_stops_the_held_sound_after_two_seconds():
    pcm = _speech(100)

    async def scenario():
        engine = PausingEngine({10: 3.0})
        async with _Run(engine) as run:
            await _push(run.gen, pcm)
            await run.gen.flush_segment()
            await asyncio.wait_for(run.ended.wait(), timeout=20)
        return run

    run = asyncio.run(scenario())
    sound, silent = run.sound()
    # 3 s of pause: 2 s of held sound, then silence until the engine is back
    # (a few more held frames while it catches up).
    held = run.gen.stats["held_sound_frames"]
    assert HELD_SOUND_MAX_FRAMES <= held < HELD_SOUND_MAX_FRAMES + 10
    assert silent >= 10
    assert sound == _published(pcm)
    assert [e.playback_position for e in run.finished] == [pytest.approx(4.4)]


def test_a_fade_tail_leaves_the_next_replys_kept_sound_alone():
    first, second = _speech(50), _speech(50, start=7000)

    async def scenario():
        # Picture 72 is the second reply's thirteenth.
        engine = PausingEngine({50 + TAIL + 12: 0.3})
        async with _Run(engine) as run:
            await _push(run.gen, first)
            await run.gen.flush_segment()
            await _push(run.gen, second)
            await run.gen.flush_segment()
            while len(run.finished) < 2:
                await asyncio.sleep(0.05)
        return run

    run = asyncio.run(asyncio.wait_for(scenario(), timeout=20))
    replies: list[list] = [[]]
    for _, item in run.items:
        if isinstance(item, AudioSegmentEnd):
            replies.append([])
        elif isinstance(item, rtc.AudioFrame) and not hasattr(item, "_lingospeak_silence"):
            replies[-1].append(bytes(item.data))
    assert run.gen.stats["held_sound_frames"] > 0
    assert b"".join(replies[0]) == _published(first)
    assert b"".join(replies[1]) == _published(second)


def test_each_reply_that_held_a_picture_logs_its_figures_once(caplog):
    caplog.set_level(logging.INFO, logger="livekit.plugins.lingospeak")

    async def scenario():
        # Picture 60 is the second reply's first; only the first reply is late.
        engine = PausingEngine({10: 0.4})
        async with _Run(engine) as run:
            await _push(run.gen, _speech(50))
            await run.gen.flush_segment()
            await _push(run.gen, _speech(25))
            await run.gen.flush_segment()
            while len(run.finished) < 2:
                await asyncio.sleep(0.05)
        return run

    run = asyncio.run(asyncio.wait_for(scenario(), timeout=20))
    lines = [r for r in caplog.records if r.getMessage().startswith("held pictures:")]
    assert [r.levelno for r in lines] == [logging.INFO]
    reply, longest, call, call_longest = lines[0].args
    assert reply == call == run.gen.stats["held_sound_frames"] > 0
    assert longest == call_longest
    # A 400 ms pause is one hold of several pictures.
    assert 200 <= longest <= reply * 40


def test_a_late_feed_failure_at_the_flush_ends_the_reply_once():
    class FailingLastFeed(PausingEngine):
        def feed(self, samples, sample_rate):
            if len(samples) < CHUNK:
                time.sleep(0.05)
                raise EngineError("feed failed")
            super().feed(samples, sample_rate)

    async def scenario():
        async with _Run(FailingLastFeed({})) as run:
            await _push(run.gen, _speech(5) + bytes(200))
            await run.gen.flush_segment()
            await asyncio.sleep(1.5)
        return run

    run = asyncio.run(scenario())
    ends = [item for _, item in run.items if isinstance(item, AudioSegmentEnd)]
    assert [end.interrupted for end in ends] == [True]
