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

from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd
from livekit.plugins.lingospeak._engine import EngineFrame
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
COLD_DRAW = 0.5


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

    def __init__(self, *, slow_mid: bool = False, slow_idle: bool = False, slow_pump: bool = False):
        # slow_mid draws stay slow after the first frames of the reply
        # have presented (segment started), the mid-segment poke shape.
        # slow_idle makes every idle draw take SLOW_DRAW * 2, the slow
        # or contended host first-frames shape. slow_pump makes every
        # poke take SLOW_DRAW * 2 before answering, the contended-host
        # batch-draw shape.
        self._slow_mid = slow_mid
        self._slow_idle = slow_idle
        self._slow_pump = slow_pump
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
        if self._slow_pump:
            time.sleep(2 * SLOW_DRAW)
        if self._closing:
            if self._slow_closing_pending:
                self._slow_closing_pending = False
                time.sleep(2 * SLOW_DRAW)
            return [self._closing.pop(0)]
        frames = []
        while not frames:
            if not self._drawable():
                break
            slow = self._reply_index == 0 and (self._drawn < PLAYOUT or self._slow_mid)
            time.sleep(SLOW_DRAW if slow else 0.005)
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
        if self._slow_idle:
            time.sleep(2 * SLOW_DRAW)
        return _frame(254, idle=True)


def _tone(seconds):
    n = int(RATE * seconds)
    return array("f", (0.3 * math.sin(2 * math.pi * 300 * i / RATE) for i in range(n)))


async def _run_scenario(engine=None, delays=None):
    if engine is None:
        engine = SlowTransitionEngine()
    config = LingospeakAvatarConfig(avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT)
    gen = LingospeakVideoGenerator(config, engine=engine)
    video_times = []
    video_tags = []
    audio_count = 0
    marks = {}
    probe_stop = asyncio.Event()
    probe_task = None
    if delays is not None:
        probe_task = asyncio.create_task(_record_loop_delays(delays, probe_stop))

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
        probe_stop.set()
        await gen.aclose()
        consumer.cancel()
        await asyncio.gather(consumer, producer, return_exceptions=True)
        if probe_task is not None:
            await asyncio.gather(probe_task, return_exceptions=True)
    return video_times, video_tags, audio_count, marks


def _max_gap(times, start, end):
    window = [t for t in times if start <= t <= end]
    if len(window) < 2:
        return float("inf")
    return max(b - a for a, b in zip(window, window[1:]))


async def _record_loop_delays(delays, stop):
    """Records (time, excess delay) of this loop, waking every 5 ms.

    The excess is how much later than requested each wake happened:
    a loop blocked by other work, or a runner that stutters, shows up
    here at the same size it stalls every other task in the loop,
    including the consumer recording the yield times.
    """
    last = time.monotonic()
    while not stop.is_set():
        await asyncio.sleep(0.005)
        now = time.monotonic()
        delays.append((now, (now - last) - 0.005))
        last = now


def _max_loop_delay(delays, start, end):
    window = [delay for at, delay in delays if start <= at <= end]
    return max(window, default=0.0)


def _assert_gap_is_cadence(gap, loop_delay, drawing_seconds):
    """A yield gap is a capture stall only beyond what the loop itself
    was delayed in the same window, and it must stay clearly below the
    drawing time: a loop that waits out the drawing gaps by the
    whole draw, however the wait is written.
    """
    assert gap < drawing_seconds, f"yield gap {gap:.3f}s reached the drawing time"
    assert gap - loop_delay < 0.2, f"yield gap {gap:.3f}s past loop delay {loop_delay:.3f}s"


def test_first_speech_frames_do_not_stall_capture():
    delays = []
    video_times, _, audio_count, marks = asyncio.run(_run_scenario(delays=delays))
    # From the first push to just after the first reply presents, yields must
    # stay on the 25 fps cadence (a blocked poke would leave a ~0.7 s hole). A
    # yield gap fully explained by the loop's own delay in the same window
    # (a stuttering runner stalls the recording consumer equally) is not a
    # capture stall; a blocked poke leaves the loop free, so its gap shows
    # past the loop delay.
    gap = _max_gap(video_times, marks["push1"], marks["push1"] + 3.0)
    _assert_gap_is_cadence(
        gap, _max_loop_delay(delays, marks["push1"], marks["push1"] + 3.0), SLOW_DRAW
    )
    assert audio_count > 0


