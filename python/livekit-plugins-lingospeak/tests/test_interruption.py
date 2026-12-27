"""Interruption accounting: `clear()` heard-ms against frame accounting,
and playback started/finished event order around an interruption."""

from __future__ import annotations

import asyncio
import threading
import time
from array import array

import pytest
from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd

from livekit.plugins.lingospeak import (
    AvatarWorker,
    LingospeakAvatarConfig,
    LingospeakAvatarSession,
)
from livekit.plugins.lingospeak._engine import EngineError, EngineFrame
from livekit.plugins.lingospeak.avatar import (
    LingospeakVideoGenerator,
    _forward_playback_events,
)
from test_unit import FakeEngine, make_generator, tone_frames


def record_events(gen, log: list) -> None:
    gen.on("playback_started", lambda ev: log.append(("started", ev)))
    gen.on("playback_finished", lambda ev: log.append(("finished", ev)))


async def next_item(agen):
    return await asyncio.wait_for(agen.__anext__(), timeout=5)


async def wait_for_engine_interrupt(fake: FakeEngine) -> None:
    for _ in range(200):
        if fake.interrupts >= 1:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("engine interrupt never ran")


def test_normal_segment_events_and_position() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        log: list = []
        record_events(gen, log)
        try:
            for frame in tone_frames(24000, 0.4):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            agen = gen.__aiter__()
            while True:
                item = await next_item(agen)
                log.append(("item", item))
                if isinstance(item, AudioSegmentEnd):
                    break
            kinds = [kind for kind, _ in log]
            started_at = kinds.index("started")
            first_audio_at = next(
                i for i, (kind, item) in enumerate(log)
                if kind == "item" and isinstance(item, rtc.AudioFrame)
            )
            assert started_at < first_audio_at
            assert kinds.count("started") == 1
            finished = [ev for kind, ev in log if kind == "finished"]
            assert len(finished) == 1
            assert finished[0].playback_position == pytest.approx(0.4)
            assert finished[0].interrupted is False
            # finished is emitted before the segment-end item is yielded.
            assert kinds.index("finished") == len(kinds) - 2
            assert gen.stats["last_heard_ms"] == 400
            # No segment is active now: clear is a no-op and the next item
            # is an idle frame, not a spurious interrupted segment end.
            assert gen.clear() == 0
            idle = await next_item(agen)
            assert isinstance(idle, rtc.VideoFrame)
            assert bytes(idle.data)[0] == 255
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_clear_returns_heard_ms_and_event_order_around_interrupt() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        log: list = []
        record_events(gen, log)
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(24000, 1.0):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            for _ in range(6):
                item = await next_item(agen)
                log.append(("item", item))
            assert [ev for ev in log if ev[0] == "started"]
            assert not [ev for ev in log if ev[0] == "finished"]

            at_clear = len(log)
            heard_ms = gen.clear()
            assert heard_ms == 120
            assert gen.stats["audio_frames_yielded"] == 3
            # Heard ms is frame accounting: 3 yielded speech frames x 40 ms.
            # (Output samples are 5758, not 5760: the streaming resampler
            # holds each frame's last sample for the next interpolation.)
            assert heard_ms == gen.stats["audio_frames_yielded"] * 40
            assert gen.stats["audio_samples_yielded"] == 5758
            assert gen.clear() == 0

            end = await next_item(agen)
            log.append(("item", end))
            assert isinstance(end, AudioSegmentEnd)
            assert end.interrupted is True
            kinds = [kind for kind, _ in log]
            finished_at = kinds.index("finished")
            assert finished_at >= at_clear
            assert finished_at == len(kinds) - 2
            finished = [ev for kind, ev in log if kind == "finished"][0]
            assert finished.playback_position == pytest.approx(heard_ms / 1000)
            assert finished.interrupted is True
            assert gen.stats["last_heard_ms"] == 120
            await wait_for_engine_interrupt(fake)

            # A following segment starts its accounting from zero.
            for frame in tone_frames(24000, 0.2):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            items = []
            while True:
                item = await next_item(agen)
                items.append(item)
                if isinstance(item, AudioSegmentEnd):
                    break
            assert sum(1 for i in items if isinstance(i, rtc.VideoFrame)) == 5
            finished_events = [ev for kind, ev in log if kind == "finished"]
            assert len(finished_events) == 2
            assert finished_events[1].playback_position == pytest.approx(0.2)
            assert finished_events[1].interrupted is False
            assert [k for k, _ in log].count("started") == 2
            assert gen.stats["last_heard_ms"] == 200
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_interrupt_yields_engine_closing_frames_after_segment_end() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        fake.closing_frames = [
            EngineFrame(
                bgra=bytes([200 + step]) * (512 * 512 * 4),
                width=512,
                height=512,
                audio_rate=16000,
                audio=array("f", [0.0] * 640),
                is_speech=False,
                ends_reply=step == 5,
            )
            for step in range(1, 6)
        ]
        gen = make_generator(fake)
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(24000, 1.0):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            for _ in range(6):
                await next_item(agen)
            assert gen.clear() == 120
            await wait_for_engine_interrupt(fake)

            end = await next_item(agen)
            assert isinstance(end, AudioSegmentEnd)
            assert end.interrupted is True

            videos = []
            audios = []
            for _ in range(5):
                item = await next_item(agen)
                if isinstance(item, rtc.AudioFrame):
                    audios.append(item)
                else:
                    videos.append(item)
            assert [bytes(video.data)[0] for video in videos] == [201, 202, 203, 204, 205]
            assert audios == []
            # Closing frames are video-only: heard audio accounting is unchanged.
            assert gen.stats["audio_frames_yielded"] == 3

            idle = await next_item(agen)
            assert isinstance(idle, rtc.VideoFrame)
            assert bytes(idle.data)[0] == 255
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_interrupt_after_flush_presents_pumped_closing_tail() -> None:
    """An interrupt landing after the reply flushed still presents the tail.

    The reply's closing tail frames (rest-drawn, non-speech) are
    already pumped into the generator queues when the interrupt
    arrives, and the engine has no closing frames to drain because its
    reply already ended. The queued tail must present after the
    interrupted segment end instead of being dropped, so the presented
    mouth closes instead of cutting from speech to rest in
    one frame pair.
    """

    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(16000, 0.4):
                await gen.push_audio(frame)
            silence = rtc.AudioFrame(bytes(2 * 640), 16000, 1, 640)
            for _ in range(3):
                await gen.push_audio(silence)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            videos = []
            while len(videos) < 3:
                item = await next_item(agen)
                if isinstance(item, rtc.VideoFrame):
                    videos.append(item)
            assert gen.clear() == 120
            await wait_for_engine_interrupt(fake)

            end = await next_item(agen)
            assert isinstance(end, AudioSegmentEnd)
            assert end.interrupted is True

            tail_videos = []
            for _ in range(3):
                item = await next_item(agen)
                assert isinstance(item, rtc.VideoFrame)
                tail_videos.append(item)
            # The three queued silence tail frames (tags 10, 11, 12)
            # present video-only after the end; no stale speech frame
            # (tags 3-9) and no audio frame follows the interrupt.
            assert [bytes(v.data)[0] for v in tail_videos] == [10, 11, 12]
            assert gen.stats["audio_frames_yielded"] == 3

            idle = await next_item(agen)
            assert isinstance(idle, rtc.VideoFrame)
            assert bytes(idle.data)[0] == 255
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_interrupt_does_not_preserve_tail_without_ends_reply_or_speech_tail() -> None:
    """Only a non-speech run ending the reply is preserved as closing tail.

    A trailing non-speech run whose last frame does not end the reply
    is dropped with the stale queue, and a trailing speech frame is
    never kept as the closing tail even when it ends the reply. In both
    cases the interrupted segment end is followed straight by the
    pure rest picture.
    """

    async def wait_queued(gen, expected: int) -> None:
        deadline = time.monotonic() + 5
        while len(gen._queue) + len(gen._pending) < expected:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.001)

    async def scenario(*, flush: bool, silence_frames: int) -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(16000, 0.4):
                await gen.push_audio(frame)
            silence = rtc.AudioFrame(bytes(2 * 640), 16000, 1, 640)
            for _ in range(silence_frames):
                await gen.push_audio(silence)
            if flush:
                await gen.push_audio(AudioSegmentEnd(interrupted=False))
            videos = []
            while len(videos) < 3:
                item = await next_item(agen)
                if isinstance(item, rtc.VideoFrame):
                    videos.append(item)
            await wait_queued(gen, 10 + silence_frames - 3)
            assert gen.clear() == 120
            await wait_for_engine_interrupt(fake)

            end = await next_item(agen)
            assert isinstance(end, AudioSegmentEnd)
            assert end.interrupted is True

            # Nothing was preserved: the next presented frame is the
            # pure rest picture, ahead of it no tail or stale speech
            # frame, and no audio follows the interrupt.
            idle = await next_item(agen)
            assert isinstance(idle, rtc.VideoFrame)
            assert bytes(idle.data)[0] == 255
            assert gen.stats["audio_frames_yielded"] == 3
        finally:
            await gen.aclose()

    # Trailing non-speech frames (tags 10, 11, 12) whose last frame
    # does not end the reply: not a closing tail, dropped with the queue.
    asyncio.run(scenario(flush=False, silence_frames=3))
    # Trailing speech frame (tag 9) ending the reply: a speech frame
    # is never kept as the closing tail.
    asyncio.run(scenario(flush=True, silence_frames=0))


