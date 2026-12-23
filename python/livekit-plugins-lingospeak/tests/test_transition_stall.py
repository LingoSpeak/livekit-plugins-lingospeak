"""Transition stalls: the generator must keep nudging frames out while the
engine draws the first frames of a reply (and the closing frames after an
interrupt), instead of blocking every yield on that poke.

The fake engine mirrors the helper's one-frame-per-poke batch: a poke draws
until one frame can be pulled, the first frame is held until the playout
buffer (two draws) exists, and a poke with nothing drawable returns one
idle-fallback frame. Its first draws of a reply (and its first closing poke
after an interrupt) are slow, the way a cold or quota-throttled host draws.
"""
import asyncio
import math
import time
from array import array
from types import SimpleNamespace

from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd
from livekit.plugins.lingospeak._engine import EngineFrame
from livekit.plugins.lingospeak import avatar as avatar_module
from livekit.plugins.lingospeak.avatar import (
    LingospeakAvatarConfig,
    LingospeakVideoGenerator,
)

WIDTH = 64
HEIGHT = 64
RATE = 24000
CHUNK = RATE * 40 // 1000
LOOKAHEAD = 4
PLAYOUT = 2
SLOW_DRAW = 0.35


def _frame(tag, *, speech=False, idle=False, ends=False):
    return EngineFrame(
        bgra=bytes([tag % 256]) * (WIDTH * HEIGHT * 4),
        width=WIDTH,
        height=HEIGHT,
        audio_rate=RATE,
        audio=array("f", [0.1] * CHUNK),
        is_speech=speech,
        ends_reply=ends,
        idle=idle,
    )