def test_leading_idle_fallbacks_do_not_stall_segment_head_capture():
    # Segment-head stall (ai111 preroll, sender-RTP gap at container
    # frame 79 in 5/5 calls): a pace slot spent on an idle-fallback frame
    # ahead of a real segment's first speech frame must still yield video.
    # The excess bound stays tighter than the transition bound above
    # because the unfixed gap (121-122 ms in these two fake scenarios)
    # sits over it: pokes draw in the executor, so a blocked poke leaves
    # the loop free and its gap shows past the loop delay. The raw bound
    # alone failed on a stuttering hosted runner (0.187s gap, daily
    # 2026-12-30 macOS leg), where the loop delay recorded in the same
    # window is the same stall the consumer was delayed by. 0.09s is
    # 2.25 pace slots at 25 fps; a fixed head gaps by about one slot.
    for engine in (SlowTransitionEngine(), SlowTransitionEngine(slow_mid=True)):
        delays = []
        video_times, video_tags, _, marks = asyncio.run(_run_scenario(engine, delays=delays))
        first_speech = next(t for t, tag in zip(video_times, video_tags) if 10 <= tag < 200)
        gap = _max_gap(video_times, marks["push1"], first_speech)
        loop_delay = _max_loop_delay(delays, marks["push1"], first_speech)
        assert gap - loop_delay < 0.09, (
            f"segment-head yield gap {gap:.3f}s past loop delay {loop_delay:.3f}s"
        )