def test_interrupt_after_flush_defers_tail_frames_beyond_drain_cap_in_order() -> None:
    """A preserved tail longer than the drain cap defers in order.

    The drain presents at most five of the preserved tail frames. The
    overflow is marked idle and requeued, so it still presents
    video-only, in its original order, ahead of fresh idle frames,
    with no audio and no new playback start.
    """

    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        events: list = []
        gen.on("playback_started", lambda ev: events.append(("started", ev)))
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(16000, 0.4):
                await gen.push_audio(frame)
            silence = rtc.AudioFrame(bytes(2 * 640), 16000, 1, 640)
            for _ in range(7):
                await gen.push_audio(silence)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            videos = []
            while len(videos) < 3:
                item = await next_item(agen)
                if isinstance(item, rtc.VideoFrame):
                    videos.append(item)
            deadline = time.monotonic() + 5
            while len(gen._queue) + len(gen._pending) < 14:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.001)
            assert gen.clear() == 120
            starts_before = len(events)
            await wait_for_engine_interrupt(fake)

            end = await next_item(agen)
            assert isinstance(end, AudioSegmentEnd)
            assert end.interrupted is True

            drained = []
            for _ in range(5):
                item = await next_item(agen)
                assert isinstance(item, rtc.VideoFrame)
                drained.append(bytes(item.data)[0])
            assert drained == [10, 11, 12, 13, 14]

            deferred = []
            for _ in range(2):
                item = await next_item(agen)
                assert isinstance(item, rtc.VideoFrame)
                deferred.append(bytes(item.data)[0])
            assert deferred == [15, 16]
            assert gen.stats["audio_frames_yielded"] == 3
            assert len(events) == starts_before

            idle = await next_item(agen)
            assert isinstance(idle, rtc.VideoFrame)
            assert bytes(idle.data)[0] == 255
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_closing_drain_is_capped_at_five_frames() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        fake.closing_frames = [
            EngineFrame(
                bgra=bytes([200 + step]) * (512 * 512 * 4),
                width=512,
                height=512,
                audio_rate=16000,
                audio=array("f", [0.0] * 640),
                is_speech=False,
                ends_reply=step == 20,
            )
            for step in range(1, 21)
        ]
        gen = make_generator(fake)
        events: list = []
        gen.on("playback_started", lambda ev: events.append(("started", ev)))
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(24000, 1.0):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            for _ in range(6):
                await next_item(agen)
            assert gen.clear() == 120
            assert gen.stats["audio_frames_yielded"] == 3
            starts_before = len(events)
            await wait_for_engine_interrupt(fake)

            started_at = time.monotonic()
            end = await next_item(agen)
            assert isinstance(end, AudioSegmentEnd)
            assert end.interrupted is True
            videos = []
            for _ in range(5):
                item = await next_item(agen)
                assert isinstance(item, rtc.VideoFrame)
                videos.append(bytes(item.data)[0])
            # The drain yields at most the helper's five closing frames, however
            # many frames a misbehaving helper sends, and does not delay.
            assert videos == [201, 202, 203, 204, 205]
            assert time.monotonic() - started_at < 0.5
            # Excess closing frames are queued back, not lost, but marked
            # idle for the closed segment: they present video-only, with
            # no audio, no new playback start, and no heard inflation.
            deferred = []
            for _ in range(15):
                item = await next_item(agen)
                assert isinstance(item, rtc.VideoFrame)
                deferred.append(bytes(item.data)[0])
            assert deferred == list(range(206, 221))
            assert gen.stats["audio_frames_yielded"] == 3
            assert len(events) == starts_before
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_queued_frames_yield_while_a_topup_poke_is_blocked() -> None:
    """Queued frames present while the background poke is still blocked.

    Choreography is ordered by events, not by polling deadlines. All
    audio is fed and flushed before iteration starts, so the warmup
    pump (the first) deterministically queues the whole batch. The
    next pump is the background top-up poke: the queue is non-empty
    and below the top-up threshold, and the single-thread engine
    executor serializes pump calls, so no other pump can intervene.
    That poke signals `poke_entered` and blocks. The segment end must
    then arrive while the poke task is still in flight and the poke
    has not been released: queued frames never awaited it.
    """

    class BlockingEngine(FakeEngine):
        def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
            super().__init__()
            self._loop = loop
            self.pump_calls = 0
            self.release = threading.Event()
            self.poke_entered = asyncio.Event()

        def pump_frames(self, presented=None):  # type: ignore[override]
            self.pump_calls += 1
            if self.pump_calls == 2:
                self._loop.call_soon_threadsafe(self.poke_entered.set)
                # Released by the test's finally on every path out.
                self.release.wait()
            return super().pump_frames(presented)

    async def scenario() -> None:
        fake = BlockingEngine(asyncio.get_running_loop())
        gen = make_generator(fake)
        agen = gen.__aiter__()
        items: list = []
        task: asyncio.Task | None = None

        async def collect() -> None:
            async for item in agen:
                items.append(item)
                if isinstance(item, AudioSegmentEnd):
                    return

        try:
            for frame in tone_frames(16000, 0.4):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            task = asyncio.create_task(collect())
            # The wait_for timeouts are hang guards only; ordering below
            # comes from the events, never from elapsed time.
            await asyncio.wait_for(fake.poke_entered.wait(), timeout=5)
            await asyncio.wait_for(task, timeout=5)
            # The segment end arrived while the poke was still blocked:
            # it was never released, and its task is still in flight.
            assert not fake.release.is_set()
            topup = gen._topup_task
            assert topup is not None and not topup.done()
            videos = [
                item
                for item in items
                if isinstance(item, rtc.VideoFrame) and bytes(item.data)[0] != 255
            ]
            assert [bytes(video.data)[0] for video in videos] == list(range(10))
            end = items[-1]
            assert isinstance(end, AudioSegmentEnd)
            assert end.interrupted is False
        finally:
            fake.release.set()
            if task is not None:
                task.cancel()
            await gen.aclose()

    asyncio.run(scenario())


