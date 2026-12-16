"""Runner presentation delay: video held behind its paired audio.

The runner override in `avatar.py` holds video frames back
`PRESENTATION_VIDEO_DELAY_FRAMES` behind the audio they were paired
with, flushes them at a normal segment end, and drops them at an
interrupt or clear. These tests drive `_forward_video` with a fake
generator and a recording synchronizer; the runner is built without
`__init__` so no LiveKit FFI room or sources are needed.
"""

from __future__ import annotations

import asyncio
from collections import deque

from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd

from livekit.plugins.lingospeak.avatar import (
    PRESENTATION_VIDEO_DELAY_FRAMES,
    _CodecAvatarRunner,
)


def _video_frame(fill: int = 0) -> rtc.VideoFrame:
    return rtc.VideoFrame(2, 2, rtc.VideoBufferType.RGBA, bytes([fill]) * 16)


def _audio_frame() -> rtc.AudioFrame:
    return rtc.AudioFrame(bytes(2 * 1600), 16000, 1, 1600)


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


def test_video_is_held_two_frames_behind_audio_and_flushed_at_segment_end() -> None:
    videos = [_video_frame() for _ in range(4)]
    audios = [_audio_frame() for _ in range(4)]
    frames = []
    for video, audio in zip(videos, audios):
        frames.extend([video, audio])
    frames.append(AudioSegmentEnd(interrupted=False))
    runner, sync, receiver = _make_runner(frames)

    asyncio.run(runner._forward_video())

    expected = [
        audios[0], audios[1], videos[0],
        audios[2], videos[1],
        audios[3], videos[2], videos[3],
    ]
    assert sync.pushed == expected
    assert runner._held_video_frames == deque()
    assert receiver.started_notifications == 1
    assert len(receiver.finished_notifications) == 1


def test_interrupted_segment_end_drops_held_video() -> None:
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

    asyncio.run(runner._forward_video())

    # The held first two video frames are dropped at the interrupt; the
    # next segment's frame is flushed at its normal end.
    assert sync.pushed == [audios[0], audios[1], audios[2], videos[2]]


def test_clear_buffer_drops_held_video() -> None:
    async def main() -> None:
        runner, _sync, _receiver = _make_runner([])
        held = _video_frame()
        runner._held_video_frames.append(held)
        runner._on_clear_buffer()
        assert runner._held_video_frames == deque()
        for task in list(runner._tasks):
            await task

    asyncio.run(main())


def test_interrupted_segment_end_clears_synchronizer_so_rest_frame_presents_next() -> None:
    speech_videos = [_video_frame(1), _video_frame(2), _video_frame(3)]
    audios = [_audio_frame() for _ in range(3)]
    # The generator yields idle rest frames after an interrupted end;
    # three of them push the first rest frame past the presentation hold.
    rests = [_video_frame(255), _video_frame(255), _video_frame(255)]
    frames = [
        speech_videos[0], audios[0],
        speech_videos[1], audios[1],
        AudioSegmentEnd(interrupted=True),
        *rests,
        AudioSegmentEnd(interrupted=False),
    ]
    runner, sync, _receiver = _make_runner(frames)

    asyncio.run(runner._forward_video())

    clear_at = [i for i, (kind, _frame) in enumerate(sync.events) if kind == "clear"]
    assert len(clear_at) == 1
    first_rest_push = next(
        i for i, (kind, frame) in enumerate(sync.events)
        if kind == "push" and frame is rests[0]
    )
    assert clear_at[0] < first_rest_push
    # Stale speech pushed before the interrupt never presents: only the
    # rest frames pushed after the clear remain pending in the sync queue.
    assert sync.pending == rests


def test_clear_buffer_clears_synchronizer_queues() -> None:
    async def main() -> None:
        runner, sync, _receiver = _make_runner([])
        await sync.push(_video_frame(1))
        await sync.push(_audio_frame())
        runner._held_video_frames.append(_video_frame(2))
        runner._on_clear_buffer()
        assert runner._held_video_frames == deque()
        for task in list(runner._tasks):
            await task
        assert sync.pending == []
        assert ("clear", None) in sync.events

    asyncio.run(main())


def test_delay_is_two_frames() -> None:
    assert PRESENTATION_VIDEO_DELAY_FRAMES == 2


def test_forward_debug_counts_only_when_debug_enabled() -> None:
    videos = [_video_frame() for _ in range(3)]
    runner, _sync, _receiver = _make_runner(
        [*videos, AudioSegmentEnd(interrupted=False)]
    )

    asyncio.run(runner._forward_video())
    assert getattr(runner, "_debug_forward_counts", None) is None

    runner2, _sync2, _receiver2 = _make_runner(
        [*videos, AudioSegmentEnd(interrupted=False)]
    )
    runner2._debug_frames = True
    asyncio.run(runner2._forward_video())
    assert runner2._debug_forward_counts == {
        "video_received": 3,
        "video_pushed": 1,
        "video_flushed": 2,
        "video_dropped_held": 0,
    }