def test_midsegment_slow_poke_does_not_stall_capture():
    # Every draw of the first reply is slow, including the ones after
    # the segment has started presenting. Awaiting the poke inline in
    # that state queued a second pump behind the running top-up poke
    # on the single executor and left a ~0.7 s hole in the yields
    # (300-850 ms behind-schedule lines on prod, 2026-12-18 sweep);
    # the producer branch must keep presenting paced repeats until
    # the background poke queues real frames.
    # Measured past the loop delay in the same window, like the
    # first-speech test above: a stuttering runner delays the recording
    # consumer and the probe alike, while the unfixed ~0.7 s hole came
    # from a poke queued in the executor, which leaves the loop free,
    # so the excess (and the 2 * SLOW_DRAW drawing bound) still fails it.
    delays = []
    video_times, video_tags, audio_count, marks = asyncio.run(
        _run_scenario(SlowTransitionEngine(slow_mid=True), delays=delays)
    )
    gap = _max_gap(video_times, marks["push1"] + 1.5, marks["push1"] + 3.5)
    _assert_gap_is_cadence(
        gap,
        _max_loop_delay(delays, marks["push1"] + 1.5, marks["push1"] + 3.5),
        2 * SLOW_DRAW,
    )
    assert audio_count > 0
    presented_speech = {
        tag
        for t, tag in zip(video_times, video_tags)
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

        async def produce():
            await asyncio.sleep(0.3)
            await gen.push_pcm(_tone(1.0), RATE)
            await gen.flush_segment()
            await asyncio.sleep(0.8)
            gen.clear_buffer()
            await asyncio.sleep(1.5)
            await gen.push_pcm(_tone(0.8), RATE)
            await gen.flush_segment()

        consumer = asyncio.create_task(consume())
        producer = asyncio.create_task(produce())
        try:
            await asyncio.wait_for(producer, timeout=60)
            await asyncio.sleep(2.0)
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
    # Each poke here takes far longer than a frame, so most pictures are late
    # and dropped; the ones presented must still pair with their audio.
    assert speech_videos >= 5, f"only {speech_videos} speech videos presented"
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


def test_true_silence_gap_repeats_the_last_sent_picture():
    # True silence between segments: paced repeats covering a slow idle
    # draw hold the picture sent last, whatever it was. Holding an older
    # kept picture would send the film back.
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
    after_first_end = [tag for kind, tag in events[end_indexes[0] + 1 :] if kind == "V"]
    # The second reply's first presented speech frame carries tag 11
    # (its first drawn frame is held for the playout buffer); the true
    # silence gap is everything presented before it.
    gap = []
    for tag in after_first_end:
        if tag == 11:
            break
        gap.append(tag)
    # A 1.0 s tone feeds 25 chunks, so the first segment's last speech
    # frame carries tag 34: the repeats hold it until an idle draw lands,
    # and it never returns after that.
    assert gap[0] == 34
    after_idle = gap[next(i for i, tag in enumerate(gap) if tag >= 200) :]
    assert 34 not in after_idle, "an older picture was sent after a newer one"
    idle_in_gap = sum(1 for tag in gap if tag >= 200)
    assert idle_in_gap >= 8, f"only {idle_in_gap} idle pictures presented in the gap"
    seg2_speech = sum(1 for tag in after_first_end if 10 <= tag < 200)
    assert seg2_speech >= 10, f"only {seg2_speech} second-reply speech videos presented"


def test_leading_idle_fallback_is_sent_when_nothing_was_sent_yet():
    # An idle fallback ahead of a reply's first speech frame is sent with
    # paired silence.
    class IdleFirstEngine(SlowTransitionEngine):
        def __init__(self):
            super().__init__()
            self._first = True

        def pump_frames(self, presented=None):
            if self._first:
                self._first = False
                return [_frame(255, idle=True)]
            return super().pump_frames(presented)

    async def scenario():
        config = LingospeakAvatarConfig(
            avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT
        )
        gen = LingospeakVideoGenerator(config, engine=IdleFirstEngine())
        agen = gen.__aiter__()
        try:
            await gen.push_pcm(_tone(0.4), RATE)
            audio = await asyncio.wait_for(agen.__anext__(), timeout=5)
            video = await asyncio.wait_for(agen.__anext__(), timeout=5)
        finally:
            await agen.aclose()
            await gen.aclose()
        return audio, video

    audio, video = asyncio.run(scenario())
    assert isinstance(audio, rtc.AudioFrame) and not any(audio.data)
    assert isinstance(video, rtc.VideoFrame) and video.data[0] == 255


async def _run_idle_scenario(engine, stall_at=None):
    config = LingospeakAvatarConfig(avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT)
    gen = LingospeakVideoGenerator(config, engine=engine)
    video_times = []
    delays = []
    probe_stop = asyncio.Event()

    async def consume():
        async for item in gen:
            if isinstance(item, rtc.VideoFrame):
                video_times.append(time.monotonic())

    async def plant_stall():
        # Block the loop itself for 0.1 s partway through the window,
        # as a stuttering runner would: every task in the loop,
        # consumer included, waits it out.
        await asyncio.sleep(stall_at)
        time.sleep(0.1)

    consumer = asyncio.create_task(consume())
    probe_task = asyncio.create_task(_record_loop_delays(delays, probe_stop))
    stall_task = asyncio.create_task(plant_stall()) if stall_at is not None else None
    start = time.monotonic()
    try:
        await asyncio.sleep(3.0)
    finally:
        probe_stop.set()
        await gen.aclose()
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await asyncio.gather(probe_task, return_exceptions=True)
        if stall_task is not None:
            await asyncio.gather(stall_task, return_exceptions=True)
    return start, video_times, delays


class ColdEngine(SlowTransitionEngine):
    """First pump and first idle draw each take 0.5s; later draws instant."""

    def __init__(self):
        super().__init__()
        self._cold_pump_pending = True
        self._cold_idle_pending = True

    def pump_frames(self, presented=None):
        if self._cold_pump_pending:
            self._cold_pump_pending = False
            time.sleep(COLD_DRAW)
            return [_frame(255, idle=True)]
        return super().pump_frames(presented)

    def idle_frame(self, presented=None):
        if self._cold_idle_pending:
            self._cold_idle_pending = False
            time.sleep(COLD_DRAW)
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

        delays = []
        probe_stop = asyncio.Event()
        consumer = asyncio.create_task(consume())
        probe_task = asyncio.create_task(_record_loop_delays(delays, probe_stop))
        started = time.monotonic()
        try:
            await asyncio.wait_for(consumer, timeout=10)
        finally:
            probe_stop.set()
            await gen.aclose()
            if not consumer.done():
                consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)
            await asyncio.gather(probe_task, return_exceptions=True)
        return started, times, delays

    started, times, delays = asyncio.run(scenario())
    assert len(times) >= 6
    assert times[0] - started >= 0.8
    # Past the loop delay in the same window, like the tests above: a
    # stuttering runner delays the recording consumer and the probe
    # alike. The unfixed post-warmup gap waited out the COLD_DRAW idle
    # draw (0.5 s plus a pace slot), so it fails the excess bound when
    # the draw was awaited in the executor and the COLD_DRAW drawing
    # bound when the draw blocked the loop itself.
    gap = _max_gap(times, times[0], times[-1])
    _assert_gap_is_cadence(
        gap, _max_loop_delay(delays, times[0], times[-1]), COLD_DRAW
    )


