"""the voice-clock fix proof: audio is the master clock.

With a slow engine (draws 1.5x too slow for a window of frames, plus one
500 ms stall), the generator must present the full voice with zero added
silent samples, hold the last picture while draws are outstanding, drop
pictures that land more than two frame periods stale, and present real
speech pictures again within the two-frame (80 ms) lag tolerance once
the stall clears.
"""
import asyncio
import math
import time
from array import array
from collections import deque

from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd
from livekit.plugins.lingospeak._engine import EngineFrame
from livekit.plugins.lingospeak.avatar import (
    VIDEO_LAG_TOLERANCE_FRAMES,
    LingospeakAvatarConfig,
    LingospeakVideoGenerator,
)

WIDTH = HEIGHT = 64
RATE = 24000
CHUNK = RATE * 40 // 1000
LOOKAHEAD = 3
SPEECH_S = 8.0
CHUNKS = int(SPEECH_S * 25)


class TimedDrawEngine:
    """One drawn frame per fed chunk, lookahead-gated, batch-atomic draws."""

    def __init__(self):
        self.helper_version = "0.2.42"
        self.broken = False
        self._pieces = deque()
        self._pending = array("f")
        self._fed = 0
        self._drawn = 0
        self._flushed = False
        self.draw_s = 0.01
        self.slow_range = (40, 90)  # drawn indexes drawn at 60 ms (1.5x)
        self.stall_at_drawn = 110
        self.stall_end = None
        self._stalled = False
        self._lag = 0

    def report_lag(self, lag):
        """Jump-ahead like the helper: pictures the voice has passed become holds."""
        self._lag = lag

    def feed(self, samples, sample_rate):
        self._pending.extend(samples)
        while len(self._pending) >= CHUNK:
            self._pieces.append(self._pending[:CHUNK])
            del self._pending[:CHUNK]
            self._fed += 1

    def flush_tail(self):
        self._flushed = True
        if self._pending:
            piece = self._pending[:]
            self._pending = array("f")
            piece.extend([0.0] * (CHUNK - len(piece)))
            self._pieces.append(piece)
            self._fed += 1

    def interrupt(self, presented=None):
        self._pieces.clear()
        self._pending = array("f")
        self._fed = 0
        self._drawn = 0
        self._flushed = False

    def set_state(self, code):
        pass

    def close(self):
        pass

    def pump_frames(self, presented=None):
        if (
            self.stall_at_drawn is not None
            and self._drawn >= self.stall_at_drawn
            and not self._stalled
        ):
            self._stalled = True
            time.sleep(0.5)
            self.stall_end = time.monotonic()
        frames = []
        jump_to = self._drawn + self._lag if self._lag > VIDEO_LAG_TOLERANCE_FRAMES else 0
        self._lag = 0
        while self._pieces and (
            self._flushed or len(self._pieces) > LOOKAHEAD
        ):
            piece = self._pieces.popleft()
            index = self._drawn
            self._drawn += 1
            if 0 < index < jump_to and not (self._flushed and index == self._fed - 1):
                frames.append(
                    EngineFrame(
                        bgra=b"",
                        width=WIDTH,
                        height=HEIGHT,
                        audio_rate=RATE,
                        audio=array("f", piece),
                        is_speech=any(abs(s) > 0.05 for s in piece),
                        hold=True,
                    )
                )
                continue
            slow = (
                self.slow_range is not None
                and self.slow_range[0] <= index < self.slow_range[1]
            )
            time.sleep(0.06 if slow else self.draw_s)
            frames.append(
                EngineFrame(
                    bgra=bytes([index % 256]) * (WIDTH * HEIGHT * 4),
                    width=WIDTH,
                    height=HEIGHT,
                    audio_rate=RATE,
                    audio=array("f", piece),
                    is_speech=any(abs(s) > 0.05 for s in piece),
                    ends_reply=self._flushed and index == self._fed - 1,
                )
            )
        return frames

    def idle_frame(self, presented=None):
        return EngineFrame(
            bgra=bytes([255]) * (WIDTH * HEIGHT * 4),
            width=WIDTH,
            height=HEIGHT,
            audio_rate=RATE,
            audio=array("f", [0.0] * CHUNK),
            idle=True,
        )