class SlowTransitionEngine:
    """Helper-shaped fake: slow first draws of a reply, slow first closing poke."""

    def __init__(
        self,
        *,
        slow_mid: bool = False,
        slow_idle: bool = False,
        slow_pump: bool = False,
        instant: bool = False,
    ):
        # slow_mid draws stay slow after the first frames of the reply
        # have presented (segment started), the mid-segment poke shape.
        # slow_idle makes every idle draw take SLOW_DRAW * 2, the slow
        # or contended host first-frames shape. slow_pump makes every
        # poke take SLOW_DRAW * 2 before answering, the contended-host
        # batch-draw shape.
        self._slow_mid = slow_mid
        self._slow_idle = slow_idle
        self._slow_pump = slow_pump
        # In-time helper (strict fake-clock tests): no draw sleeps at all.
        self._instant = instant
        self.helper_version = "0.2.42"
        self.broken = False
        self._fed = 0
        self._drawn = 0
        self._pulled = 0
        self._flushed = False
        self._closing = []
        self._reply_index = 0
        self._slow_closing_pending = False

    def feed(self, samples, sample_rate):
        self._fed += max(1, len(samples) // CHUNK)

    def flush_tail(self):
        self._flushed = True

    def interrupt(self, presented=None):
        self._fed = 0
        self._drawn = 0
        self._pulled = 0
        self._flushed = False
        self._closing = [_frame(200 + i, ends=(i == 4)) for i in range(5)]
        self._slow_closing_pending = True

    def set_state(self, code):
        pass

    def close(self):
        pass

    def _drawable(self):
        if self._flushed:
            return self._drawn < self._fed
        return self._fed >= self._drawn + LOOKAHEAD

    def pump_frames(self, presented=None):
        if self._slow_pump and not self._instant:
            time.sleep(2 * SLOW_DRAW)
        if self._closing:
            if self._slow_closing_pending and not self._instant:
                self._slow_closing_pending = False
                time.sleep(2 * SLOW_DRAW)
            return [self._closing.pop(0)]
        frames = []
        while not frames:
            if not self._drawable():
                break
            slow = (
                not self._instant
                and self._reply_index == 0
                and (self._drawn < PLAYOUT or self._slow_mid)
            )
            time.sleep(0.0 if self._instant else (SLOW_DRAW if slow else 0.005))
            index = self._drawn
            self._drawn += 1
            ends = self._flushed and index == self._fed - 1
            if self._drawn >= PLAYOUT or ends:
                frames.append(_frame(10 + index, speech=True, ends=ends))
                self._pulled += 1
            if ends:
                self._fed = 0
                self._drawn = 0
                self._pulled = 0
                self._flushed = False
                self._reply_index += 1
        if not frames:
            if self._slow_idle:
                # No fallback frame: the loop must draw idle itself.
                return []
            frames = [_frame(255, idle=True)]
        return frames

    def idle_frame(self, presented=None):
        if self._slow_idle and not self._instant:
            time.sleep(2 * SLOW_DRAW)
        return _frame(254, idle=True)


def _tone(seconds):
    n = int(RATE * seconds)
    return array(
        "f", (0.3 * math.sin(2 * math.pi * 300 * i / RATE) for i in range(n))
    )


async def _run_scenario(engine=None):
    if engine is None:
        engine = SlowTransitionEngine()
    config = LingospeakAvatarConfig(
        avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT
    )
    gen = LingospeakVideoGenerator(config, engine=engine)
    video_times = []
    video_tags = []
    audio_count = 0
    marks = {}

    async def consume():
        nonlocal audio_count
        async for item in gen:
            if isinstance(item, rtc.VideoFrame):
                video_times.append(time.monotonic())
                video_tags.append(item.data[0] if item.data else -1)
            elif isinstance(item, rtc.AudioFrame):
                audio_count += 1

    async def produce():
        await asyncio.sleep(0.3)
        marks["push1"] = time.monotonic()
        await gen.push_pcm(_tone(1.0), RATE)
        await gen.flush_segment()
        marks["push1_done"] = time.monotonic()
        # Let speech present, then interrupt mid-reply as a barge-in would.
        await asyncio.sleep(0.8)
        marks["interrupt"] = time.monotonic()
        gen.clear_buffer()
        await asyncio.sleep(1.5)
        marks["push2"] = time.monotonic()
        await gen.push_pcm(_tone(0.8), RATE)
        await gen.flush_segment()
        marks["push2_done"] = time.monotonic()

    consumer = asyncio.create_task(consume())
    producer = asyncio.create_task(produce())
    try:
        await asyncio.wait_for(producer, timeout=20)
        await asyncio.sleep(1.5)
    finally:
        await gen.aclose()
        consumer.cancel()
        await asyncio.gather(consumer, producer, return_exceptions=True)
    return video_times, video_tags, audio_count, marks


def _max_gap(times, start, end):
    window = [t for t in times if start <= t <= end]
    if len(window) < 2:
        return float("inf")
    return max(b - a for a, b in zip(window, window[1:]))


def test_first_speech_frames_do_not_stall_capture():
    video_times, _, audio_count, marks = asyncio.run(_run_scenario())
    # From the first push to just after the first reply presents, yields must
    # stay on the 25 fps cadence (a blocked poke would leave a ~0.7 s hole).
    gap = _max_gap(video_times, marks["push1"], marks["push1"] + 3.0)
    assert gap < 0.2, f"first-speech transition gap {gap:.3f}s"
    assert audio_count > 0


def test_held_idle_fallbacks_do_not_stall_segment_head_capture():
    # Segment-head stall (ai111 preroll, sender-RTP gap at container
    # frame 79 in 5/5 calls): idle-fallback frames queued ahead of a
    # real segment's first presented frame are held, not yielded, so
    # the segment's presented base stays at the canonical first-pair
    # anchoring. Each held frame used to burn its pace slot with no
    # yield, stalling presentation for (held + 1) slots until the first
    # speech pair (162-204 ms hosted gaps; 121-122 ms in these two fake
    # scenarios, under the 200 ms transition bound above). The held
    # slot fills with a paired cover repeat instead, so video yields
    # stay on cadence through the head. The bound is tighter than the
    # transition bound above because the unfixed gap sits under it.
    for engine in (SlowTransitionEngine(), SlowTransitionEngine(slow_mid=True)):
        video_times, video_tags, _, marks = asyncio.run(_run_scenario(engine))
        first_speech = next(
            t for t, tag in zip(video_times, video_tags) if 10 <= tag < 200
        )
        gap = _max_gap(video_times, marks["push1"], first_speech)
        assert gap < 0.09, f"segment-head yield gap {gap:.3f}s"


def test_midsegment_slow_poke_does_not_stall_capture():
    # Every draw of the first reply is slow, including the ones after
    # the segment has started presenting. Awaiting the poke inline in
    # that state queued a second pump behind the running top-up poke
    # on the single executor and left a ~0.7 s hole in the yields
    # (300-850 ms behind-schedule lines on prod, 2026-12-18 sweep);
    # the producer branch must keep presenting paced repeats until
    # the background poke queues real frames.
    video_times, video_tags, audio_count, marks = asyncio.run(
        _run_scenario(SlowTransitionEngine(slow_mid=True))
    )
    gap = _max_gap(video_times, marks["push1"] + 1.5, marks["push1"] + 3.5)
    assert gap < 0.2, f"mid-segment slow-poke gap {gap:.3f}s"
    assert audio_count > 0
    presented_speech = {
        tag for t, tag in zip(video_times, video_tags)
        if marks["push1"] + 1.5 <= t <= marks["push1"] + 3.5 and tag >= 12
    }
    assert presented_speech, "no real speech frames presented in window"


def test_slow_draws_do_not_shift_speech_pairing():
    # Cumulative pairing: a speech video frame's position on the video
    # track since the segment's first audio must match its paired audio
    # position within one frame period, however many paced repeats or
    # idle-fallback frames the slow draws inserted. Repeat-only yields
    # (and idle-fallback frames with no audio) advance only the video
    # track's cumulative capture time, shifting every later mouth shape
    # late by the accumulated wait (measured +760 ms over one greeting
    # at the generator yields, 2026-12-19). Paired silence frames keep
    # the two tracks' cumulative times advancing together.
    async def scenario():
        engine = SlowTransitionEngine(slow_mid=True)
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
            await asyncio.sleep(0.3)
            await gen.push_pcm(_tone(1.0), RATE)
            await gen.flush_segment()

        consumer = asyncio.create_task(consume())
        producer = asyncio.create_task(produce())
        try:
            await asyncio.wait_for(producer, timeout=20)
            await asyncio.wait_for(consumer, timeout=20)
        finally:
            await gen.aclose()
            await asyncio.gather(consumer, producer, return_exceptions=True)
        return events

    events = asyncio.run(scenario())
    frame_ms = 1000.0 / 25.0
    cum_v = 0.0
    cum_a = 0.0
    cum_v_at_first_audio = None
    worst = 0.0
    speech_videos = 0
    for item in events:
        if isinstance(item, AudioSegmentEnd):
            break
        if isinstance(item, rtc.AudioFrame):
            cum_a += item.samples_per_channel * 1000.0 / item.sample_rate
            if cum_v_at_first_audio is None:
                cum_v_at_first_audio = cum_v
        elif isinstance(item, rtc.VideoFrame):
            if cum_v_at_first_audio is not None and item.data and 10 <= item.data[0] < 200:
                speech_videos += 1
                worst = max(worst, abs((cum_v - cum_a) - cum_v_at_first_audio))
            cum_v += frame_ms
    assert cum_v_at_first_audio is not None, "no audio yielded"
    assert speech_videos >= 10, f"only {speech_videos} speech videos presented"
    assert worst <= frame_ms, f"speech pairing drifted {worst:.0f} ms from paired audio"


def test_slow_tail_pump_does_not_shift_speech_pairing():
    # The same cumulative pairing invariant on the no-producer tail path:
    # a reply segment can still be presenting (started, tail frames not
    # yet drawn) after the producer segment is gone, so the paced
    # repeats that cover a slow tail pump owe paired silence exactly
    # like the producer-branch repeats. Repeat-only yields there advance
    # only the video track and shift every later tail mouth shape late
    # by the accumulated wait, which on a slow host is seconds.
    async def scenario():
        engine = SlowTransitionEngine(slow_pump=True)
        config = LingospeakAvatarConfig(
            avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT
        )
        gen = LingospeakVideoGenerator(config, engine=engine)
        events = []

        async def consume():
            async for item in gen:
                events.append(item)

        def speech_presented() -> int:
            # Distinct pictures, not repeats: paced repeats of one
            # speech picture during a slow poke must not satisfy the
            # presentation-progress precondition.
            return len(
                {
                    item.data[0]
                    for item in events
                    if isinstance(item, rtc.VideoFrame)
                    and item.data
                    and 10 <= item.data[0] < 200
                }
            )

        async def produce():
            await asyncio.sleep(0.3)
            await gen.push_pcm(_tone(1.0), RATE)
            await gen.flush_segment()
            # Feeder flush returns once feeds are submitted, not once
            # frames present: wait for real presentation progress
            # before the interrupt, instead of a fixed sleep the
            # feeder's pacing makes meaningless.
            deadline = time.monotonic() + 30
            while speech_presented() < 23 and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            gen.clear_buffer()
            await asyncio.sleep(1.5)
            await gen.push_pcm(_tone(0.8), RATE)
            await gen.flush_segment()

        consumer = asyncio.create_task(consume())
        producer = asyncio.create_task(produce())
        try:
            await asyncio.wait_for(producer, timeout=60)
            # Wait for the second reply's end to present (bounded),
            # not a fixed sleep the feeder's pacing can outrun.
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                ends = sum(
                    1 for item in events if isinstance(item, AudioSegmentEnd)
                )
                if ends >= 2:
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.5)
        finally:
            await gen.aclose()
            await asyncio.gather(consumer, producer, return_exceptions=True)
        return events

    events = asyncio.run(scenario())
    frame_ms = 1000.0 / 25.0
    cum_v = 0.0
    cum_a = 0.0
    cum_v_at_first_audio = None
    worst = 0.0
    speech_videos = 0
    for item in events:
        if isinstance(item, AudioSegmentEnd):
            cum_v = 0.0
            cum_a = 0.0
            cum_v_at_first_audio = None
            continue
        if isinstance(item, rtc.AudioFrame):
            cum_a += item.samples_per_channel * 1000.0 / item.sample_rate
            if cum_v_at_first_audio is None:
                cum_v_at_first_audio = cum_v
        elif isinstance(item, rtc.VideoFrame):
            if cum_v_at_first_audio is not None and item.data and 10 <= item.data[0] < 200:
                speech_videos += 1
                worst = max(worst, abs((cum_v - cum_a) - cum_v_at_first_audio))
            cum_v += frame_ms
    assert speech_videos >= 40, f"only {speech_videos} speech videos presented"
    assert worst <= frame_ms, f"speech pairing drifted {worst:.0f} ms from paired audio"