def test_slow_idle_draw_does_not_stall_capture():
    # No audio is ever pushed: presentation is idle frames only, each
    # drawn inline by the loop on the old code. With every idle draw
    # slow (contended host at job start), yields gapped by the whole
    # draw and, on prod, never resumed within the lease
    # (never-resume jobs, 2026-12-18 sweep). The idle draw must run in
    # the background with paced repeats of the last yielded picture
    # until it lands, so the generator never stops yielding while the
    # session lives.
    start, video_times, delays = asyncio.run(
        _run_idle_scenario(SlowTransitionEngine(slow_idle=True))
    )
    assert len(video_times) > 20
    gap = _max_gap(video_times, start + 1.2, start + 2.8)
    _assert_gap_is_cadence(
        gap, _max_loop_delay(delays, start + 1.2, start + 2.8), 2 * SLOW_DRAW
    )


def test_slow_pump_does_not_stall_capture():
    # Same idle-only presentation, but every poke (the warmup pump and
    # the no-producer pump the loop awaited inline each iteration)
    # takes 0.7s to answer, the contended-host batch-draw shape. The
    # loop must background those pokes and repeat paced instead of
    # awaiting them inline, or yields gap by the whole draw and, on
    # prod, never resume within the lease.
    start, video_times, delays = asyncio.run(
        _run_idle_scenario(SlowTransitionEngine(slow_pump=True))
    )
    assert len(video_times) > 20
    gap = _max_gap(video_times, start + 1.2, start + 2.8)
    _assert_gap_is_cadence(
        gap, _max_loop_delay(delays, start + 1.2, start + 2.8), 2 * SLOW_DRAW
    )


def test_slow_pump_gap_from_a_planted_loop_stall_is_cadence():
    # The same slow-pump scenario with the loop itself blocked for
    # 0.1 s inside the window, as a stuttering runner blocks it: the
    # yield gap grows by the stall, the probe sees the same stall,
    # and the gap past the loop delay stays on cadence. A loop that
    # instead waited out the 0.7 s drawing would gap by the whole
    # draw and fail both checks in _assert_gap_is_cadence.
    start, video_times, delays = asyncio.run(
        _run_idle_scenario(SlowTransitionEngine(slow_pump=True), stall_at=1.7)
    )
    assert len(video_times) > 20
    gap = _max_gap(video_times, start + 1.2, start + 2.8)
    delay = _max_loop_delay(delays, start + 1.2, start + 2.8)
    assert delay >= 0.09, f"probe missed the planted stall: {delay:.3f}s"
    _assert_gap_is_cadence(gap, delay, 2 * SLOW_DRAW)


def test_interrupt_closing_frames_do_not_stall_capture():
    delays = []
    video_times, video_tags, _, marks = asyncio.run(_run_scenario(delays=delays))
    gap = _max_gap(video_times, marks["interrupt"] - 0.1, marks["interrupt"] + 1.5)
    _assert_gap_is_cadence(
        gap,
        _max_loop_delay(delays, marks["interrupt"] - 0.1, marks["interrupt"] + 1.5),
        2 * SLOW_DRAW,
    )
    presented_closing = {
        tag
        for t, tag in zip(video_times, video_tags)
        if marks["interrupt"] <= t <= marks["interrupt"] + 2.0 and 200 <= tag <= 204
    }
    assert len(presented_closing) >= 3, presented_closing


