"""Runner presentation delay: video held behind its paired audio.

The runner override in `avatar.py` holds video frames back
`PRESENTATION_VIDEO_DELAY_FRAMES` behind the audio they were paired
with, and flushes them at both segment ends: at an interrupt they
belong to sound already handed over, so they present ahead of the
closing pictures at the one cut point. These tests drive `_forward_video` with a fake
generator and a recording synchronizer; the runner is built without
`__init__` so no LiveKit FFI room or sources are needed.
"""

from __future__ import annotations

import asyncio
import time
from array import array
from collections import deque
from types import SimpleNamespace

import pytest
from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd

import livekit.plugins.lingospeak.avatar as avatar_module
from livekit.plugins.lingospeak._engine import EngineFrame
from livekit.plugins.lingospeak.avatar import (
    PRESENTATION_AUDIO_HOLD_MS,
    PRESENTATION_VIDEO_DELAY_FRAMES,
    _CodecAvatarRunner,
)
from test_unit import (
    FakeEngine,
    aclose_quietly,
    collect_until_segment_end,
    make_generator,
    tone_frames,
)


def _video_frame(fill: int = 0) -> rtc.VideoFrame:
    return rtc.VideoFrame(2, 2, rtc.VideoBufferType.RGBA, bytes([fill]) * 16)


def _audio_frame() -> rtc.AudioFrame:
    return rtc.AudioFrame(bytes(2 * 1600), 16000, 1, 1600)


def _filled_audio_frame(fill: int) -> rtc.AudioFrame:
    return rtc.AudioFrame(bytes([fill]) * (2 * 1600), 16000, 1, 1600)


def _pushed_audio(sync: _FakeSynchronizer) -> list:
    return [frame for frame in sync.pushed if isinstance(frame, rtc.AudioFrame)]


def _closing_tail_frame(fill: int = 0) -> rtc.VideoFrame:
    frame = _video_frame(fill)
    frame._lingospeak_closing_tail = True
    return frame


class _FakeGenerator:
    def __init__(self, frames):
        self._frames = list(frames)
        self.cleared = False

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for frame in self._frames:
            yield frame

    def clear_buffer(self):
        self.cleared = True


class _FakeSynchronizer:
    def __init__(self):
        self.pushed = []
        self.pending = []
        self.events = []

    async def push(self, frame, timestamp=None):
        self.pushed.append(frame)
        self.pending.append(frame)
        self.events.append(("push", frame))

    async def clear_queue(self):
        self.events.append(("clear", None))
        self.pending.clear()


class _FakeAudioReceiver:
    def __init__(self):
        self.started_notifications = 0
        self.finished_notifications = []

    def notify_playback_started(self):
        self.started_notifications += 1
        return None

    def notify_playback_finished(self, playback_position=0.0, interrupted=False):
        self.finished_notifications.append((playback_position, interrupted))
        return None


def _make_runner(frames) -> tuple[_CodecAvatarRunner, _FakeSynchronizer, _FakeAudioReceiver]:
    runner = object.__new__(_CodecAvatarRunner)
    runner._video_gen = _FakeGenerator(frames)
    runner._av_sync = _FakeSynchronizer()
    runner._audio_recv = _FakeAudioReceiver()
    runner._video_publication = object()
    runner._playback_position = 0.0
    # The framework `_read_audio` task sets this when audio arrives; the
    # forwarding loop only clears it at a segment end.
    runner._audio_playing = True
    runner._tasks = set()
    runner._held_video_frames = deque()
    return runner, runner._av_sync, runner._audio_recv


def test_video_is_held_one_frame_behind_audio_and_flushed_at_segment_end(
    monkeypatch,
) -> None:
    monkeypatch.setattr(avatar_module, "PRESENTATION_AUDIO_HOLD_MS", 0)
    videos = [_video_frame() for _ in range(4)]
    audios = [_audio_frame() for _ in range(4)]
    frames = []
    for video, audio in zip(videos, audios):
        frames.extend([video, audio])
    frames.append(AudioSegmentEnd(interrupted=False))
    runner, sync, receiver = _make_runner(frames)

    asyncio.run(runner._forward_video())

    expected = [
        audios[0],
        videos[0],
        audios[1],
        videos[1],
        audios[2],
        videos[2],
        audios[3],
        videos[3],
    ]
    assert sync.pushed == expected
    assert runner._held_video_frames == deque()
    assert receiver.started_notifications == 1
    assert len(receiver.finished_notifications) == 1


def test_synthesized_silence_never_counts_toward_playback_position(monkeypatch) -> None:
    """Silence frames synthesized beside a repeat were never pushed by
    the sender, so the reported playback position counts only pushed
    audio, in published and customer modes alike."""
    monkeypatch.setattr(avatar_module, "PRESENTATION_AUDIO_HOLD_MS", 0)

    for publish_audio in (True, False):
        tone = _audio_frame()
        silence = _audio_frame()
        silence._lingospeak_silence = True  # type: ignore[attr-defined]
        runner, _sync, receiver = _make_runner(
            [tone, silence, tone, AudioSegmentEnd(interrupted=False)]
        )
        runner._publish_audio = publish_audio

        asyncio.run(runner._forward_video())

        assert receiver.finished_notifications == [(pytest.approx(0.2), False)]


def test_interrupted_segment_end_flushes_held_video(monkeypatch) -> None:
    monkeypatch.setattr(avatar_module, "PRESENTATION_AUDIO_HOLD_MS", 0)
    videos = [_video_frame() for _ in range(3)]
    audios = [_audio_frame() for _ in range(3)]
    frames = [
        videos[0],
        audios[0],
        videos[1],
        audios[1],
        AudioSegmentEnd(interrupted=True),
        videos[2],
        audios[2],
        AudioSegmentEnd(interrupted=False),
    ]
    runner, sync, _receiver = _make_runner(frames)

    asyncio.run(runner._forward_video())

    # One cut point: the held second video frame belongs to audio
    # already handed over, so it is flushed at the interrupted end
    # (in order, before the next segment) and the synchronizer queues
    # are not cleared out from under the audio still playing.
    assert sync.pushed == [
        audios[0], videos[0], audios[1], videos[1], audios[2], videos[2]
    ]
    assert ("clear", None) not in sync.events


def test_clear_buffer_keeps_held_video() -> None:
    async def main() -> None:
        runner, sync, _receiver = _make_runner([])
        held = _video_frame()
        runner._held_video_frames.append(held)
        runner._on_clear_buffer()
        # The first signal must not throw away a drawn picture whose
        # sound was already handed over; it flushes at the segment end.
        assert runner._held_video_frames == deque([held])
        assert ("clear", None) not in sync.events
        for task in list(runner._tasks):
            await task

    asyncio.run(main())