def test_first_speech_pairing_does_not_depend_on_pump_timing():
    # Segment-head anchoring: once a segment's first audio frame has
    # yielded, no video-only frame may yield before its first speech
    # pair. One such frame (a cover repeat or an idle-fallback frame
    # landing between the first audio and the first speech video)
    # advances only the video track, shifting the whole segment's
    # presented mouth by one frame period, and whether it lands
    # depends on pump timing: with the default engine the head paired
    # exactly, with every poke slow one video-only repeat slipped in
    # and the first-speech offset moved by 40 ms for the segment.
    # The offset is measured the way the pairing tests above measure
    # it (audio counted before its paired video, base at the segment's
    # first audio), so a paired head reads exactly -one frame period
    # at the first speech video in every pump timing.
    async def scenario(engine):
        config = LingospeakAvatarConfig(
            avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT
        )
        gen = LingospeakVideoGenerator(config, engine=engine)
        events = []

        async def consume():
            async for item in gen:
                events.append(item)

        async def produce():
            await asyncio.sleep(0.3)
            await gen.push_pcm(_tone(0.6), RATE)
            await gen.flush_segment()

        consumer = asyncio.create_task(consume())
        producer = asyncio.create_task(produce())
        try:
            await asyncio.wait_for(producer, timeout=60)
            deadline = time.monotonic() + 60
            while (
                sum(1 for item in events if isinstance(item, AudioSegmentEnd)) < 1
                and time.monotonic() < deadline
            ):
                await asyncio.sleep(0.1)
        finally:
            await gen.aclose()
            await asyncio.gather(consumer, producer, return_exceptions=True)
        return events

    frame_ms = 1000.0 / 25.0
    for engine in (SlowTransitionEngine(), SlowTransitionEngine(slow_pump=True)):
        events = asyncio.run(scenario(engine))
        ends = 0
        cum_v = 0.0
        cum_a = 0.0
        base = None
        prev_was_audio = False
        first_offsets = []
        seen_first_segments = set()
        for item in events:
            if isinstance(item, AudioSegmentEnd):
                ends += 1
                cum_v = 0.0
                cum_a = 0.0
                base = None
                prev_was_audio = False
                continue
            if isinstance(item, rtc.AudioFrame):
                cum_a += item.samples_per_channel * 1000.0 / item.sample_rate
                if base is None:
                    base = cum_v
                prev_was_audio = True
            elif isinstance(item, rtc.VideoFrame):
                is_speech = bool(item.data and 10 <= item.data[0] < 200)
                if base is not None and ends not in seen_first_segments:
                    assert prev_was_audio, (
                        "video-only yield after first audio and before "
                        f"first speech pair in segment {ends}: {item.data[0]}"
                    )
                    if is_speech:
                        seen_first_segments.add(ends)
                        first_offsets.append((ends, (cum_v - cum_a) - base))
                cum_v += frame_ms
                prev_was_audio = False
        assert ends >= 1, f"only {ends} segment ends presented"
        assert len(first_offsets) >= 1, f"first speech offsets: {first_offsets}"
        for seg, offset in first_offsets:
            assert abs(offset + frame_ms) <= 2.0, (
                f"segment {seg} first speech offset {offset:.1f} ms, "
                "expected one paired frame period before its video"
            )