class RestFirstClosingEngine(SlowTransitionEngine):
    """Helper shape where the first poke after an interrupt answers a
    rest picture while the closing pictures are still being drawn
    inside the helper; a later poke hands the closing pictures out."""

    def __init__(self):
        super().__init__()
        self._rest_first = False

    def interrupt(self, presented=None):
        super().interrupt(presented)
        self._rest_first = True

    def pump_frames(self, presented=None):
        if self._rest_first and self._closing:
            self._rest_first = False
            return [_frame(255, idle=True)]
        return super().pump_frames(presented)


def _rest_tags_before_first_closing(engine):
    video_times, video_tags, _, marks = asyncio.run(_run_scenario(engine))
    after = [
        (t, tag)
        for t, tag in zip(video_times, video_tags)
        if t >= marks["interrupt"] - 0.05
    ]
    first_closing = next(
        (i for i, (_, tag) in enumerate(after) if 200 <= tag <= 204), None
    )
    assert first_closing is not None, "no closing picture presented after the interrupt"
    return [tag for _, tag in after[:first_closing] if tag in (254, 255)]


def test_closing_pictures_present_before_rest_after_interrupt():
    # Property: after an interrupt, no rest picture (tags 254/255 here)
    # is presented before the closing pictures. The first closing poke
    # answers a rest picture while the close is still drawing inside
    # the helper, so the drain must hold the rest picture back and poke
    # again: presenting it first cuts straight from the last speech
    # picture to rest and the mouth snaps shut.
    rest_before = _rest_tags_before_first_closing(RestFirstClosingEngine())
    assert not rest_before, f"rest picture presented before closing pictures: {rest_before}"


def test_all_closing_pictures_present_before_rest_after_interrupt():
    # The engine hands closing pictures out one per poke (slow first
    # poke). The drain must keep poking until the closing batch is
    # complete (ends_reply) before the normal path resumes: stopping
    # after the first batch lets idle frames pumped meanwhile pop
    # between closing pictures (200, rest, 201...), which presents as
    # the mouth snapping shut mid-descent.
    video_times, video_tags, _, marks = asyncio.run(_run_scenario())
    after = [
        tag
        for t, tag in zip(video_times, video_tags)
        if t >= marks["interrupt"] - 0.05
    ]
    closings = [i for i, tag in enumerate(after) if 200 <= tag <= 204]
    assert len(closings) >= 5, f"closing pictures missing after interrupt: {after}"
    first_rest = next(
        (i for i, tag in enumerate(after) if tag in (254, 255)), None
    )
    assert first_rest is None or first_rest > closings[-1], (
        f"rest picture interleaved with closing pictures: {after}"
    )


def test_slow_closing_draw_presents_closing_before_rest():
    # The same property when the first closing poke is simply slow
    # (SlowTransitionEngine draws it over 2 * SLOW_DRAW): the drain
    # presents the last yielded picture paced while the poke draws,
    # instead of giving up waiting and letting the normal path present
    # a rest picture while the closing pictures land late behind it.
    rest_before = _rest_tags_before_first_closing(SlowTransitionEngine())
    assert not rest_before, f"rest picture presented before closing pictures: {rest_before}"


class NeverClosingEngine(SlowTransitionEngine):
    """Helper shape that answers every poke after an interrupt with a
    rest picture and never hands out closing pictures."""

    def __init__(self):
        super().__init__()
        self._never_closing = False

    def interrupt(self, presented=None):
        super().interrupt(presented)
        self._closing = []
        self._never_closing = True

    def pump_frames(self, presented=None):
        if self._never_closing:
            return [_frame(255, idle=True)]
        return super().pump_frames(presented)