class LeadInEngine(TimedDrawEngine):
    """Prepends two non-speech lead-in frames to the reply's first batch.

    Mirrors the real helper, whose first handed-out frames of a reply
    are mouth-lead lead-ins carrying no chunk audio of their own.
    """

    def __init__(self):
        super().__init__()
        self._lead_pending = 2

    def pump_frames(self, presented=None):
        frames = super().pump_frames(presented)
        if frames and self._lead_pending:
            leads = [
                EngineFrame(
                    bgra=bytes([254]) * (WIDTH * HEIGHT * 4),
                    width=WIDTH,
                    height=HEIGHT,
                    audio_rate=RATE,
                    audio=array("f", [0.0] * CHUNK),
                    is_speech=False,
                )
                for _ in range(self._lead_pending)
            ]
            self._lead_pending = 0
            return leads + frames
        return frames


def _tone(seconds):
    n = int(RATE * seconds)
    return array(
        "f", (0.3 * math.sin(2 * math.pi * 300 * i / RATE) for i in range(n))
    )


def test_slow_engine_and_stall_add_no_silence_and_lag_recovers():
    async def scenario():
        engine = TimedDrawEngine()
        config = LingospeakAvatarConfig(
            avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT
        )
        gen = LingospeakVideoGenerator(config, engine=engine)
        events = []
        t_start = time.monotonic()

        async def consume():
            async for item in gen:
                events.append((time.monotonic(), item))
                if isinstance(item, AudioSegmentEnd):
                    return

        async def produce():
            await gen.push_pcm(_tone(SPEECH_S), RATE)
            await gen.flush_segment()

        consumer = asyncio.create_task(consume())
        producer = asyncio.create_task(produce())
        try:
            await asyncio.wait_for(producer, timeout=30)
            await asyncio.wait_for(consumer, timeout=60)
            return events, engine, dict(gen.stats), t_start
        finally:
            await gen.aclose()
            await asyncio.gather(consumer, producer, return_exceptions=True)

    events, engine, stats, t_start = asyncio.run(scenario())
    assert engine.stall_end is not None, "stall never fired"

    audio_frames = 0
    audio_ms = 0.0
    first_audio_at = None
    last_real_chunk = -1
    presented_after_stall = 0
    for when, item in events:
        if isinstance(item, AudioSegmentEnd):
            break
        if isinstance(item, rtc.AudioFrame):
            assert not getattr(item, "_lingospeak_silence", False), (
                "silence frame yielded inside the reply"
            )
            assert any(item.data), "all-zero audio frame yielded inside the reply"
            if first_audio_at is None:
                first_audio_at = when - t_start
            audio_frames += 1
            audio_ms += item.samples_per_channel * 1000.0 / item.sample_rate
        elif isinstance(item, rtc.VideoFrame) and item.data:
            tag = item.data[0]
            if tag == 255:
                continue
            chunk = tag  # chunks < 256 here; first byte is the chunk index
            if chunk > last_real_chunk:
                # A genuinely new speech picture (not a held repeat).
                # Newest-available contract: lag may exceed tolerance
                # while draws run behind realtime, bounded by the
                # accumulated slowdown (this fake draws indexes 40..90
                # at 60 ms against a 40 ms frame period: +0.5 frame of
                # lag per slow frame, plus tolerance and margin), and
                # must recover to the tolerance once draws have caught
                # up (1 s after the stall ended; fast draws resume
                # after index 90, well before the stall at 110).
                lag = (audio_frames - 1) - chunk
                slow_so_far = max(0, min(chunk, 90) - 40 + 1) if chunk >= 40 else 0
                bound = (
                    VIDEO_LAG_TOLERANCE_FRAMES
                    if when >= engine.stall_end + 1.0
                    else VIDEO_LAG_TOLERANCE_FRAMES + slow_so_far // 2 + 2
                )
                assert lag <= bound, (
                    f"chunk {chunk} presented {lag} frames behind voice (bound {bound})"
                )
                last_real_chunk = chunk
                if when >= engine.stall_end:
                    presented_after_stall += 1
    assert first_audio_at is not None and first_audio_at < 2.0, first_audio_at
    # The full 8 s voice presents: every fed chunk, nothing silent added.
    assert audio_frames >= CHUNKS - 1, f"only {audio_frames} audio frames"
    assert audio_ms >= SPEECH_S * 1000 - 80, f"only {audio_ms:.0f} ms of voice"
    # The mouth caught up after the stall and kept presenting real shapes.
    assert presented_after_stall >= 10, presented_after_stall
    assert stats["late_video_dropped"] > 0