class _VirtualClock:
    """Deterministic monotonic clock for the strict cadence tests.

    The generator's pacing reads ``time.monotonic`` in the avatar
    module; the driver advances this clock one frame period per
    presented item, so pacing never sleeps in real time and every
    scheduling decision is replayable. The loose one-frame drift
    bounds in the real-clock tests above (pairing drift, tail pairing,
    first-speech offset) stay loose there only — with a fake clock
    and an in-time helper the strict form holds exactly: zero held
    pictures during speech and zero drift beyond the fixed pairing
    offset.
    """

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


async def _drive_fake_clock(gen, clock, max_items: int = 1000) -> list:
    """Presents one reply item by item on the virtual clock.

    The reply is pushed and flushed before driving. Between items the
    virtual clock advances one frame period and any background poke
    gets its turns to land, so an in-time helper's frames are queued
    before the next presentation step (no cover repeats).
    """
    events = []
    agen = gen.__aiter__()
    try:
        for _ in range(max_items):
            item = await asyncio.wait_for(agen.__anext__(), timeout=5)
            events.append(item)
            if isinstance(item, AudioSegmentEnd):
                break
            clock.now += 1.0 / 25.0
            # Settle until the next presentation step cannot find an
            # empty queue: no background poke running AND (frames are
            # queued or a reader batch is ready to drain). The reader
            # thread is not a poke task, so poke-running alone misses
            # its latency; waiting on batch-readiness absorbs reader
            # scheduling jitter (no cover-repeat waits, hence no held
            # pictures, at any host load). Bounded spins: the reader
            # only needs loop yields to run.
            for _spin in range(20000):
                if not gen._background_poke_running() and (
                    gen._queue or gen._pending or gen._reader_queue.qsize()
                ):
                    break
                await asyncio.sleep(0)
        else:
            raise AssertionError(f"segment never ended within {max_items} items")
    finally:
        await gen.aclose()
    return events