def test_stop_presents_the_held_picture_before_closing(monkeypatch) -> None:
    """A stop lands as the clear and then the interrupted segment end while
    one speech picture is held: the picture is flushed at the end, ahead
    of the closing/rest frames, exactly once."""
    monkeypatch.setattr(avatar_module, "PRESENTATION_AUDIO_HOLD_MS", 0)
    shown, held = _video_frame(1), _video_frame(2)
    rests = [_video_frame(255), _video_frame(255)]
    audios = [_audio_frame() for _ in range(2)]
    runner, sync, _receiver = _make_runner([])

    class _Stopped(_FakeGenerator):
        async def _iterate(self):
            for frame in (shown, audios[0], held, audios[1]):
                yield frame
            runner._on_clear_buffer()
            yield AudioSegmentEnd(interrupted=True)
            for frame in rests:
                yield frame
            yield AudioSegmentEnd(interrupted=False)

    async def main() -> None:
        runner._video_gen = _Stopped([])
        await runner._forward_video()
        for task in list(runner._tasks):
            await task

    asyncio.run(main())

    assert sync.pushed.count(held) == 1
    assert sync.pushed.index(held) < sync.pushed.index(rests[0])
    assert sync.pushed[-2:] == rests


def test_interrupted_segment_end_flushes_held_speech_before_rest() -> None:
    speech_videos = [_video_frame(1), _video_frame(2), _video_frame(3)]
    audios = [_audio_frame() for _ in range(3)]
    # The generator yields idle rest frames after an interrupted end;
    # three of them push the first rest frame past the presentation hold.
    rests = [_video_frame(255), _video_frame(255), _video_frame(255)]
    frames = [
        speech_videos[0],
        audios[0],
        speech_videos[1],
        audios[1],
        AudioSegmentEnd(interrupted=True),
        *rests,
        AudioSegmentEnd(interrupted=False),
    ]
    runner, sync, _receiver = _make_runner(frames)

    asyncio.run(runner._forward_video())

    # One cut point: no synchronizer clear; the held speech picture
    # flushes at the interrupted end, ahead of the rest frames, and
    # everything pushed stays queued for its sound.
    assert ("clear", None) not in sync.events
    assert sync.pushed == [
        audios[0], speech_videos[0], audios[1], speech_videos[1], *rests
    ]
    assert sync.pending == sync.pushed


def test_interrupted_end_drops_held_idle_frames_but_flushes_speech() -> None:
    """At an interrupted end, held rest frames drop instead of flushing
    ahead of the closing pictures; held speech pictures still flush in
    order (they belong to sound already handed over)."""

    async def main() -> None:
        rests = [_video_frame(255), _video_frame(255)]
        frames = [
            AudioSegmentEnd(interrupted=True),
            *rests,
            AudioSegmentEnd(interrupted=False),
        ]
        runner, sync, _receiver = _make_runner(frames)
        speech_first, speech_second = _video_frame(1), _video_frame(2)
        idle_held = _video_frame(255)
        setattr(idle_held, "_lingospeak_idle", True)
        runner._held_video_frames.extend([speech_first, idle_held, speech_second])

        await runner._forward_video()

        assert sync.pushed == [speech_first, speech_second, *rests]

    asyncio.run(main())


def test_clear_buffer_keeps_queues_and_held() -> None:
    async def main() -> None:
        runner, sync, _receiver = _make_runner([])
        pushed_video, pushed_audio = _video_frame(1), _audio_frame()
        await sync.push(pushed_video)
        await sync.push(pushed_audio)
        held = _video_frame(2)
        runner._held_video_frames.append(held)
        runner._on_clear_buffer()
        # The first signal throws nothing away: held pictures and the
        # synchronizer queues (sound already handed over) stay put.
        assert runner._held_video_frames == deque([held])
        for task in list(runner._tasks):
            await task
        assert sync.pending == [pushed_video, pushed_audio]
        assert ("clear", None) not in sync.events

    asyncio.run(main())


def test_clear_keeps_yielded_closing_tail_in_place() -> None:
    """A clear that lands while a flushed reply's closing tail sits in the
    runner queues must not cut speech straight to rest.

    Nothing is thrown away at the first signal and the synchronizer
    queue is not cleared, so the tagged tail frames already queued
    in the synchronizer stay queued there, and the held frames —
    speech ahead of the tail, then the held tail — flush at the
    interrupted segment end, in order, before rest.
    """

    async def main() -> None:
        rests = [_video_frame(255), _video_frame(255), _video_frame(255)]
        frames = [
            AudioSegmentEnd(interrupted=True),
            *rests,
            AudioSegmentEnd(interrupted=False),
        ]
        runner, sync, _receiver = _make_runner(frames)
        stale_speech = _video_frame(1)
        tail_queued = _closing_tail_frame(201)
        tail_held = _closing_tail_frame(202)
        queue = asyncio.Queue()
        queue.put_nowait((tail_queued, None))
        sync._video_queue = queue
        runner._held_video_frames.append(stale_speech)
        runner._held_video_frames.append(tail_held)
        runner._on_clear_buffer()
        assert runner._held_video_frames == deque([stale_speech, tail_held])

        await runner._forward_video()

        assert sync.pushed == [stale_speech, tail_held, *rests]
        assert queue.get_nowait()[0] is tail_queued

    asyncio.run(main())


def test_clear_after_segment_end_preserves_yielded_closing_tail() -> None:
    """Same preservation when the segment end was already processed:
    the held tail stays held at the clear and presents before the
    next frame, not after rest."""

    async def main() -> None:
        rests = [_video_frame(255), _video_frame(255), _video_frame(255)]
        frames = [*rests, AudioSegmentEnd(interrupted=False)]
        runner, sync, _receiver = _make_runner(frames)
        tail = _closing_tail_frame(207)
        runner._held_video_frames.append(tail)
        runner._on_clear_buffer()
        assert runner._held_video_frames == deque([tail])

        await runner._forward_video()

        assert sync.pushed == [tail, *rests]

    asyncio.run(main())