def test_background_poke_failures_surface_as_fatal_engine_errors() -> None:
    """Unexpected background-poke exceptions are counted like inline ones.

    They must reach the fatal budget and end the generator with an
    error, never vanish into a log line behind a draining queue.
    """

    class FailingEngine(FakeEngine):
        def __init__(self) -> None:
            super().__init__()
            self.armed = False

        def pump_frames(self, presented=None):  # type: ignore[override]
            if self.armed:
                raise RuntimeError("poke exploded")
            return super().pump_frames(presented)

    async def scenario() -> None:
        fake = FailingEngine()
        # Slow pacing: after top-ups begin (last 25 queued frames) the
        # queue still holds about a second of yields, ample time for
        # three instant background strikes to spend the budget.
        gen = make_generator(fake, fps=25.0)
        agen = gen.__aiter__()
        items: list = []

        async def collect() -> None:
            async for item in agen:
                items.append(item)

        task = asyncio.create_task(collect())
        try:
            for frame in tone_frames(24000, 4.0):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))

            async def speech_videos() -> int:
                return len(
                    [
                        item
                        for item in items
                        if isinstance(item, rtc.VideoFrame)
                        and bytes(item.data)[0] != 255
                    ]
                )

            deadline = time.monotonic() + 5
            while await speech_videos() < 3:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.001)
            fake.armed = True
            # Synchronize on the error counter, not on timing: three
            # background strikes spend the fatal budget while the large
            # queued supply is still draining, so the queue-empty inline
            # poke can never raise first.
            deadline = time.monotonic() + 5
            while gen.stats["engine_errors"] < 3:
                assert time.monotonic() < deadline
                assert not task.done() or task.exception() is None
                await asyncio.sleep(0.001)
            # The generator then ends by itself once the queue drains:
            # the collect task completes instead of raising or hanging.
            await asyncio.wait_for(task, timeout=10)
            assert gen.stats["engine_fatal"] == 1
            assert gen.stats["engine_errors"] >= 3
        finally:
            fake.armed = False
            task.cancel()
            await gen.aclose()

    asyncio.run(scenario())