def _strict_pairing_asserts(events) -> None:
    """Zero-held / zero-drift form of the real-clock pairing bounds."""
    frame_ms = 1000.0 / 25.0
    cum_v = 0.0
    cum_a = 0.0
    base = None
    prev_tag = None
    holds = 0
    worst = 0.0
    first_offset = None
    speech_videos = 0
    for item in events:
        if isinstance(item, AudioSegmentEnd):
            break
        if isinstance(item, rtc.AudioFrame):
            cum_a += item.samples_per_channel * 1000.0 / item.sample_rate
            if base is None:
                base = cum_v
        elif isinstance(item, rtc.VideoFrame):
            tag = item.data[0] if item.data else -1
            is_speech = 10 <= tag < 200
            if base is not None:
                # After the segment's first audio: a repeated speech
                # picture or an idle-fallback frame is a held picture.
                if tag == 255 or (is_speech and prev_tag == tag):
                    holds += 1
                if is_speech:
                    speech_videos += 1
                    offset = (cum_v - cum_a) - base
                    if first_offset is None:
                        first_offset = offset
                    worst = max(worst, abs(offset))
            if is_speech or tag == 255:
                prev_tag = tag
            cum_v += frame_ms
    assert base is not None, "no audio yielded"
    assert speech_videos >= 10, f"only {speech_videos} speech videos presented"
    assert holds == 0, f"{holds} held pictures during speech (strict fake clock)"
    # Fixed pairing offset is one frame period behind the audio base
    # (the real-clock bound allows worst <= frame_ms for it); the
    # strict form pins every speech video to that offset within the
    # resampler's one-sample priming slip — any cadence slip moves a
    # video a whole frame period (40 ms) away and fails here.
    assert -frame_ms <= first_offset < -frame_ms + 1.0, (
        f"first speech offset {first_offset} ms"
    )
    assert frame_ms - 1.0 < worst <= frame_ms, (
        f"speech pairing drifted: worst {worst:.0f} ms"
    )


