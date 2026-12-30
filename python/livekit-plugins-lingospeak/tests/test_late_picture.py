"""A late picture must not interrupt the reply's sound.

The fake engine draws each picture just before its slot, like a helper that keeps up,
ends every reply on a silent closing tail, and pauses before chosen pictures. The sound has to run on unchanged, without inserted
silence or repeated samples, and the pictures have to get back in step.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from array import array

import pytest
from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd

from livekit.plugins.lingospeak import LingospeakAvatarConfig, LingospeakVideoGenerator
from livekit.plugins.lingospeak._engine import (
    _FRAME_HEADER,
    FLAG_ENDS_REPLY,
    FLAG_SPEECH,
    MSG_FRAME,
    EngineError,
    EngineFrame,
)
from livekit.plugins.lingospeak._resample import (
    Resampler,
    float_to_int16_bytes,
    int16_to_float,
)
from livekit.plugins.lingospeak.avatar import (
    HELD_SOUND_MAX_FRAMES,
    LATE_PICTURE_MAX_LAG_SLOTS,
)

RATE = 24000
CHUNK = RATE // 25
SLOT_SAMPLES = 48000 // 25
# The helper draws this many silent pictures past a flushed reply's audio.
TAIL = 10


class PausingEngine:
    """One picture per poke, drawn shortly before its slot unless paused."""

    helper_version = None
    broken = False

    def __init__(self, pauses: dict[int, float | threading.Event]) -> None:
        self.pauses = dict(pauses)
        self.interrupt(None)

    def feed(self, samples, sample_rate):
        if not self.replies or self.replies[-1][1]:
            self.replies.append([[], False])
        self.replies[-1][0].extend(samples[i : i + CHUNK] for i in range(0, len(samples), CHUNK))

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
            if isinstance(pause, threading.Event):
                pause.wait(timeout=30)
            else:
                time.sleep(pause)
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
    return array("h", (1000 + (start + i) % 20000 for i in range(chunks * CHUNK))).tobytes()


def _published(pcm: bytes) -> bytes:
    """What a reply publishes: its own audio, then the silent closing tail."""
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
        self.engine = engine
        self.gen = LingospeakVideoGenerator(config, engine=engine)
        self.items: list = []
        self.finished: list = []
        self.ended = asyncio.Event()
        self.gen.on("playback_finished", self.finished.append)

    async def __aenter__(self):
        async def consume():
            async for item in self.gen:
                self.items.append((time.monotonic(), item))
                if isinstance(self.engine, SlotEngine) and isinstance(item, rtc.AudioFrame):
                    self.engine.published += 1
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

    def silence_inside_voice(self, pcm: bytes) -> int:
        """Silent frames between the reply's first sample and its last voiced one.

        Past the voice only the silent closing tail is left to publish.
        """
        voice = 2 * len(pcm)  # 48 kHz out of 24 kHz in
        published = silent = 0
        for _, item in self.items:
            if not isinstance(item, rtc.AudioFrame):
                continue
            if not hasattr(item, "_lingospeak_silence"):
                published += len(bytes(item.data))
            elif 0 < published < voice - 2 * SLOT_SAMPLES:
                silent += 1
        return silent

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
        engine = SlotEngine({12: 2, 30: 5, 48: 15})
        async with _Run(engine) as run:
            await _push(run.gen, pcm)
            await run.gen.flush_segment()
            # Hang guard only: completion is the segment-end event,
            # reached by slot counts however slow the machine is.
            await asyncio.wait_for(run.ended.wait(), timeout=120)
        return run

    run = asyncio.run(scenario())
    sound, _ = run.sound()
    assert run.silence_inside_voice(pcm) == 0
    assert sound == _published(pcm)
    mouth = run.mouth()
    stats = run.gen.stats
    assert stats["held_sound_frames"] >= 15
    assert 0 < stats["late_pictures_dropped"] <= stats["held_sound_frames"] + 3
    # Held, never ahead, and in step again soon after each pause.
    assert all(picture <= slot for _, slot, picture in mouth)
    in_step = [*range(22, 30), *range(45, 48), *range(73, 75 + TAIL)]
    shown = {slot: picture for _, slot, picture in mouth}
    assert [shown[slot] for slot in in_step] == in_step
    assert mouth[-1][1] == mouth[-1][2] == 74 + TAIL
    assert [e.playback_position for e in run.finished] == [pytest.approx(3.4)]
    assert not run.finished[0].interrupted


class SlotEngine(PausingEngine):
    """A picture in `slots` takes that many sound slots to draw, counted in the
    audio frames published meanwhile: a loaded machine slows both alike."""

    def __init__(self, slots: dict[int, int]) -> None:
        super().__init__({})
        self.slots = slots
        self.published = 0

    def pump_frames(self, presented=None):
        chunks, flushed = self.replies[0] if self.replies else ([], False)
        if self.drawn in self.slots and len(chunks) >= self.position + (1 if flushed else 3):
            target = self.published + self.slots[self.drawn]
            # The clock only keeps a broken generator from hanging the
            # test; the delay itself is counted in published slots, so
            # a descheduled machine does not draw the picture early.
            give_up = time.monotonic() + 120
            while self.published < target and time.monotonic() < give_up:
                time.sleep(0.001)
        return super().pump_frames()


def test_a_slow_engine_keeps_the_mouth_in_step_and_the_sound_whole():
    pcm = _speech(100)

    async def scenario():
        # 2 pictures per 3 sound slots, for over 4 s of them.
        engine = SlotEngine({i: 1 + i % 2 for i in range(5, 75)})
        async with _Run(engine) as run:
            await _push(run.gen, pcm)
            await run.gen.flush_segment()
            await asyncio.wait_for(run.ended.wait(), timeout=20)
        return run

    run = asyncio.run(scenario())
    sound, _ = run.sound()
    # Past the voice a late engine may still owe the silent tail's pictures.
    assert run.silence_inside_voice(pcm) == 0
    assert sound == _published(pcm)
    mouth = run.mouth()
    # Every new picture shows within the lag bound of its sound;
    # while the engine draws behind realtime the last picture holds
    # instead of the mouth falling behind the sound (see
    # LATE_PICTURE_MAX_LAG_SLOTS).
    first_shown: dict[int, int] = {}
    for _, slot, picture in mouth:
        first_shown.setdefault(picture, slot)
    assert all(
        slot - picture <= LATE_PICTURE_MAX_LAG_SLOTS
        for picture, slot in first_shown.items()
        if picture != 255
    )
    assert run.gen.stats["held_sound_frames"] > 0
    assert run.gen.stats["late_pictures_dropped"] > 0
    assert all(picture <= slot for _, slot, picture in mouth)
    # In step again once the engine is fast.
    assert mouth[-1][1] == mouth[-1][2] == 99 + TAIL
    assert [e.playback_position for e in run.finished] == [pytest.approx(4.4)]


class BatchingEngine(PausingEngine):
    """Like the helper: a poke draws everything drawable and returns it at the
    end, reading one picture message at a time as they are drawn."""

    def __init__(self, slow: range) -> None:
        super().__init__({})
        self.slow = slow

    def pump_frames(self, presented=None):
        frames = []
        while True:
            chunks, flushed = self.replies[0] if self.replies else ([], False)
            k = self.position
            if len(chunks) < k + (1 if flushed else 3):
                return frames or [self.idle_frame()]
            time.sleep(0.06 if self.drawn in self.slow else 0.002)
            self.drawn += 1
            self.position += 1
            ends = flushed and self.position == len(chunks)
            speech = not flushed or k < len(chunks) - TAIL
            frames.append(self._frame(k, chunks[k], speech=speech, ends=ends))
            self._pending_message = frames[-1]
            self._read_message()
            if ends:
                self.replies.pop(0)
                self.position = 0
                return frames

    def _read_message(self, *args):
        f = self._pending_message
        flags = FLAG_SPEECH * f.is_speech | FLAG_ENDS_REPLY * f.ends_reply
        header = _FRAME_HEADER.pack(f.width, f.height, f.audio_rate, len(f.audio), flags)
        return MSG_FRAME, header + f.bgra + f.audio.tobytes()


def test_a_slow_batch_shows_its_pictures_before_it_returns():
    pcm = _speech(100)

    async def scenario():
        # Over 4 s of 60 ms pictures, returned a batch at a time.
        async with _Run(BatchingEngine(range(10, 80))) as run:
            await _push(run.gen, pcm)
            await run.gen.flush_segment()
            await asyncio.wait_for(run.ended.wait(), timeout=20)
        return run

    run = asyncio.run(scenario())
    sound, _ = run.sound()
    assert run.silence_inside_voice(pcm) == 0
    assert sound == _published(pcm)
    mouth = run.mouth()
    pictures = [picture for _, _, picture in mouth]
    # Pictures present in order, each within the lag bound of its
    # sound; those past the bound are left out, counted as dropped.
    assert pictures == sorted(pictures)
    first_shown: dict[int, int] = {}
    for _, slot, picture in mouth:
        first_shown.setdefault(picture, slot)
    assert all(
        slot - picture <= LATE_PICTURE_MAX_LAG_SLOTS
        for picture, slot in first_shown.items()
        if picture != 255
    )
    assert run.gen.stats["late_pictures_dropped"] > 0
    assert all(picture <= slot for _, slot, picture in mouth)
    assert mouth[-1][1] == mouth[-1][2] == 99 + TAIL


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
    cut = next(i for i, (_, item) in enumerate(run.items) if isinstance(item, AudioSegmentEnd))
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
    # The engine sticks until released below, so the held-sound cap is
    # reached by count however slow the machine is, not by a wall-clock
    # pause whose length (and the frames yielded during it) varies.
    stuck = threading.Event()

    async def scenario():
        engine = PausingEngine({10: stuck})
        held_at_release = None
        async with _Run(engine) as run:
            await _push(run.gen, pcm)
            await run.gen.flush_segment()
            try:
                for _ in range(20000):
                    if (
                        run.gen.stats["held_sound_frames"] >= HELD_SOUND_MAX_FRAMES
                        and run.silence_inside_voice(pcm) >= 10
                    ):
                        held_at_release = run.gen.stats["held_sound_frames"]
                        break
                    await asyncio.sleep(0.005)
            finally:
                stuck.set()
            await asyncio.wait_for(run.ended.wait(), timeout=20)
        return run, held_at_release

    run, held_at_release = asyncio.run(scenario())
    sound, silent = run.sound()
    # While stuck the cap was reached and silence followed it (the
    # loop above only releases then). A batch already in flight when
    # the stick began can land afterwards on a starved loop thread and
    # start a second capped run, so the total is bounded by two runs
    # plus the catch-up frames, not one run exactly.
    assert held_at_release >= HELD_SOUND_MAX_FRAMES
    assert silent >= 10
    held = run.gen.stats["held_sound_frames"]
    assert HELD_SOUND_MAX_FRAMES <= held < 2 * HELD_SOUND_MAX_FRAMES + 10
    assert sound == _published(pcm)
    assert [e.playback_position for e in run.finished] == [pytest.approx(4.4)]


def test_a_closing_tail_leaves_the_next_replys_kept_sound_alone():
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


def test_a_flush_releases_a_push_waiting_for_feed_credit():
    async def scenario():
        config = LingospeakAvatarConfig(avatar_package="unused", width=2, height=2)
        gen = LingospeakVideoGenerator(config, engine=PausingEngine({}))
        frames = gen.__aiter__()
        # One item starts the iterator; nothing is taken after it, so no
        # published frame ever frees credit.
        await anext(frames)
        blocked = asyncio.create_task(gen.push_pcm(_speech(60), RATE))
        await asyncio.wait([blocked], timeout=1.5)
        assert not blocked.done()
        await gen.flush_segment()
        try:
            await asyncio.wait_for(blocked, timeout=5)
        finally:
            await frames.aclose()
            await gen.aclose()

    asyncio.run(scenario())


class _StarvingRestEngine(PausingEngine):
    """Draws three speech pictures, then rest pictures with the idle
    picture's bytes on every poke, rest-drawn and idle alternating."""

    def __init__(self) -> None:
        super().__init__({})
        self.rest_drawn = False
        self.alternate = False

    def pump_frames(self, presented=None):
        chunks, flushed = self.replies[0] if self.replies else ([], False)
        if self.position < 3 and len(chunks) > self.position:
            k = self.position
            self.position += 1
            return [self._frame(k, chunks[k], speech=True)]
        if self.position >= 3:
            self.rest_drawn = True
            self.alternate = not self.alternate
            if self.alternate:
                return [self._frame(255, array("f", bytes(4 * CHUNK)), speech=False)]
            return [self.idle_frame()]
        return []

    def idle_frame(self, presented=None):
        return self._frame(255, array("f", bytes(4 * CHUNK)), idle=True)