class _DyingEngine(FakeEngine):
    """Draws a few pictures per poke, and dies once armed."""

    def __init__(self, batch: int = 3) -> None:
        super().__init__()
        self.batch = batch
        self.drawn: list = []
        self.armed = False

    def pump_frames(self, presented=None):  # type: ignore[override]
        if self.armed:
            raise EngineError("helper died")
        self.drawn.extend(super().pump_frames(presented))
        batch, self.drawn = self.drawn[: self.batch], self.drawn[self.batch :]
        return batch

    def idle_frame(self, presented=None):  # type: ignore[override]
        if self.armed:
            raise EngineError("helper died")
        return super().idle_frame(presented)


def _run_helper_death(seconds: tuple[float, ...], *, arm_after: int, batch: int = 3):
    """Queues one reply per duration, kills the helper after `arm_after`
    speech pictures, and returns the generator's output and fatal calls."""

    async def scenario():
        fake = _DyingEngine(batch)
        fake.armed = arm_after == 0
        fatal_calls: list = []
        gen = LingospeakVideoGenerator(
            LingospeakAvatarConfig(avatar_package="unused", fps=25.0),
            engine=fake,
            on_engine_fatal=lambda: fatal_calls.append(1),
        )
        items: list = []

        async def collect() -> None:
            async for item in gen:
                items.append(item)
                if (
                    isinstance(item, rtc.VideoFrame)
                    and bytes(item.data)[0] != 255
                    and arm_after
                ):
                    speech.append(item)
                    fake.armed = len(speech) >= arm_after

        speech: list = []
        try:
            for duration in seconds:
                for frame in tone_frames(24000, duration):
                    await gen.push_audio(frame)
                await gen.push_audio(AudioSegmentEnd(interrupted=False))
            await asyncio.wait_for(collect(), timeout=10)
        finally:
            await gen.aclose()
        return items, fatal_calls

    return asyncio.run(scenario())