def test_clear_with_anchored_helper_keeps_held_tail_for_flush() -> None:
    """With an anchored helper the held closing tail is kept like any
    held speech picture and flushes at the interrupted end, ahead of
    the closing pictures anchored at the last yielded (cut) picture;
    the tail already queued in the synchronizer is never re-pushed."""

    async def main() -> None:
        rests = [_video_frame(255), _video_frame(255), _video_frame(255)]
        frames = [
            AudioSegmentEnd(interrupted=True),
            *rests,
            AudioSegmentEnd(interrupted=False),
        ]
        runner, sync, _receiver = _make_runner(frames)

        class _AnchoredGenerator(_FakeGenerator):
            def _helper_anchored(self) -> bool:
                return True

        runner._video_gen = _AnchoredGenerator(frames)
        stale_speech = _video_frame(1)
        tail_queued = _closing_tail_frame(201)
        tail_held = _closing_tail_frame(202)
        queue = asyncio.Queue()
        queue.put_nowait((tail_queued, None))
        sync._video_queue = queue
        runner._held_video_frames.append(stale_speech)
        runner._held_video_frames.append(tail_held)
        runner._on_clear_buffer()
        assert runner._held_video_frames == deque([stale_speech, tail_held])

        await runner._forward_video()

        assert tail_queued not in sync.pushed
        assert sync.pushed == [stale_speech, tail_held, *rests]

    asyncio.run(main())


def test_to_video_frame_tags_only_rest_drawn_reply_frames() -> None:
    gen = make_generator(FakeEngine())
    speech = EngineFrame(
        bgra=bytes(4 * 4 * 4),
        width=4,
        height=4,
        audio_rate=16000,
        audio=array("f", [0.3] * 640),
        is_speech=True,
        ends_reply=True,
    )
    tail = EngineFrame(
        bgra=bytes(4 * 4 * 4),
        width=4,
        height=4,
        audio_rate=16000,
        audio=array("f", [0.0] * 640),
        is_speech=False,
        ends_reply=True,
    )
    idle = EngineFrame(
        bgra=bytes(4 * 4 * 4),
        width=4,
        height=4,
        audio_rate=16000,
        audio=array("f", [0.0] * 640),
        idle=True,
    )

    assert not getattr(gen._to_video_frame(speech), "_lingospeak_closing_tail", False)
    assert getattr(gen._to_video_frame(tail), "_lingospeak_closing_tail", False) is True
    assert not getattr(gen._to_video_frame(idle), "_lingospeak_closing_tail", False)


def test_to_video_frame_passes_bgra_through_unswapped() -> None:
    gen = make_generator(FakeEngine())
    bgra = bytes(range(64))
    frame = EngineFrame(
        bgra=bgra,
        width=4,
        height=4,
        audio_rate=16000,
        audio=array("f", [0.0] * 640),
        is_speech=True,
    )
    video = gen._to_video_frame(frame)
    assert video.type == rtc.VideoBufferType.BGRA
    assert bytes(video.data) == bgra
    rgba = bytearray(bgra)
    rgba[0::4] = bgra[2::4]
    rgba[2::4] = bgra[0::4]
    swapped = rtc.VideoFrame(4, 4, rtc.VideoBufferType.RGBA, bytes(rgba))
    assert bytes(video.convert(rtc.VideoBufferType.I420).data) == bytes(
        swapped.convert(rtc.VideoBufferType.I420).data
    )


def test_delay_is_one_frame() -> None:
    # One frame (40 ms), retuned from two by the item 901 sealed
    # preroll captures: dev presented subframe lags centred at
    # -28.8 ms against prod at +3.4 ms (see the constant's comment).
    assert PRESENTATION_VIDEO_DELAY_FRAMES == 1


class _CapturingSynchronizer:
    """Synchronizer stand-in with an explicit capture step.

    Pushed frames pend until `capture_pending` presents them;
    `clear_queue` drops whatever is still pending, as the real
    synchronizer's clear does to never-captured frames.
    """

    def __init__(self) -> None:
        self.pushed = []
        self.pending = []
        self.presented = []
        self.gating_pushes = False
        self.blocked_pushes = 0
        self._push_release = asyncio.Event()
        self._push_release.set()

    def arm_push_gate(self) -> None:
        self.gating_pushes = True
        self._push_release.clear()

    def release_push_gate(self) -> None:
        self.gating_pushes = False
        self._push_release.set()

    async def push(self, frame, timestamp=None) -> None:
        if self.gating_pushes:
            self.blocked_pushes += 1
            await self._push_release.wait()
        self.pushed.append(frame)
        self.pending.append(frame)

    async def clear_queue(self) -> None:
        self.pending.clear()

    def capture_pending(self) -> None:
        self.presented.extend(self.pending)
        self.pending.clear()


def _presented_runner(gen, sync: _CapturingSynchronizer):
    runner = object.__new__(_CodecAvatarRunner)
    runner._video_gen = gen
    runner._av_sync = sync
    runner._audio_recv = _FakeAudioReceiver()
    runner._video_publication = object()
    runner._playback_position = 0.0
    runner._audio_playing = False
    runner._tasks = set()
    runner._held_video_frames = deque()
    runner._debug_frames = False
    runner._debug_forward_counts = {
        "video_received": 0,
        "video_pushed": 0,
        "video_flushed": 0,
    }
    return runner


def _video_tags(frames) -> list[int]:
    return [bytes(frame.data)[0] for frame in frames if isinstance(frame, rtc.VideoFrame)]


async def _wait_until(predicate, timeout: float = 5.0, progress=None) -> None:
    """Waits until `predicate` holds, counting loop turns, not wall time.

    The allowance is `timeout` thousand poll turns (each poll is a
    nominal 1 ms sleep), with or without `progress`. Turns, not wall
    seconds, because a loaded runner deschedules the whole process —
    loop and engine-executor thread together — and wall time spent
    descheduled is not evidence of a standstill: when the process
    resumes, the next piece of progress may still be one draw away,
    past a wall deadline that expired during the stall. No turns run
    while the process is stalled, so the allowance survives it; a
    loop that keeps turning with nothing arriving still exhausts the
    allowance and fails.

    With `progress` (a callable returning a producer liveness
    quantity: a count that changes whenever the producer makes any
    forward motion, not only motion toward the predicate), each
    change to the measured quantity resets the no-progress allowance,
    and a total cap of fifty budgets bounds the other side: progress
    that flows without the predicate ever arriving still fails, just
    later than a standstill. Without `progress`, the budget is the
    total number of turns.

    Liveness must be the broad measure, not the predicate's own
    quantity: healthy stretches where the producer sends only other
    frames (an earlier reply's draws draining after a stop, closing
    or rest frames between replies) freeze the narrow count for
    durations that scale with draw backlog and runner speed, while
    the loop keeps polling — and a turn allowance keyed to the narrow
    count burns out during the drain although the producer is alive
    throughout. Callers whose predicate count can freeze that way
    pass the broad count as `progress`.
    """
    last = progress() if progress is not None else None
    turns_without_progress = 0
    total_turns = 0
    turn_budget = max(1, round(timeout * 1000))
    while not predicate():
        total_turns += 1
        if progress is not None:
            assert total_turns <= turn_budget * 50, "condition never became true"
            value = progress()
            if value != last:
                last = value
                turns_without_progress = 0
            else:
                turns_without_progress += 1
                assert turns_without_progress <= turn_budget, "condition never became true"
        else:
            assert total_turns <= turn_budget, "condition never became true"
        await asyncio.sleep(0.001)