async def _fake_clock_events(monkeypatch, engine) -> list:
    clock = _VirtualClock()
    monkeypatch.setattr(
        avatar_module,
        "time",
        SimpleNamespace(monotonic=clock.monotonic, time=time.time, sleep=time.sleep),
    )
    config = LingospeakAvatarConfig(
        avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT
    )
    gen = LingospeakVideoGenerator(config, engine=engine)
    await gen.push_pcm(_tone(1.0), RATE)
    await gen.flush_segment()
    return await _drive_fake_clock(gen, clock)


def test_in_time_helper_fake_clock_zero_held_pictures(monkeypatch):
    """Strict twin of test_slow_draws_do_not_shift_speech_pairing.

    Same pairing invariant (and the first-speech offset bound of
    test_first_speech_pairing_does_not_depend_on_pump_timing), fake
    clock, in-time helper: the loose bounds tighten to exactly the
    fixed pairing offset with zero held pictures.
    """
    events = asyncio.run(
        _fake_clock_events(monkeypatch, SlowTransitionEngine(instant=True))
    )
    _strict_pairing_asserts(events)


def test_in_time_helper_fake_clock_zero_held_pictures_tail(monkeypatch):
    """Strict twin of test_slow_tail_pump_does_not_shift_speech_pairing:
    in-time pump under the fake clock, same exact pairing."""
    events = asyncio.run(
        _fake_clock_events(
            monkeypatch, SlowTransitionEngine(slow_pump=True, instant=True)
        )
    )
    _strict_pairing_asserts(events)