def test_lead_in_frames_do_not_duplicate_voice_chunks():
    # Regression (live dev proof): non-speech lead-in frames shifted
    # drawn indexes by their count; the queue-path fallback then yielded
    # drawn audio while the same chunks stayed queued and presented
    # again from the voice queue, duplicating speech throughout the
    # reply. Every fed chunk must present exactly once, in order.
    async def scenario():
        engine = LeadInEngine()
        config = LingospeakAvatarConfig(
            avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT
        )
        gen = LingospeakVideoGenerator(config, engine=engine)
        events = []

        async def consume():
            async for item in gen:
                events.append(item)
                if isinstance(item, AudioSegmentEnd):
                    return

        async def produce():
            await gen.push_pcm(_tone(SPEECH_S), RATE)
            await gen.flush_segment()

        consumer = asyncio.create_task(consume())
        producer = asyncio.create_task(produce())
        try:
            await asyncio.wait_for(producer, timeout=30)
            await asyncio.wait_for(consumer, timeout=60)
        finally:
            await gen.aclose()
            await asyncio.gather(consumer, producer, return_exceptions=True)
        return events

    events = asyncio.run(scenario())
    audios = [i for i in events if isinstance(i, rtc.AudioFrame)]
    assert len(audios) == CHUNKS, f"{len(audios)} audio frames for {CHUNKS} chunks"
    assert all(any(a.data) for a in audios), "silent audio frame yielded"


def test_one_poke_drains_queued_holds_up_to_the_next_picture():
    """The helper caps a poke at four frames; queued holds must not make the
    drawn picture behind them wait for later pokes."""

    def frame(hold):
        return EngineFrame(
            bgra=b"" if hold else bytes(WIDTH * HEIGHT * 4),
            width=0 if hold else WIDTH,
            height=0 if hold else HEIGHT,
            audio_rate=RATE,
            audio=array("f", [0.1] * CHUNK),
            is_speech=True,
            hold=hold,
        )

    class CappedEngine(TimedDrawEngine):
        def __init__(self):
            super().__init__()
            self.queued = [frame(True) for _ in range(10)] + [frame(False)]

        def pump_frames(self, presented=None):
            batch, self.queued = self.queued[:4], self.queued[4:]
            return batch

    async def scenario():
        config = LingospeakAvatarConfig(
            avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT
        )
        gen = LingospeakVideoGenerator(config, engine=CappedEngine())
        try:
            return gen._pump_with_lag(None, None)
        finally:
            await gen.aclose()

    frames = asyncio.run(scenario())
    assert [f.hold for f in frames] == [True] * 10 + [False]


def test_rest_lead_ins_do_not_fill_the_pre_roll():
    """Only speech pictures count as drawn ahead of the first word."""

    def frame(is_speech):
        return EngineFrame(
            bgra=bytes(WIDTH * HEIGHT * 4),
            width=WIDTH,
            height=HEIGHT,
            audio_rate=RATE,
            audio=array("f", [0.0] * CHUNK),
            is_speech=is_speech,
        )

    async def scenario():
        config = LingospeakAvatarConfig(
            avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT
        )
        gen = LingospeakVideoGenerator(config, engine=TimedDrawEngine())
        try:
            gen._queue_pumped([frame(False) for _ in range(6)] + [frame(True)])
            return gen._drawn_buffered_count()
        finally:
            await gen.aclose()

    assert asyncio.run(scenario()) == 1