async def _next_item(agen, timeout: float = 5.0):
    """Awaits the next item from `agen`, counting turns, not wall time.

    The hang guard is the same turn budget as `_wait_until` without
    `progress`: `timeout` thousand one-millisecond polls of the
    pending item, so a runner stall that runs no loop turns cannot
    expire it, while an item that never arrives still fails. The
    pending item is cancelled when the budget runs out.
    """
    task = asyncio.ensure_future(agen.__anext__())
    turn_budget = max(1, round(timeout * 1000))
    turns = 0
    try:
        while not task.done():
            turns += 1
            assert turns <= turn_budget, "next item never arrived"
            await asyncio.sleep(0.001)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    return task.result()


def test_wait_until_with_progress_outlasts_the_timeout_while_moving() -> None:
    async def scenario() -> None:
        value = 0

        async def advance() -> None:
            nonlocal value
            for _ in range(10):
                await asyncio.sleep(0.02)
                value += 1

        task = asyncio.create_task(advance())
        # 0.2 s of progress in 0.02 s steps: past a 0.05 s fixed deadline,
        # inside a 50-turn no-progress allowance (about 20 polls per step).
        await _wait_until(lambda: value >= 10, timeout=0.05, progress=lambda: value)
        await task

    asyncio.run(scenario())


def test_wait_until_with_progress_survives_a_loop_stall() -> None:
    async def scenario() -> None:
        value = 0

        async def advance_after_stall() -> None:
            nonlocal value
            # Blocking sleep stands in for a runner that deschedules the
            # whole process: wall time passes with no loop turns at all,
            # and the progress lands only after the loop resumes.
            time.sleep(0.2)
            await asyncio.sleep(0.01)
            value += 1

        task = asyncio.create_task(advance_after_stall())
        # Past the 0.05 s timeout in wall time, inside a few turns.
        await _wait_until(lambda: value >= 1, timeout=0.05, progress=lambda: value)
        await task

    asyncio.run(scenario())


def test_wait_until_with_progress_still_fails_on_a_standstill() -> None:
    async def scenario() -> None:
        value = 0

        async def advance_once() -> None:
            nonlocal value
            await asyncio.sleep(0.01)
            value += 1

        task = asyncio.create_task(advance_once())
        with pytest.raises(AssertionError, match="condition never became true"):
            await _wait_until(lambda: value >= 10, timeout=0.05, progress=lambda: value)
        await task

    asyncio.run(scenario())


def test_wait_until_with_progress_fails_when_progress_never_reaches_the_predicate() -> None:
    async def scenario() -> None:
        value = 0

        async def advance_forever() -> None:
            nonlocal value
            while True:
                await asyncio.sleep(0.001)
                value += 1

        task = asyncio.create_task(advance_forever())
        try:
            # Liveness flows the whole time, so the no-progress
            # allowance never exhausts; the total cap is what fails
            # this wait (fifty budgets of fifty turns at timeout=0.05).
            with pytest.raises(AssertionError, match="condition never became true"):
                await _wait_until(lambda: value >= 10**9, timeout=0.05, progress=lambda: value)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_wait_until_without_progress_survives_a_loop_stall() -> None:
    async def scenario() -> None:
        value = 0

        async def advance_after_stall() -> None:
            nonlocal value
            # Blocking sleep stands in for a runner that deschedules the
            # whole process: wall time passes with no loop turns at all,
            # and the condition lands only after the loop resumes.
            time.sleep(0.2)
            await asyncio.sleep(0.01)
            value += 1

        task = asyncio.create_task(advance_after_stall())
        # Past the 0.05 s timeout in wall time, inside a few turns.
        await _wait_until(lambda: value >= 1, timeout=0.05)
        await task

    asyncio.run(scenario())


def test_wait_until_without_progress_still_fails_on_a_standstill() -> None:
    async def scenario() -> None:
        with pytest.raises(AssertionError, match="condition never became true"):
            await _wait_until(lambda: False, timeout=0.05)

    asyncio.run(scenario())


def test_next_item_survives_a_loop_stall() -> None:
    async def scenario() -> None:
        async def items():
            # Blocking sleep stands in for a runner that deschedules
            # the whole process while the item is being produced.
            time.sleep(0.2)
            await asyncio.sleep(0.01)
            yield 1

        agen = items()
        try:
            # Past a 0.05 s wall deadline, inside a few turns.
            assert await _next_item(agen, timeout=0.05) == 1
        finally:
            await aclose_quietly(agen)

    asyncio.run(scenario())


def test_next_item_still_fails_when_no_item_arrives() -> None:
    async def scenario() -> None:
        async def items():
            await asyncio.sleep(60)
            yield 1

        agen = items()
        try:
            with pytest.raises(AssertionError, match="next item never arrived"):
                await _next_item(agen, timeout=0.05)
        finally:
            await aclose_quietly(agen)

    asyncio.run(scenario())


async def _wait_for_engine_interrupt(fake: FakeEngine) -> None:
    await _wait_until(
        lambda: fake.interrupts >= 1, progress=lambda: fake.index + fake.interrupts
    )


def _closing_frames(count: int) -> list[EngineFrame]:
    return [
        EngineFrame(
            bgra=bytes([200 + step]) * (512 * 512 * 4),
            width=512,
            height=512,
            audio_rate=16000,
            audio=array("f", [0.0] * 640),
            is_speech=False,
            ends_reply=step == count,
        )
        for step in range(1, count + 1)
    ]


