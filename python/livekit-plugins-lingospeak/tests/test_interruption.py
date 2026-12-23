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


def test_interrupt_after_flush_presents_pumped_fade_tail() -> None:
    """An interrupt landing after the reply flushed still presents the tail.

    The reply's cross-fade tail frames (rest-drawn, non-speech) are
    already pumped into the generator queues when the interrupt
    arrives, and the engine has no closing frames to drain because its
    reply already ended. The queued tail must present after the
    interrupted segment end instead of being dropped, so the presented
    picture fades to rest instead of cutting from speech to rest in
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
    """Only a non-speech run ending the reply is preserved as fade tail.

    A trailing non-speech run whose last frame does not end the reply
    is dropped with the stale queue, and a trailing speech frame is
    never kept as the fade tail even when it ends the reply. In both
    cases the interrupted segment end is followed straight by the
    pure rest picture.
    """

    async def wait_queued(gen, expected: int) -> None:
        deadline = time.monotonic() + 5
        while len(gen._queue) + len(gen._pending) < expected:
            # The reader thread lands batches in its own queue; the
            # generator loop drains them (a suspended iterator does not
            # advance), so poll through the drain like the loop top does.
            gen._drain_reader_queue()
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
    # does not end the reply: not a fade tail, dropped with the queue.
    asyncio.run(scenario(flush=False, silence_frames=3))
    # Trailing speech frame (tag 9) ending the reply: a speech frame
    # is never kept as the fade tail.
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
                gen._drain_reader_queue()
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
            # The drain yields at most the helper's five-frame fade, however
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
            reader = gen._reader_thread
            assert reader is not None and reader.is_alive()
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
    """FakeEngine whose helper dies on the next poke once armed."""

    def __init__(self) -> None:
        super().__init__()
        self.armed = False

    def pump_frames(self, presented=None):  # type: ignore[override]
        if self.armed:
            raise EngineError("helper died")
        return super().pump_frames(presented)

    def idle_frame(self, presented=None):  # type: ignore[override]
        if self.armed:
            raise EngineError("helper died")
        return super().idle_frame(presented)


def _fatal_generator(fake: FakeEngine, fatal_calls: list) -> LingospeakVideoGenerator:
    config = LingospeakAvatarConfig(avatar_package="unused", fps=25.0)
    return LingospeakVideoGenerator(
        config, engine=fake, on_engine_fatal=lambda: fatal_calls.append(1)
    )


async def _collect_items(gen, items: list) -> None:
    async for item in gen:
        items.append(item)


def _segment_ends(items: list) -> list:
    return [item for item in items if isinstance(item, AudioSegmentEnd)]


def _speech_video_count(items: list) -> int:
    return len(
        [
            item
            for item in items
            if isinstance(item, rtc.VideoFrame) and bytes(item.data)[0] != 255
        ]
    )


async def _wait_speech_videos(items: list, count: int) -> None:
    deadline = time.monotonic() + 10
    while _speech_video_count(items) < count:
        assert time.monotonic() < deadline, "speech never presented"
        await asyncio.sleep(0.001)


def test_helper_death_before_first_picture_ends_every_open_reply() -> None:
    """Helper dies at the start: every queued reply still gets its end.

    Both replies are pushed (and flushed) before any presentation.
    The fatal path must yield one interrupted end per reply —
    never-presented playback included — and then finish, instead of
    returning silently for segments whose first picture never came.
    """

    async def scenario() -> None:
        fake = _DyingEngine()
        fake.armed = True
        fatal_calls: list = []
        gen = _fatal_generator(fake, fatal_calls)
        items: list = []
        try:
            for _ in range(2):
                for frame in tone_frames(24000, 0.4):
                    await gen.push_audio(frame)
                await gen.push_audio(AudioSegmentEnd(interrupted=False))
            task = asyncio.create_task(_collect_items(gen, items))
            try:
                await asyncio.wait_for(task, timeout=10)
            finally:
                task.cancel()
            ends = _segment_ends(items)
            assert len(ends) == 2, f"expected one end per reply, got {ends}"
            assert all(end.interrupted for end in ends)
            assert fatal_calls == [1]
            assert gen.stats["engine_fatal"] == 1
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_helper_death_mid_speech_ends_every_open_reply() -> None:
    """Helper dies mid-reply: playing and queued replies both end."""

    async def scenario() -> None:
        fake = _DyingEngine()
        fatal_calls: list = []
        gen = _fatal_generator(fake, fatal_calls)
        items: list = []
        try:
            # Long first reply (100 frames) plus a short queued one:
            # the queue only runs low (top-up pokes begin) while the
            # first reply is presenting, so the death lands mid-speech
            # with the second reply still unstarted.
            for seconds in (4.0, 0.4):
                for frame in tone_frames(24000, seconds):
                    await gen.push_audio(frame)
                await gen.push_audio(AudioSegmentEnd(interrupted=False))
            task = asyncio.create_task(_collect_items(gen, items))
            try:
                await _wait_speech_videos(items, 3)
                fake.armed = True
                await asyncio.wait_for(task, timeout=10)
            finally:
                task.cancel()
            ends = _segment_ends(items)
            assert len(ends) == 2, f"expected one end per reply, got {ends}"
            assert all(end.interrupted for end in ends)
            assert fatal_calls == [1]
            assert gen.stats["engine_fatal"] == 1
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_helper_death_near_end_ends_the_reply() -> None:
    """Helper dies near the end: the almost-played reply still gets its end."""

    async def scenario() -> None:
        fake = _DyingEngine()
        fatal_calls: list = []
        gen = _fatal_generator(fake, fatal_calls)
        items: list = []
        try:
            for frame in tone_frames(24000, 0.8):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            task = asyncio.create_task(_collect_items(gen, items))
            try:
                # 0.8 s at 25 fps presents 20 speech frames; die with
                # only the last few unpresented.
                await _wait_speech_videos(items, 15)
                fake.armed = True
                await asyncio.wait_for(task, timeout=10)
            finally:
                task.cancel()
            ends = _segment_ends(items)
            assert len(ends) == 1, f"expected exactly one end, got {ends}"
            assert ends[0].interrupted
            assert _speech_video_count(items) >= 15
            assert fatal_calls == [1]
            assert gen.stats["engine_fatal"] == 1
        finally:
            await gen.aclose()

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
            reader = gen._reader_thread
            assert reader is not None
            deadline = time.monotonic() + 5
            while not fake.entered.is_set():
                assert time.monotonic() < deadline
                await asyncio.sleep(0.001)
            await agen.aclose()
            assert reader.is_alive()
            fake.release.set()
            deadline = time.monotonic() + 5
            while True:
                gen._drain_reader_queue()
                if [bytes(frame.bgra)[0] for frame in gen._queue] == [0, 1, 2, 3]:
                    break
                assert time.monotonic() < deadline
                await asyncio.sleep(0.001)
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


def test_cut_while_writing_drops_stale_writer_feeds() -> None:
    """A cut landing while the writer is mid-feed drops queued stale feeds.

    The first feed blocks inside the fake engine on the writer thread;
    the second chunk queues behind it on the writer. `clear_buffer`
    then interrupts: the queued chunk must never reach the engine
    (epoch check at writer execution), and the interrupt itself runs
    after the blocked feed, FIFO.
    """

    class BlockingFeedEngine(FakeEngine):
        def __init__(self) -> None:
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()
            self.feed_first_samples: list = []
            self._blocked = False

        def feed(self, samples, sample_rate) -> None:  # type: ignore[override]
            if not self._blocked:
                self._blocked = True
                self.entered.set()
                self.release.wait(timeout=10)
            self.feed_first_samples.append(samples[0] if len(samples) else None)
            super().feed(samples, sample_rate)

    async def scenario() -> None:
        fake = BlockingFeedEngine()
        gen = make_generator(fake)
        agen = gen.__aiter__()

        async def collect() -> None:
            async for _ in agen:
                pass

        task = asyncio.create_task(collect())
        try:
            for frame in tone_frames(16000, 0.08):
                await gen.push_audio(frame)
            deadline = time.monotonic() + 5
            while not fake.entered.is_set():
                assert time.monotonic() < deadline
                await asyncio.sleep(0.001)
            # Both chunks submitted to the writer (the second queues
            # behind the blocked first), then the cut lands.
            deadline = time.monotonic() + 5
            while gen._helper_fed_chunks < 2:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.001)
            gen.clear_buffer()
            fake.release.set()
            await wait_for_engine_interrupt(fake)
            assert len(fake.feed_first_samples) == 1
        finally:
            fake.release.set()
            task.cancel()
            await gen.aclose()

    asyncio.run(scenario())


def test_cut_while_reading_discards_inflight_batch() -> None:
    """A batch a racing interrupt makes stale is discarded on drain.

    The top-up poke draws a batch inside the fake engine and holds it;
    `clear_buffer` lands mid-poke. The batch it returns carries the
    pre-cut epoch: the reader drain tags its serials (handed-out
    alignment) but never yields its pictures, and the next segment's
    frames present normally after it.
    """

    class HoldingPumpEngine(FakeEngine):
        def __init__(self) -> None:
            super().__init__()
            self.hold = False
            self.entered = threading.Event()
            self.release = threading.Event()

        def pump_frames(self, presented=None):  # type: ignore[override]
            if self.hold:
                self.entered.set()
                self.release.wait(timeout=10)
                # A distinguishable in-flight batch (tag 200): the held
                # poke returns this marker batch whatever the threads
                # drew before it, so the discard assertion does not
                # depend on pump interleaving.
                marker = EngineFrame(
                    bgra=bytes([200]) * (512 * 512 * 4),
                    width=512,
                    height=512,
                    audio_rate=16000,
                    audio=array("f", [0.3] * 640),
                    is_speech=True,
                )
                return [marker, marker]
            return super().pump_frames(presented)

    async def scenario() -> None:
        fake = HoldingPumpEngine()
        gen = make_generator(fake)
        agen = gen.__aiter__()
        items: list = []

        async def collect() -> None:
            async for item in agen:
                items.append(item)

        task = asyncio.create_task(collect())
        try:
            for frame in tone_frames(16000, 0.4):
                await gen.push_audio(frame)

            def speech_indexes() -> list[int]:
                return [
                    bytes(item.data)[0]
                    for item in items
                    if isinstance(item, rtc.VideoFrame) and bytes(item.data)[0] != 255
                ]

            deadline = time.monotonic() + 5
            while len(speech_indexes()) < 3:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.001)
            fake.hold = True
            for frame in tone_frames(16000, 0.16):
                await gen.push_audio(frame)
            deadline = time.monotonic() + 5
            while not fake.entered.is_set():
                assert time.monotonic() < deadline
                await asyncio.sleep(0.001)
            gen.clear_buffer()
            fake.release.set()
            fake.hold = False
            await wait_for_engine_interrupt(fake)
            for frame in tone_frames(16000, 0.16):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            # Frames present again after the cut (the marker batch
            # never does: it landed with the pre-cut epoch).
            deadline = time.monotonic() + 5
            while len(speech_indexes()) < 6:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.001)
            assert 200 not in speech_indexes()
        finally:
            fake.release.set()
            task.cancel()
            await gen.aclose()

    asyncio.run(scenario())


def test_reader_thread_stops_poking_after_reply_end() -> None:
    """After the ends-reply frame, the reader issues no further pokes.

    With no segment presenting, the poke loop's gate stays shut: the
    pump call count is stable once the reply has ended (idle
    presentation draws idle frames, it does not poke).
    """

    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        agen = gen.__aiter__()
        items: list = []

        async def collect() -> None:
            async for item in agen:
                items.append(item)
                if isinstance(item, AudioSegmentEnd):
                    return

        task = asyncio.create_task(collect())
        try:
            for frame in tone_frames(16000, 0.4):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            await asyncio.wait_for(task, timeout=10)
            assert isinstance(items[-1], AudioSegmentEnd)
            await asyncio.sleep(0.3)
            settled = len(fake.pump_presented)
            await asyncio.sleep(0.3)
            assert len(fake.pump_presented) == settled
        finally:
            task.cancel()
            await gen.aclose()

    asyncio.run(scenario())


def test_helper_death_in_reader_pokes_ends_session() -> None:
    """A helper dying mid-session ends it via the reader's pokes.

    The warmup poke queues the reply (the helper is alive then);
    once armed, every poke raises. Reader top-up pokes take the
    strikes as error markers counted on the drain (labelled "pump",
    like inline failures): three spend the fatal budget while the
    queued supply drains, and the generator ends itself instead of
    hanging on the reader thread.
    """
    from livekit.plugins.lingospeak._engine import EngineError

    class DeadWhenArmedEngine(FakeEngine):
        def __init__(self) -> None:
            super().__init__()
            self.armed = False

        def pump_frames(self, presented=None):  # type: ignore[override]
            if self.armed:
                raise EngineError("helper died")
            return super().pump_frames(presented)

    async def scenario() -> None:
        fake = DeadWhenArmedEngine()
        gen = make_generator(fake)
        agen = gen.__aiter__()
        items: list = []

        async def collect() -> None:
            async for item in agen:
                items.append(item)

        task = asyncio.create_task(collect())
        try:
            for frame in tone_frames(16000, 4.0):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))

            def speech_videos() -> int:
                return len(
                    [
                        item
                        for item in items
                        if isinstance(item, rtc.VideoFrame)
                        and bytes(item.data)[0] != 255
                    ]
                )

            deadline = time.monotonic() + 5
            while speech_videos() < 3:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.001)
            fake.armed = True
            deadline = time.monotonic() + 5
            while gen.stats["engine_errors"] < 3:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.001)
            await asyncio.wait_for(task, timeout=15)
            assert task.exception() is None
            assert gen.stats["engine_fatal"] == 1
            assert gen.stats["engine_errors"] >= 3
        finally:
            fake.armed = False
            task.cancel()
            await gen.aclose()

    asyncio.run(scenario())