def test_true_silence_gap_does_not_repeat_speech_picture():
    # True silence between segments: no segment is presenting and no
    # audio is owed, so paced repeats covering a slow idle draw must
    # hold the idle picture, not the previous segment's last speech
    # frame. Holding the speech frame freezes an open mouth in
    # digital silence for the whole draw. Tail-debt repeats
    # while a segment presents are the pairing case above and keep
    # holding the last yielded picture.
    async def scenario():
        engine = SlowTransitionEngine(slow_idle=True)
        config = LingospeakAvatarConfig(
            avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT
        )
        gen = LingospeakVideoGenerator(config, engine=engine)
        events = []
        first_end = asyncio.Event()

        async def consume():
            ends = 0
            async for item in gen:
                if isinstance(item, AudioSegmentEnd):
                    events.append(("END", -1))
                    ends += 1
                    if ends == 1:
                        first_end.set()
                elif isinstance(item, rtc.VideoFrame):
                    events.append(("V", item.data[0] if item.data else -1))

        async def produce():
            await asyncio.sleep(0.3)
            await gen.push_pcm(_tone(1.0), RATE)
            await gen.flush_segment()
            await asyncio.wait_for(first_end.wait(), timeout=20)
            await asyncio.sleep(1.0)
            await gen.push_pcm(_tone(0.8), RATE)
            await gen.flush_segment()

        consumer = asyncio.create_task(consume())
        producer = asyncio.create_task(produce())
        try:
            await asyncio.wait_for(producer, timeout=30)
            deadline = time.monotonic() + 20
            while sum(1 for kind, _ in events if kind == "END") < 2:
                if time.monotonic() > deadline:
                    break
                await asyncio.sleep(0.1)
        finally:
            await gen.aclose()
            await asyncio.gather(consumer, producer, return_exceptions=True)
        return events

    events = asyncio.run(scenario())
    end_indexes = [i for i, (kind, _) in enumerate(events) if kind == "END"]
    assert len(end_indexes) >= 2, f"only {len(end_indexes)} segment ends presented"
    after_first_end = [tag for kind, tag in events[end_indexes[0] + 1:] if kind == "V"]
    # The second reply's first presented speech frame carries tag 11
    # (its first drawn frame is held for the playout buffer); the true
    # silence gap is everything presented before it.
    gap = []
    for tag in after_first_end:
        if tag == 11:
            break
        gap.append(tag)
    # A 1.0 s tone feeds 25 chunks, so the first segment's last speech
    # frame carries tag 34; it must never present after the segment end.
    assert 34 not in gap, "speech picture repeated into the true-silence gap"
    idle_in_gap = sum(1 for tag in gap if tag >= 200)
    assert idle_in_gap >= 8, f"only {idle_in_gap} idle pictures presented in the gap"
    seg2_speech = sum(1 for tag in after_first_end if 10 <= tag < 200)
    assert seg2_speech >= 10, f"only {seg2_speech} second-reply speech videos presented"


async def _run_idle_scenario(engine):
    config = LingospeakAvatarConfig(
        avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT
    )
    gen = LingospeakVideoGenerator(config, engine=engine)
    video_times = []

    async def consume():
        async for item in gen:
            if isinstance(item, rtc.VideoFrame):
                video_times.append(time.monotonic())

    consumer = asyncio.create_task(consume())
    start = time.monotonic()
    try:
        await asyncio.sleep(3.0)
    finally:
        await gen.aclose()
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
    return start, video_times