def test_idle_only_closing_pokes_keep_pacing_and_a_bounded_queue():
    # The drain waits for closing pictures that never come: every poke
    # answers a rest picture. It must present paced repeats meanwhile
    # (capture never starves), hold back only a bounded number of rest
    # pictures (the queue never floods), and end at its poke bound with
    # the rest pictures presenting only then.
    async def scenario():
        engine = NeverClosingEngine()
        config = LingospeakAvatarConfig(avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT)
        gen = LingospeakVideoGenerator(config, engine=engine)
        video_times = []
        video_tags = []
        marks = {}
        queue_peak = 0
        delays = []
        probe_stop = asyncio.Event()
        probe_task = asyncio.create_task(_record_loop_delays(delays, probe_stop))

        async def consume():
            nonlocal queue_peak
            async for item in gen:
                if isinstance(item, rtc.VideoFrame):
                    video_times.append(time.monotonic())
                    video_tags.append(item.data[0] if item.data else -1)
                    if "interrupt" in marks:
                        queue_peak = max(
                            queue_peak, len(gen._queue) + len(gen._pending)
                        )

        async def produce():
            await asyncio.sleep(0.3)
            await gen.push_pcm(_tone(1.0), RATE)
            await gen.flush_segment()
            await asyncio.sleep(0.8)
            marks["interrupt"] = time.monotonic()
            gen.clear_buffer()
            await asyncio.sleep(3.4)

        consumer = asyncio.create_task(consume())
        producer = asyncio.create_task(produce())
        try:
            await asyncio.wait_for(producer, timeout=20)
        finally:
            probe_stop.set()
            await gen.aclose()
            consumer.cancel()
            await asyncio.gather(consumer, producer, return_exceptions=True)
            await asyncio.gather(probe_task, return_exceptions=True)
        return video_times, video_tags, marks, queue_peak, delays

    video_times, video_tags, marks, queue_peak, delays = asyncio.run(scenario())
    start = marks["interrupt"]
    gap = _max_gap(video_times, start, start + 2.6)
    _assert_gap_is_cadence(gap, _max_loop_delay(delays, start, start + 2.6), 2.0)
    assert queue_peak <= 25, queue_peak
    first_rest = min(
        t for t, tag in zip(video_times, video_tags) if t >= start and tag == 255
    )
    assert first_rest >= start + 1.8, first_rest - start

def test_second_interrupt_during_closing_poke_still_presents_closing_first():
    # The hosted sequence: the agent's clear_buffer RPC interrupts the
    # generator, and the interrupted datastream segment end interrupts
    # it again moments later (push_audio), while the closing poke is
    # still drawing in the helper (the slow first closing poke here).
    # The second interrupt must not abort the drain: the closing
    # pictures still present before any rest picture, or the mouth
    # snaps shut (dev barge captures, 2026-12-29).
    async def scenario():
        engine = SlowTransitionEngine()
        config = LingospeakAvatarConfig(
            avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT
        )
        gen = LingospeakVideoGenerator(config, engine=engine)
        video_tags = []

        async def consume():
            async for item in gen:
                if isinstance(item, rtc.VideoFrame):
                    video_tags.append(item.data[0] if item.data else -1)

        consumer = asyncio.create_task(consume())
        try:
            await asyncio.sleep(0.3)
            await gen.push_pcm(_tone(1.0), RATE)
            await gen.flush_segment()
            await asyncio.sleep(0.8)
            mark = len(video_tags)
            gen.clear_buffer()
            await asyncio.sleep(0.05)
            await gen.push_audio(AudioSegmentEnd(interrupted=True))
            await asyncio.sleep(2.5)
        finally:
            await gen.aclose()
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
        return video_tags[mark:]

    after = asyncio.run(scenario())
    first_closing = next(
        (i for i, tag in enumerate(after) if 200 <= tag <= 204), None
    )
    assert first_closing is not None, (
        f"no closing picture presented after double interrupt: {after}"
    )
    rest_before_closing = [tag for tag in after[:first_closing] if tag in (254, 255)]
    assert not rest_before_closing, (
        f"rest picture presented before closing pictures: {rest_before_closing} in {after}"
    )