def test_a_reply_starved_with_only_rest_pictures_still_presents():
    """Mid-reply, a starved engine hands the same rest bytes on every
    poke, rest-drawn and idle alike. Presenting those rest pictures
    paced (instead of dropping each repeat as a closing duplicate)
    keeps the reply presenting."""

    async def scenario():
        engine = _StarvingRestEngine()
        async with _Run(engine) as run:

            async def until(predicate, timeout=30):
                # Wait for the state itself, however long the machine
                # takes to reach it; only the generous bound is timed.
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if predicate():
                        return True
                    await asyncio.sleep(0.02)
                return predicate()

            # Feeding past the credit bound needs presentations and
            # held-sound takes to keep crediting; a starved reply whose
            # rest pictures are all dropped never credits them and
            # this push never returns.
            await asyncio.wait_for(_push(run.gen, _speech(40)), timeout=30)
            assert await until(lambda: engine.rest_drawn and len(run.items) >= 8)
            seen = len(run.items)
            assert await until(lambda: len(run.items) >= seen + 3, timeout=15)
        return run

    asyncio.run(scenario())


def test_two_sessions_stalling_together_insert_no_silence():
    """Two sessions at once, both engines pausing mid-reply.

    Each generator has its own executor, so the pauses stand in for the
    slowed draws of a loaded two-call host: neither session may buy its
    late pictures with silence, and both mouths must be back in step at
    the reply's last picture.
    """
    first, second = _speech(75), _speech(75, start=7000)

    async def one(pcm, pauses):
        async with _Run(PausingEngine(pauses)) as run:
            await _push(run.gen, pcm)
            await run.gen.flush_segment()
            await asyncio.wait_for(run.ended.wait(), timeout=15)
        return run

    async def scenario():
        return await asyncio.gather(
            one(first, {12: 0.5, 30: 0.5, 48: 0.5}),
            one(second, {20: 0.5, 40: 0.5, 60: 0.5}),
        )

    run_a, run_b = asyncio.run(scenario())
    for run, pcm in ((run_a, first), (run_b, second)):
        sound, _ = run.sound()
        assert run.silence_inside_voice(pcm) == 0
        assert sound == _published(pcm)
        assert run.gen.stats["held_sound_frames"] > 0
        mouth = run.mouth()
        assert all(picture <= slot for _, slot, picture in mouth)
        assert _new_picture_lags(mouth) <= LATE_PICTURE_MAX_LAG_SLOTS
        assert mouth[-1][1] == mouth[-1][2] == 74 + TAIL
        assert [e.playback_position for e in run.finished] == [pytest.approx(3.4)]
        assert not run.finished[0].interrupted