def test_presented_closing_completes_before_rest_after_interrupt() -> None:
    """Presented sequence: speech, closing frames, rest — no cut, no hold.

    The generator drains the engine closing frames after the interrupted
    segment end, so the runner's hold-plus-clear at that end cannot
    truncate the closing: every closing step presents before the first
    rest (idle) frame, and no presented frame repeats the previous one.
    """

    async def scenario() -> None:
        fake = FakeEngine()
        fake.closing_frames = _closing_frames(5)
        gen = make_generator(fake)
        sync = _CapturingSynchronizer()
        runner = _presented_runner(gen, sync)
        forward = asyncio.create_task(runner._forward_video())
        try:
            for frame in tone_frames(24000, 1.0):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            await _wait_until(
                lambda: len([t for t in _video_tags(sync.pushed) if t < 200]) >= 3,
                progress=lambda: len(sync.pushed),
            )
            sync.capture_pending()

            # Force the generator behind on speech: block the forward
            # loop inside a synchronizer push, so the generator is
            # suspended at its current yield with the remaining speech
            # still queued behind it when the interrupt lands. The
            # interrupt itself runs on the (idle) engine executor.
            sync.arm_push_gate()
            await _wait_until(
                lambda: sync.blocked_pushes >= 1,
                progress=lambda: sync.blocked_pushes + len(sync.pushed),
            )
            runner._on_clear_buffer()
            await _wait_for_engine_interrupt(fake)
            sync.release_push_gate()
            await _wait_until(
                lambda: len([t for t in _video_tags(sync.pending) if t == 255]) >= 2,
                progress=lambda: len(sync.pushed) + len(sync.pending),
            )
            sync.capture_pending()
        finally:
            sync.release_push_gate()
            forward.cancel()
            await gen.aclose()

        presented = _video_tags(sync.presented)
        closing_at = presented.index(201)
        assert presented[closing_at : closing_at + 5] == [201, 202, 203, 204, 205]
        # The closing follows the last presented speech frame and completes
        # before the first rest frame: no cut, and no closing step held
        # or dropped between the speech frame and rest.
        assert presented[closing_at - 1] < 200
        assert presented[closing_at + 5] == 255

    asyncio.run(scenario())


def test_runner_clear_names_last_yielded_serial_at_the_cut() -> None:
    """A runner clear names the last yielded serial (the cut point).

    The generator has already yielded frames the runner still holds (and
    one more is blocked inside its synchronizer push) when the clear
    lands: their sound was already handed over, so the held frames
    flush at the interrupted end and the anchored interrupt closes
    from the last yielded picture — ahead of the last pushed one.
    """

    async def scenario() -> None:
        fake = FakeEngine()
        fake.helper_version = "0.2.19"
        fake.closing_frames = _closing_frames(5)
        gen = make_generator(fake)
        sync = _CapturingSynchronizer()
        runner = _presented_runner(gen, sync)
        forward = asyncio.create_task(runner._forward_video())
        try:
            for frame in tone_frames(24000, 1.0):
                await gen.push_audio(frame)
            await _wait_until(
                lambda: len([t for t in _video_tags(sync.pushed) if t < 200]) >= 3,
                progress=lambda: len(sync.pushed),
            )
            sync.capture_pending()
            sync.arm_push_gate()
            await _wait_until(
                lambda: sync.blocked_pushes >= 1,
                progress=lambda: sync.blocked_pushes + len(sync.pushed),
            )
            pushed_serials = [
                getattr(frame, "_lingospeak_serial", None)
                for frame in sync.pushed
                if isinstance(frame, rtc.VideoFrame)
            ]
            runner._on_clear_buffer()
            yielded_at_clear = gen._last_yielded_serial
            await _wait_for_engine_interrupt(fake)
            sync.release_push_gate()
            assert pushed_serials[-1] is not None, "pushed frames carry serials"
            assert yielded_at_clear is not None
            assert fake.interrupt_presented[-1] == yielded_at_clear
            assert fake.interrupt_presented[-1] > pushed_serials[-1]
        finally:
            sync.release_push_gate()
            forward.cancel()
            await gen.aclose()

    asyncio.run(scenario())


def test_runner_clear_marks_the_segment_interrupted_synchronously() -> None:
    """The runner clear marks the segment interrupted before it returns.

    The framework step defers the generator clear to a task; if the
    marking waited for that task, the generator loop could process
    the segment's queued normal end first (under load, repeatedly)
    and present an idle rest frame before the closing pictures.
    Marking at callback entry makes the interruption atomic with
    respect to the generator loop: no await runs between the runner
    clear returning and the marking being visible.
    """

    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        sync = _CapturingSynchronizer()
        runner = _presented_runner(gen, sync)
        try:
            for frame in tone_frames(24000, 0.2):
                await gen.push_audio(frame)
            segment = gen._yield_segment()
            assert segment is not None
            assert not segment.end_interrupted
            epoch_before = gen._epoch
            runner._on_clear_buffer()
            # No await since the call: the marking must already hold.
            assert gen._epoch != epoch_before
            assert segment.end_pending
            assert segment.end_interrupted
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_yielded_serial_wins_for_interrupt_presented_for_idle() -> None:
    """An anchored interrupt names the cut point (last yielded serial);
    an idle draw still names the last presented serial."""

    async def scenario() -> None:
        fake = FakeEngine()
        fake.helper_version = "0.2.19"
        gen = make_generator(fake)
        try:
            gen._last_yielded_serial = 41
            presented = rtc.VideoFrame(2, 2, rtc.VideoBufferType.BGRA, bytes(16))
            presented._lingospeak_serial = 37
            gen.note_presented_frame(presented)
            assert gen._interrupt_serial() == 41
            assert gen._idle_serial() == 37
            assert gen._last_presented_frame is not None
            assert bytes(gen._last_presented_frame[0]) == bytes(16)
            # A frame yielded before the current epoch (pre-interrupt) is
            # dropped unseen, so repeats hold the presented picture; a
            # frame yielded in this epoch repeats itself.
            gen._last_yielded_frame = (b"y" * 16, 2, 2)
            assert gen._repeat_source() is gen._last_presented_frame
            gen._note_yielded(SimpleNamespace(_lingospeak_serial=41))
            assert gen._repeat_source() is gen._last_yielded_frame
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_presented_rest_after_interrupted_tiny_reply_without_closing_frames() -> None:
    """An interrupted tiny reply has no closing frames: speech never
    presents, rest follows with no hold (every presented rest frame is
    the next idle frame, here indistinguishable by tag beyond flow)."""

    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        sync = _CapturingSynchronizer()
        runner = _presented_runner(gen, sync)
        # A tiny reply: fed one chunk, then cleared before the forward
        # loop ever runs, so no frame of it is due.
        await gen.push_pcm(array("f", [0.3] * 640), 16000)
        gen.clear_buffer()
        await _wait_for_engine_interrupt(fake)
        forward = asyncio.create_task(runner._forward_video())
        try:
            await _wait_until(
                lambda: len([t for t in _video_tags(sync.pushed) if t == 255]) >= 3,
                progress=lambda: len(sync.pushed),
            )
            sync.capture_pending()
        finally:
            forward.cancel()
            await gen.aclose()

        presented = _video_tags(sync.presented)
        # No speech frame from the tiny reply presented, and idle rest
        # frames flow (three captured) instead of holding one frame.
        assert presented
        assert all(tag == 255 for tag in presented)
        assert len(presented) >= 3

    asyncio.run(scenario())