def _ends(items: list) -> list[bool]:
    return [i.interrupted for i in items if isinstance(i, AudioSegmentEnd)]


def test_helper_death_mid_speech_ends_every_open_reply_as_interrupted() -> None:
    items, fatal_calls = _run_helper_death((4.0, 0.4), arm_after=3)
    assert _ends(items) == [True, True]
    assert fatal_calls == [1]


class _HangingIdleEngine(FakeEngine):
    """Once triggered, the next idle draw hangs and fails, and so does every
    call made after it started."""

    def __init__(self, broken: bool) -> None:
        super().__init__()
        self.breaks = broken
        self.triggered = False
        self.armed = False
        self.hanging = threading.Event()

    def _fail_if_armed(self) -> None:
        if self.armed:
            self.broken = self.breaks
            raise EngineError("helper died")

    def idle_frame(self, presented=None):  # type: ignore[override]
        if self.triggered and not self.hanging.is_set():
            self.armed = True
            self.hanging.set()
            time.sleep(0.3)
        self._fail_if_armed()
        return super().idle_frame(presented)

    def pump_frames(self, presented=None):  # type: ignore[override]
        self._fail_if_armed()
        return super().pump_frames(presented)

    def feed(self, samples, sample_rate):  # type: ignore[override]
        self._fail_if_armed()
        super().feed(samples, sample_rate)

    def flush_tail(self):  # type: ignore[override]
        self._fail_if_armed()
        super().flush_tail()


@pytest.mark.parametrize("broken", [True, False])
def test_reply_pushed_while_a_dying_idle_draw_hangs_still_ends(broken: bool) -> None:
    async def scenario() -> None:
        fake = _HangingIdleEngine(broken)
        fatal_calls: list = []
        gen = LingospeakVideoGenerator(
            LingospeakAvatarConfig(avatar_package="unused", fps=25.0),
            engine=fake,
            on_engine_fatal=lambda: fatal_calls.append(1),
        )
        items: list = []

        async def collect() -> None:
            async for item in gen:
                items.append(item)

        task = asyncio.create_task(collect())
        try:
            await asyncio.sleep(0.2)
            fake.triggered = True
            assert await asyncio.to_thread(fake.hanging.wait, 5)
            await gen.push_audio(next(iter(tone_frames(24000, 0.04))))
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            await asyncio.wait_for(task, timeout=10)
        finally:
            task.cancel()
            await gen.aclose()
        assert _ends(items) == [True]
        assert fatal_calls == [1]
        assert gen.stats["engine_fatal"] == 1

    asyncio.run(scenario())