def _new_picture_lags(mouth) -> int:
    """Largest slot lag of any picture when it first shows (255 = idle)."""
    first_shown: dict[int, int] = {}
    for _, slot, picture in mouth:
        first_shown.setdefault(picture, slot)
    return max(
        (slot - picture for picture, slot in first_shown.items() if picture != 255),
        default=0,
    )


def test_segment_head_holds_first_sound_for_its_picture():
    """A slow second draw at the segment head must not run sound ahead.

    The first sound waits (silence-paired repeats) for the next speaking
    picture up to SEGMENT_HEAD_SOUND_HOLD_MAX_S; after the cap the held
    sound plays as before. The reply's sound stays whole either way.
    """
    pcm = _speech(50)

    async def scenario():
        engine = PausingEngine({1: 0.6})
        async with _Run(engine) as run:
            await _push(run.gen, pcm)
            await run.gen.flush_segment()
            await asyncio.wait_for(run.ended.wait(), timeout=15)
        return run

    run = asyncio.run(asyncio.wait_for(scenario(), timeout=20))
    assert run.gen.stats["head_sound_holds"] >= 2
    sound, _ = run.sound()
    assert sound == _published(pcm)
    mouth = run.mouth()
    assert all(picture <= slot for _, slot, picture in mouth)
    assert mouth[-1][1] == mouth[-1][2] == 49 + TAIL