class ColdEngine(SlowTransitionEngine):
    """First pump and first idle draw each take 0.5s; later draws instant."""

    def __init__(self):
        super().__init__()
        self._cold_pump_pending = True
        self._cold_idle_pending = True

    def pump_frames(self, presented=None):
        if self._cold_pump_pending:
            self._cold_pump_pending = False
            time.sleep(0.5)
            return [_frame(255, idle=True)]
        return super().pump_frames(presented)

    def idle_frame(self, presented=None):
        if self._cold_idle_pending:
            self._cold_idle_pending = False
            time.sleep(0.5)
        return super().idle_frame(presented)


def test_warmup_pays_cold_draws_before_first_frame():
    # Loop-start warmup must pay BOTH cold draws (first pump batch and
    # first idle) before the first frame is due, so no slow draw lands
    # inside presentation (prod first-jobs-after-restart stalls,
    # 2026-12-18 sweep: the first idle draw after the warmup pump was
    # inline and slow). The synchronizer clock starts at the first
    # captured frame, so the delay is paid off-clock.
    async def scenario():
        engine = ColdEngine()
        config = LingospeakAvatarConfig(
            avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT
        )
        gen = LingospeakVideoGenerator(config, engine=engine)
        times = []

        async def consume():
            async for item in gen:
                if isinstance(item, rtc.VideoFrame):
                    times.append(time.monotonic())
                    if len(times) >= 6:
                        return

        consumer = asyncio.create_task(consume())
        started = time.monotonic()
        try:
            await asyncio.wait_for(consumer, timeout=10)
        finally:
            await gen.aclose()
            if not consumer.done():
                consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)
        return started, times

    started, times = asyncio.run(scenario())
    assert len(times) >= 6
    assert times[0] - started >= 0.8
    gap = _max_gap(times, times[0], times[-1])
    assert gap < 0.2, f"post-warmup yield gap {gap:.3f}s"


def test_slow_idle_draw_does_not_stall_capture():
    # No audio is ever pushed: presentation is idle frames only, each
    # drawn inline by the loop on the old code. With every idle draw
    # slow (contended host at job start), yields gapped by the whole
    # draw and, on prod, never resumed within the lease
    # (never-resume jobs, 2026-12-18 sweep). The idle draw must run in
    # the background with paced repeats of the last yielded picture
    # until it lands, so the generator never stops yielding while the
    # session lives.
    start, video_times = asyncio.run(
        _run_idle_scenario(SlowTransitionEngine(slow_idle=True))
    )
    assert len(video_times) > 20
    gap = _max_gap(video_times, start + 1.2, start + 2.8)
    assert gap < 0.2, f"slow-idle yield gap {gap:.3f}s"


def test_slow_pump_does_not_stall_capture():
    # Same idle-only presentation, but every poke (the warmup pump and
    # the no-producer pump the loop awaited inline each iteration)
    # takes 0.7s to answer, the contended-host batch-draw shape. The
    # loop must background those pokes and repeat paced instead of
    # awaiting them inline, or yields gap by the whole draw and, on
    # prod, never resume within the lease.
    start, video_times = asyncio.run(
        _run_idle_scenario(SlowTransitionEngine(slow_pump=True))
    )
    assert len(video_times) > 20
    gap = _max_gap(video_times, start + 1.2, start + 2.8)
    assert gap < 0.2, f"slow-pump yield gap {gap:.3f}s"


def test_interrupt_closing_frames_do_not_stall_capture():
    video_times, video_tags, _, marks = asyncio.run(_run_scenario())
    gap = _max_gap(video_times, marks["interrupt"] - 0.1, marks["interrupt"] + 1.5)
    assert gap < 0.2, f"interrupt transition gap {gap:.3f}s"
    presented_closing = {
        tag for t, tag in zip(video_times, video_tags)
        if marks["interrupt"] <= t <= marks["interrupt"] + 2.0 and 200 <= tag <= 204
    }
    assert len(presented_closing) >= 3, presented_closing