def test_forward_debug_counts_only_when_debug_enabled() -> None:
    videos = [_video_frame() for _ in range(3)]
    runner, _sync, _receiver = _make_runner([*videos, AudioSegmentEnd(interrupted=False)])

    asyncio.run(runner._forward_video())
    assert getattr(runner, "_debug_forward_counts", None) is None

    runner2, _sync2, _receiver2 = _make_runner([*videos, AudioSegmentEnd(interrupted=False)])
    runner2._debug_frames = True
    asyncio.run(runner2._forward_video())
    assert runner2._debug_forward_counts == {
        "video_received": 3,
        "video_pushed": 2,
        "video_flushed": 1,
    }


def test_interrupted_segment_end_cuts_queued_audio_at_the_frontier(monkeypatch) -> None:
    """At an interrupted end the sound already queued in the audio
    source is cut at the handed-over frontier, so the voice stops
    there instead of playing out its queue behind the closing
    pictures; a normal end never cuts."""
    monkeypatch.setattr(avatar_module, "PRESENTATION_AUDIO_HOLD_MS", 0)

    class _FakeAudioSource:
        def __init__(self):
            self.clears = 0
            self.captured = []

        def clear_queue(self):
            self.clears += 1

        def capture_frame(self, frame):
            self.captured.append(frame)

        def queued_duration(self):
            return 0.08

    # Loud constant audio so the fade tail is measurable sample-wise.
    loud = rtc.AudioFrame(b"\x00\x40" * 1600, 16000, 1, 1600)
    videos = [_video_frame() for _ in range(2)]
    audios = [loud, loud]
    frames = [
        videos[0], audios[0],
        videos[1], audios[1],
        AudioSegmentEnd(interrupted=True),
        videos[0], audios[0],
        AudioSegmentEnd(interrupted=False),
    ]
    runner, _sync, _receiver = _make_runner(frames)
    source = _FakeAudioSource()
    runner._audio_source = source

    asyncio.run(runner._forward_video())

    assert source.clears == 1
    # Soft end instead of a hard cut: a faded tail is captured after
    # the clear, ramping down to (near) silence.
    assert source.captured, "no faded tail captured"
    tail = source.captured[-1]
    import struct as _struct

    samples = _struct.unpack("<%dh" % tail.samples_per_channel, bytes(tail.data))
    assert abs(samples[0]) > 8000
    assert abs(samples[-1]) < 200


def test_normal_segment_end_never_cuts_queued_audio(monkeypatch) -> None:
    monkeypatch.setattr(avatar_module, "PRESENTATION_AUDIO_HOLD_MS", 0)

    class _FakeAudioSource:
        def __init__(self):
            self.clears = 0

        def clear_queue(self):
            self.clears += 1

        def queued_duration(self):
            return 0.08

    videos = [_video_frame() for _ in range(2)]
    audios = [_audio_frame() for _ in range(2)]
    frames = [
        videos[0], audios[0],
        videos[1], audios[1],
        AudioSegmentEnd(interrupted=False),
    ]
    runner, _sync, _receiver = _make_runner(frames)
    source = _FakeAudioSource()
    runner._audio_source = source

    asyncio.run(runner._forward_video())

    assert source.clears == 0


def test_answer_after_cut_plays_uncut(monkeypatch) -> None:
    """An interruption followed at once by the next answer: the cut
    happens once at the interrupted end and the next answer's sound
    reaches the synchronizer complete (no word lost to the cut)."""
    monkeypatch.setattr(avatar_module, "PRESENTATION_AUDIO_HOLD_MS", 0)

    class _FakeAudioSource:
        def __init__(self):
            self.clears = 0
            self.captured = []

        def clear_queue(self):
            self.clears += 1

        def capture_frame(self, frame):
            self.captured.append(frame)

        def queued_duration(self):
            return 0.08

    videos = [_video_frame() for _ in range(3)]
    audios = [_audio_frame() for _ in range(3)]
    frames = [
        videos[0], audios[0],
        videos[1], audios[1],
        AudioSegmentEnd(interrupted=True),
        videos[2], audios[2],
        AudioSegmentEnd(interrupted=False),
    ]
    runner, sync, _receiver = _make_runner(frames)
    source = _FakeAudioSource()
    runner._audio_source = source

    asyncio.run(runner._forward_video())

    assert source.clears == 1
    assert audios[2] in sync.pushed


def test_audio_hold_is_zero_ms_so_it_does_not_stack_with_runtime_compensation() -> None:
    assert PRESENTATION_AUDIO_HOLD_MS == 0


def test_audio_hold_default_pushes_audio_as_yielded_video_one_frame_behind() -> None:
    videos = [_video_frame(fill) for fill in (1, 2, 3)]
    audios = [_filled_audio_frame(fill) for fill in (1, 2, 3)]
    frames = []
    for video, audio in zip(videos, audios):
        frames.extend([video, audio])
    frames.append(AudioSegmentEnd(interrupted=False))
    runner, sync, receiver = _make_runner(frames)

    asyncio.run(runner._forward_video())

    assert sync.pushed == [
        audios[0],
        videos[0],
        audios[1],
        videos[1],
        audios[2],
        videos[2],
    ]
    assert b"".join(bytes(frame.data) for frame in _pushed_audio(sync)) == b"".join(
        bytes(frame.data) for frame in audios
    )
    assert receiver.started_notifications == 1
    assert len(receiver.finished_notifications) == 1
    assert abs(receiver.finished_notifications[0][0] - 0.3) < 1e-9