def test_a_stall_at_the_start_leaves_no_lag_behind():
    """A 1.2 s stall on the third picture, past the head-hold cap.

    The held sound runs on under the held picture, pictures drawn
    after the stall for sound already played are left out, and the
    first picture drawn for sound not yet played lands in step: the
    reply ends whole and in step.
    """
    pcm = _speech(75)

    async def scenario():
        async with _Run(PausingEngine({2: 1.2})) as run:
            await _push(run.gen, pcm)
            await run.gen.flush_segment()
            await asyncio.wait_for(run.ended.wait(), timeout=15)
        return run

    run = asyncio.run(asyncio.wait_for(scenario(), timeout=20))
    sound, _ = run.sound()
    assert run.silence_inside_voice(pcm) == 0
    assert sound == _published(pcm)
    mouth = run.mouth()
    assert all(picture <= slot for _, slot, picture in mouth)
    assert _new_picture_lags(mouth) <= LATE_PICTURE_MAX_LAG_SLOTS
    assert run.gen.stats["late_pictures_dropped"] > 0
    assert mouth[-1][1] == mouth[-1][2] == 74 + TAIL
    assert [e.playback_position for e in run.finished] == [pytest.approx(3.4)]


def test_a_stall_in_the_middle_recovers_within_a_second():
    """Offset over time around a mid-reply stall (pause at picture 30).

    Before the stall every new picture shows in step. During the
    stall the sound runs on under the held picture. After the engine
    draws normally again, a new picture is in step (lag at most
    LATE_PICTURE_MAX_LAG_SLOTS) within 25 slots (1 s) of the first
    post-stall draw, and every later new picture stays in step.
    """
    pcm = _speech(100)

    async def scenario():
        async with _Run(PausingEngine({30: 1.2})) as run:
            await _push(run.gen, pcm)
            await run.gen.flush_segment()
            await asyncio.wait_for(run.ended.wait(), timeout=15)
        return run

    run = asyncio.run(asyncio.wait_for(scenario(), timeout=20))
    sound, _ = run.sound()
    assert run.silence_inside_voice(pcm) == 0
    assert sound == _published(pcm)
    mouth = run.mouth()
    assert all(picture <= slot for _, slot, picture in mouth)
    first_shown: dict[int, int] = {}
    for _, slot, picture in mouth:
        first_shown.setdefault(picture, slot)
    # In step before the stall.
    assert all(slot - pic <= LATE_PICTURE_MAX_LAG_SLOTS for pic, slot in first_shown.items() if pic < 30)
    # Back in step within 1 s (25 slots) of the stall ending: the
    # first new picture at or after slot 30+30 recovered in step, and
    # no new picture after it is late.
    recovered = [
        pic
        for pic, slot in sorted(first_shown.items(), key=lambda kv: kv[1])
        if pic >= 30 and slot - pic <= LATE_PICTURE_MAX_LAG_SLOTS
    ]
    assert recovered, "no in-step picture after the stall"
    # The 1.2 s stall plays about 30 sound slots (30..60); in step
    # again within 25 slots (1 s) of its end.
    assert first_shown[recovered[0]] <= 60 + 25
    assert all(
        slot - pic <= LATE_PICTURE_MAX_LAG_SLOTS
        for pic, slot in first_shown.items()
        if pic >= recovered[0] and pic != 255
    )
    assert mouth[-1][1] == mouth[-1][2] == 99 + TAIL