def test_late_closing_pictures_add_no_audio_after_an_interrupt():
    """An interrupt's closing pictures can arrive after the drain gave up;
    they present as video only."""

    def closing(ends):
        return EngineFrame(
            bgra=bytes(WIDTH * HEIGHT * 4),
            width=WIDTH,
            height=HEIGHT,
            audio_rate=RATE,
            audio=array("f", [0.0] * CHUNK),
            is_speech=False,
            ends_reply=ends,
        )

    async def scenario():
        config = LingospeakAvatarConfig(
            avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT
        )
        gen = LingospeakVideoGenerator(config, engine=TimedDrawEngine())
        try:
            gen._closing_expected = True
            first = [closing(False) for _ in range(4)]
            last = [closing(False), closing(True)]
            later = closing(False)
            gen._queue_pumped(first)
            gen._queue_pumped(last)
            gen._queue_pumped([later])
            return [f.idle for f in first + last], later.idle
        finally:
            await gen.aclose()

    marked, later_idle = asyncio.run(scenario())
    assert marked == [True] * 6
    assert not later_idle, "pictures after the closing end belong to the next reply"


class HoldEngine(TimedDrawEngine):
    """Emits hold marks (no picture, the slot's own audio) for one
    window of drawn indexes, fast drawn frames elsewhere."""

    def __init__(self):
        super().__init__()
        self.slow_range = None
        self.stall_at_drawn = None
        self.draw_s = 0.005
        self.hold_range = (30, 46)

    def pump_frames(self, presented=None):
        frames = []
        while self._pieces and (self._flushed or len(self._pieces) > LOOKAHEAD):
            piece = self._pieces.popleft()
            index = self._drawn
            self._drawn += 1
            ends = self._flushed and index == self._fed - 1
            if self.hold_range[0] <= index < self.hold_range[1]:
                frames.append(
                    EngineFrame(
                        bgra=b"",
                        width=0,
                        height=0,
                        audio_rate=RATE,
                        audio=array("f", piece),
                        is_speech=True,
                        ends_reply=ends,
                        hold=True,
                    )
                )
            else:
                time.sleep(self.draw_s)
                frames.append(
                    EngineFrame(
                        bgra=bytes([index % 256]) * (WIDTH * HEIGHT * 4),
                        width=WIDTH,
                        height=HEIGHT,
                        audio_rate=RATE,
                        audio=array("f", piece),
                        is_speech=any(abs(s) > 0.05 for s in piece),
                        ends_reply=ends,
                    )
                )
        return frames


def test_hold_marks_present_voice_and_repeat_the_last_picture():
    async def scenario():
        engine = HoldEngine()
        config = LingospeakAvatarConfig(
            avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT
        )
        gen = LingospeakVideoGenerator(config, engine=engine)
        events = []

        async def consume():
            async for item in gen:
                events.append(item)
                if isinstance(item, AudioSegmentEnd):
                    return

        async def produce():
            await gen.push_pcm(_tone(SPEECH_S), RATE)
            await gen.flush_segment()

        consumer = asyncio.create_task(consume())
        producer = asyncio.create_task(produce())
        try:
            await asyncio.wait_for(producer, timeout=30)
            await asyncio.wait_for(consumer, timeout=60)
        finally:
            await gen.aclose()
            await asyncio.gather(consumer, producer, return_exceptions=True)
        return events

    events = asyncio.run(scenario())
    audios = [i for i in events if isinstance(i, rtc.AudioFrame)]
    assert len(audios) == CHUNKS, f"{len(audios)} audio frames for {CHUNKS} chunks"
    assert all(any(a.data) for a in audios), "silent audio frame yielded"
    tags = [
        i.data[0]
        for i in events
        if isinstance(i, rtc.VideoFrame) and i.data and i.data[0] != 255
    ]
    assert tags.count(29) >= 10, "the hold window repeats the last drawn picture"
    assert 46 in tags, "real pictures resume after the hold window"
    assert tags[-1] >= 190, "the reply tail pictures present"
    runs = []
    for tag in tags:
        if not runs or runs[-1] != tag:
            runs.append(tag)
    assert runs == sorted(runs), "no stale backward picture after the holds"