def test_audio_hold_flushes_before_held_video_at_a_normal_segment_end(
    monkeypatch,
) -> None:
    monkeypatch.setattr(avatar_module, "PRESENTATION_AUDIO_HOLD_MS", 20)
    videos = [_video_frame(fill) for fill in (1, 2, 3)]
    audios = [_filled_audio_frame(fill) for fill in (1, 2, 3)]
    frames = []
    for video, audio in zip(videos, audios):
        frames.extend([video, audio])
    frames.append(AudioSegmentEnd(interrupted=False))
    runner, sync, _receiver = _make_runner(frames)

    asyncio.run(runner._forward_video())

    pushed = sync.pushed
    assert [type(frame) for frame in pushed] == [
        rtc.AudioFrame,
        rtc.VideoFrame,
        rtc.AudioFrame,
        rtc.VideoFrame,
        rtc.AudioFrame,
        rtc.AudioFrame,
        rtc.VideoFrame,
    ]
    tail = pushed[-2]
    assert isinstance(tail, rtc.AudioFrame)
    assert bytes(tail.data) == bytes(audios[2].data)[-640:]
    assert pushed[-1] == videos[2]
    assert pushed[3] == videos[1]
    assert b"".join(bytes(frame.data) for frame in _pushed_audio(sync)) == b"".join(
        bytes(frame.data) for frame in audios
    )


def test_audio_hold_zero_pushes_audio_unchanged(monkeypatch) -> None:
    monkeypatch.setattr(avatar_module, "PRESENTATION_AUDIO_HOLD_MS", 0)
    audios = [_filled_audio_frame(fill) for fill in (1, 2)]
    runner, sync, receiver = _make_runner([*audios, AudioSegmentEnd(interrupted=False)])

    asyncio.run(runner._forward_video())

    assert _pushed_audio(sync) == audios
    assert receiver.started_notifications == 1


def test_audio_hold_shifts_audio_by_the_hold_and_flushes_at_segment_end(
    monkeypatch,
) -> None:
    """A 20 ms hold at 16 kHz keeps 320 samples back: the first push is
    1280 of 1600 samples, steady pushes are full frames made of the held
    tail plus the new head, and the held tail flushes at the segment end
    with every input byte presented exactly once, in order."""
    monkeypatch.setattr(avatar_module, "PRESENTATION_AUDIO_HOLD_MS", 20)
    audios = [_filled_audio_frame(fill) for fill in (1, 2, 3)]
    runner, sync, receiver = _make_runner([*audios, AudioSegmentEnd(interrupted=False)])

    asyncio.run(runner._forward_video())

    pushed = _pushed_audio(sync)
    assert [len(bytes(frame.data)) for frame in pushed] == [2560, 3200, 3200, 640]
    assert b"".join(bytes(frame.data) for frame in pushed) == b"".join(
        bytes(frame.data) for frame in audios
    )
    assert len(receiver.finished_notifications) == 1
    assert abs(receiver.finished_notifications[0][0] - 0.3) < 1e-9
    assert receiver.started_notifications == 1
    assert getattr(runner, "_held_audio", bytearray()) == bytearray()


def test_audio_hold_tail_drops_at_an_interrupted_segment_end(monkeypatch) -> None:
    """The held tail of an interrupted segment never presents after the
    interrupt: it drops with the segment, and the next segment presents
    its own audio in full."""
    monkeypatch.setattr(avatar_module, "PRESENTATION_AUDIO_HOLD_MS", 20)
    audios = [_filled_audio_frame(fill) for fill in (1, 2, 3)]
    frames = [
        audios[0],
        audios[1],
        AudioSegmentEnd(interrupted=True),
        audios[2],
        AudioSegmentEnd(interrupted=False),
    ]
    runner, sync, _receiver = _make_runner(frames)

    asyncio.run(runner._forward_video())

    pushed = _pushed_audio(sync)
    assert b"".join(bytes(frame.data) for frame in pushed) == (
        bytes(audios[0].data) + bytes(audios[1].data)[:2560] + bytes(audios[2].data)
    )


def test_clear_buffer_drops_held_audio(monkeypatch) -> None:
    """A clear drops audio still inside the hold, so no stale speech
    presents late from the buffer."""
    monkeypatch.setattr(avatar_module, "PRESENTATION_AUDIO_HOLD_MS", 20)

    async def main() -> None:
        runner, _sync, _receiver = _make_runner([_filled_audio_frame(1)])
        await runner._forward_video()
        assert len(runner._held_audio) == 640
        runner._on_clear_buffer()
        assert runner._held_audio == bytearray()
        for task in list(runner._tasks):
            await task

    asyncio.run(main())


def test_pump_pending_sends_empty_payload_despite_last_yielded_serial() -> None:
    """A poke must not name the last yielded serial: when speech frames
    are still queued, the idle fallback a poke may draw presents after
    them, so anchoring it at the last yielded picture starts its closing
    ~a queue depth in the past and cuts (diag54)."""

    async def scenario() -> None:
        fake = FakeEngine()
        fake.helper_version = "0.2.19"
        gen = make_generator(fake)
        try:
            gen._last_yielded_serial = 7
            assert await gen._pump_pending() is False
            assert fake.pump_presented == [None]
        finally:
            await gen.aclose()

    asyncio.run(scenario())


class _StallPokeEngine(FakeEngine):
    """Fake helper with the poke-fallback contract: a poke that draws no
    speech appends one idle-fallback frame following the anchored
    picture — the `presented` serial when given, else the newest handed
    out. The fallback's first byte is that picture's speech tag, so the
    presented sequence shows which picture the fallback follows."""

    def __init__(self) -> None:
        super().__init__()
        self.handed_out: list[int] = []
        self.stalled = False

    def _frame(self, piece, *, ends: bool) -> EngineFrame:
        frame = super()._frame(piece, ends=ends)
        self.handed_out.append(frame.bgra[0])
        return frame

    def pump_frames(self, presented=None):  # type: ignore[override]
        if not self.stalled:
            return super().pump_frames(presented)
        self.pump_presented.append(presented)
        anchor = self.handed_out[presented] if presented is not None else self.handed_out[-1]
        return [
            EngineFrame(
                bgra=bytes([anchor]) * (512 * 512 * 4),
                width=512,
                height=512,
                audio_rate=16000,
                audio=array("f", [0.0] * 640),
                idle=True,
            )
        ]