def test_a_stall_at_the_end_still_ends_the_reply_whole():
    """A stall on the last speech pictures: the tail may be late, the
    reply's sound and end position stay exact and uncut."""
    pcm = _speech(60)

    async def scenario():
        async with _Run(PausingEngine({55: 1.0})) as run:
            await _push(run.gen, pcm)
            await run.gen.flush_segment()
            await asyncio.wait_for(run.ended.wait(), timeout=15)
        return run

    run = asyncio.run(asyncio.wait_for(scenario(), timeout=20))
    sound, _ = run.sound()
    assert sound == _published(pcm)
    mouth = run.mouth()
    assert all(picture <= slot for _, slot, picture in mouth)
    assert _new_picture_lags(mouth) <= LATE_PICTURE_MAX_LAG_SLOTS
    assert mouth[-1][1] == mouth[-1][2] == 59 + TAIL
    assert [e.playback_position for e in run.finished] == [pytest.approx(2.8)]
    assert not run.finished[0].interrupted


def test_an_interrupt_right_after_a_stall_recovers_cleanly():
    """Stall, recover in step, then interrupt: the cut lands at the
    heard frontier, no stale sound follows it, and the next reply is
    whole and in step."""
    first, second = _speech(75), _speech(25, start=7000)

    async def scenario():
        async with _Run(PausingEngine({12: 0.8})) as run:
            await _push(run.gen, first[: 50 * CHUNK * 2])
            # Wait until the stall has passed and a post-stall picture
            # (drawn for sound not yet played) has shown in step, then
            # interrupt at once.
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                seen: dict[int, int] = {}
                for _, slot, pic in run.mouth():
                    seen.setdefault(pic, slot)
                if any(
                    pic >= 25 and slot - pic <= LATE_PICTURE_MAX_LAG_SLOTS
                    for pic, slot in seen.items()
                ):
                    break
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

    run, heard_ms, before = asyncio.run(asyncio.wait_for(scenario(), timeout=25))
    cut = next(i for i, (_, item) in enumerate(run.items) if isinstance(item, AudioSegmentEnd))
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
    assert run.gen.stats["late_pictures_dropped"] > 0