def test_abandoned_agen_close_does_not_cancel_an_inflight_topup_poke() -> None:
    """Closing one iterator must not cancel the shared top-up poke.

    Iterators over one generator are abandoned between segments (the
    test helpers and the runner's async-for both start fresh ones), and
    the abandoned iterator's asyncgen finalizer runs the same finally
    as a live stop. Cancelling the in-flight poke there discards the
    batch it is carrying, losing a presented frame.
    """

    class HoldBatchEngine(FakeEngine):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0
            self.hold_from_call = None
            self.entered = threading.Event()
            self.release = threading.Event()

        def pump_frames(self, presented=None):  # type: ignore[override]
            self.calls += 1
            frames = super().pump_frames(presented)
            if (
                self.hold_from_call is not None
                and self.calls >= self.hold_from_call
                and frames
            ):
                self.entered.set()
                self.release.wait(timeout=10)
            return frames

    async def scenario() -> None:
        fake = HoldBatchEngine()
        gen = make_generator(fake)
        agen = gen.__aiter__()
        try:
            first = await next_item(agen)
            assert isinstance(first, rtc.VideoFrame)
            fake.feed(array("f", [0.3] * 1280), 16000)
            fake.feed(array("f", [0.3] * 1280), 16000)
            fake.hold_from_call = 2
            gen._start_topup_poke()
            task = gen._topup_task
            assert task is not None
            deadline = time.monotonic() + 5
            while not fake.entered.is_set():
                assert time.monotonic() < deadline
                await asyncio.sleep(0.001)
            await agen.aclose()
            assert not task.done()
            fake.release.set()
            await asyncio.wait_for(task, timeout=5)
            assert [bytes(frame.bgra)[0] for frame in gen._queue] == [0, 1, 2, 3]
        finally:
            fake.release.set()
            await gen.aclose()

    asyncio.run(scenario())


def test_clear_before_playback_heard_zero_and_no_events() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        log: list = []
        record_events(gen, log)
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(24000, 0.4):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            assert gen.clear() == 0
            end = await next_item(agen)
            assert isinstance(end, AudioSegmentEnd)
            assert end.interrupted is True
            assert log == []
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_clear_with_no_segment_is_a_noop() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        agen = gen.__aiter__()
        try:
            assert gen.clear() == 0
            assert gen.clear() == 0
            item = await next_item(agen)
            assert isinstance(item, rtc.VideoFrame)
            assert not isinstance(item, AudioSegmentEnd)
            # No engine interrupt was queued for an idle clear.
            await asyncio.sleep(0.05)
            assert fake.interrupts == 0
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_session_and_worker_forward_events_and_delegate_clear() -> None:
    async def scenario() -> None:
        config = LingospeakAvatarConfig(avatar_package="unused")
        targets = [LingospeakAvatarSession(config), AvatarWorker(config)]
        for target in targets:
            with pytest.raises(RuntimeError, match="not started"):
                target.clear()
            fake = FakeEngine()
            gen = make_generator(fake)
            target._generator = gen
            _forward_playback_events(gen, target)
            events: list = []
            target.on("playback_started", lambda ev: events.append(("started", ev)))
            target.on("playback_finished", lambda ev: events.append(("finished", ev)))
            agen = gen.__aiter__()
            try:
                from array import array

                await gen.push_pcm(array("f", [0.3] * 16000), 16000)
                await gen.flush_segment()
                for _ in range(2):
                    await next_item(agen)
                assert target.clear() == 40
                end = await next_item(agen)
                assert isinstance(end, AudioSegmentEnd)
                assert end.interrupted is True
                assert [kind for kind, _ in events] == ["started", "finished"]
                assert events[1][1].playback_position == pytest.approx(0.04)
                assert events[1][1].interrupted is True
            finally:
                target._generator = None
                await gen.aclose()
                if isinstance(target, AvatarWorker):
                    await target.aclose()

    asyncio.run(scenario())