def test_stall_poke_idle_fallback_follows_last_queued_speech_frame() -> None:
    """Presented sequence: yielded speech, queued speech, stall-poke idle
    fallback — the fallback follows the last queued speech frame (its
    actual predecessor in presentation order), not the last yielded
    frame, so no cut. The poke itself must carry no serial."""

    async def scenario() -> None:
        fake = _StallPokeEngine()
        fake.helper_version = "0.2.19"
        gen = make_generator(fake)
        try:
            for _ in range(5):
                fake.feed(array("f", [0.3] * 960), 24000)
            assert await gen._pump_pending() is True
            # The generator yields the first two speech frames; three
            # stay queued behind them.
            yielded = []
            for _ in range(2):
                frame = gen._queue.popleft()
                gen._note_yielded(frame)
                yielded.append(frame.bgra[0])
            assert yielded == [0, 1]
            assert gen._last_yielded_serial == 1
            assert [frame.bgra[0] for frame in gen._queue] == [2, 3, 4]

            fake.stalled = True
            assert await gen._pump_pending() is True

            presented = yielded + [frame.bgra[0] for frame in gen._queue]
            assert presented == [0, 1, 2, 3, 4, 4]
            assert fake.pump_presented[-1] is None
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_direct_idle_frame_still_sends_last_yielded_serial() -> None:
    """A direct idle draw still anchors at the last yielded picture: with
    the generator queue empty the idle presents right after it, so the
    yielded serial is the correct predecessor there."""

    async def scenario() -> None:
        fake = FakeEngine()
        fake.helper_version = "0.2.19"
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
                item = await _next_item(agen)
                if isinstance(item, rtc.VideoFrame):
                    idles.append(item)
            assert all(bytes(i.data)[0] == 255 for i in idles)
            # Index 0 is the loop-start warmup idle draw (nothing
            # yielded yet, so no anchor); it consumes handed-out
            # serial 1 (discarded after tagging), so the direct idles
            # after it anchor at the last yielded serials 0 then 2.
            assert fake.idle_presented[0] is None
            assert fake.idle_presented[1:3] == [0, 2]
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

    asyncio.run(scenario())


class _FilmEngine(FakeEngine):
    """A film cursor like the helper's: every picture's first byte is its film
    place, and an anchored interrupt rewinds the cursor to just after the named
    handed-out picture before making its closing pictures."""

    def __init__(self, poke_delay: float) -> None:
        super().__init__()
        self.helper_version = "0.3.0"
        self.places: list[int] = []  # film place by handed-out serial
        self.cursor = 0
        self.closing = 0
        self.poke_delay = poke_delay
        self.idle_pokes = 0  # pokes of an open reply answered with the idle film

    def _picture(self, **kwargs) -> EngineFrame:
        frame = EngineFrame(
            bgra=bytes([self.cursor]) * (512 * 512 * 4),
            width=512,
            height=512,
            audio_rate=16000,
            audio=array("f", [0.0] * 640),
            **kwargs,
        )
        self.places.append(self.cursor)
        self.cursor += 1
        return frame

    def interrupt(self, presented=None) -> None:
        super().interrupt(presented)
        if presented is not None:
            self.cursor = self.places[presented] + 1
        self.closing = 5

    def pump_frames(self, presented=None) -> list[EngineFrame]:
        time.sleep(self.poke_delay)
        if self.closing:
            count, self.closing = self.closing, 0
            return [self._picture(ends_reply=i == count - 1) for i in range(count)]
        if self.idle_pokes and self._replies:
            self.idle_pokes -= 1
            return [self._picture(idle=True)]
        frames: list[EngineFrame] = []
        while self._replies and len(frames) < 4:
            chunks, closed = self._replies[0]
            if not chunks:
                if not closed:
                    break
                self._replies.popleft()
                continue
            chunks.popleft()
            ends = closed and not chunks
            frames.append(self._picture(is_speech=True, ends_reply=ends))
        return frames

    def idle_frame(self, presented=None) -> EngineFrame:
        return self._picture(idle=True)


class _ShownSynchronizer(_CapturingSynchronizer):
    """Every pushed frame is shown at once, so none can be dropped unseen."""

    async def push(self, frame, timestamp=None) -> None:
        self.pushed.append(frame)


@pytest.mark.parametrize("second_stop_after", [None, 2, 4])
@pytest.mark.parametrize("poke_delay", [0.0, 0.06])
def test_film_goes_forward_one_picture_at_a_time_after_a_stop(
    poke_delay, second_stop_after
) -> None:
    """A stop landing in any pace wait never sends a picture ahead of the
    closing: the film never goes back. Places dropped with the
    generator queue at the cut (their sound was never handed over
    either) may skip by the queue depth, so steps are >= 0, not <= 1."""

    async def scenario(stop_at: int) -> list[int]:
        fake = _FilmEngine(poke_delay)
        gen = make_generator(fake)
        sync = _ShownSynchronizer()
        runner = _presented_runner(gen, sync)
        stops = {stop_at}
        if second_stop_after is not None:
            stops.add(stop_at + second_stop_after)
        paces = 0
        shown_at_stop = None
        pace = gen._pace

        async def stopping_pace() -> None:
            nonlocal paces, shown_at_stop
            paces += 1
            if paces in stops:
                if shown_at_stop is None:
                    shown_at_stop = len(_video_tags(sync.pushed))
                runner._on_clear_buffer()
                await asyncio.sleep(0.005)
            await pace()

        gen._pace = stopping_pace
        forward = asyncio.create_task(runner._forward_video())
        try:
            for frame in tone_frames(24000, 0.8):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            await _wait_until(
                lambda: paces >= max(stops) + 12,
                progress=lambda: paces + len(sync.pushed),
            )
        finally:
            forward.cancel()
            await gen.aclose()
        assert shown_at_stop is not None
        return _video_tags(sync.pushed)[max(shown_at_stop - 1, 0) :]

    for stop_at in range(3, 23):
        film = asyncio.run(scenario(stop_at))
        steps = [b - a for a, b in zip(film, film[1:])]
        assert all(step >= 0 for step in steps), f"stop in pace wait {stop_at}: {film}"


def test_film_goes_on_until_a_late_first_speech_picture() -> None:
    """While a reply waits for its first speech picture the helper answers
    pokes with the idle film; each of those pictures is sent, so the film
    neither stands still nor jumps when speech takes over."""

    async def scenario() -> None:
        fake = _FilmEngine(0.0)
        fake.idle_pokes = 24
        gen = make_generator(fake)
        sync = _ShownSynchronizer()
        runner = _presented_runner(gen, sync)
        forward = asyncio.create_task(runner._forward_video())
        try:
            await _wait_until(
                lambda: len(_video_tags(sync.pushed)) >= 3,
                progress=lambda: len(sync.pushed),
            )
            for frame in tone_frames(24000, 0.4):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            await _wait_until(
                lambda: len(_video_tags(sync.pushed)) >= 45,
                progress=lambda: len(sync.pushed),
            )
        finally:
            forward.cancel()
            await gen.aclose()
        film = _video_tags(sync.pushed)
        assert fake.idle_pokes == 0
        assert [b - a for a, b in zip(film, film[1:])] == [1] * (len(film) - 1), film

    asyncio.run(scenario())
