"""Customer playback core: schedule events, lead validation, runner suppression.

`publish_audio=False` publishes video only. The generator emits one
`playback_scheduled` event per yielded speech frame, heard accounting is
unchanged, and hosted billing refuses the combination.
"""

from __future__ import annotations

import asyncio
import json
import logging
import types

import pytest
from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd

from livekit.plugins.lingospeak import (
    RPC_PLAYBACK_SCHEDULED,
    AvatarWorker,
    HostedLease,
    LeaseGuard,
    LingospeakAvatarConfig,
    LingospeakAvatarSession,
    LingospeakVideoGenerator,
    MeteringSession,
    NullReporter,
    PlaybackScheduledEvent,
)
from livekit.plugins.lingospeak import avatar as avatar_module
from livekit.plugins.lingospeak.avatar import (
    _PlaybackScheduleSender,
    _forward_playback_events,
    _make_runner,
    _scheduled_play_at_ms,
)
from test_listening_state import (
    FakeAgentSession,
    FakeSenderParticipant,
    FakeSenderRoom,
    settle,
)
from test_unit import FakeEngine, make_generator, tone_frames
from test_wire_contract import AVATAR, BOUND, OTHER, FakeRoom


async def next_item(agen):
    return await asyncio.wait_for(agen.__anext__(), timeout=5)


async def wait_for_engine_interrupt(fake: FakeEngine) -> None:
    for _ in range(200):
        if fake.interrupts >= 1:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("engine interrupt never ran")


def record_playback(gen, log: list, scheduled: list) -> None:
    gen.on("playback_started", lambda ev: log.append(("started", ev)))
    gen.on("playback_finished", lambda ev: log.append(("finished", ev)))

    def _scheduled(ev) -> None:
        log.append(("scheduled", ev))
        scheduled.append(ev)

    gen.on("playback_scheduled", _scheduled)


async def consume_to_segment_end(agen, log: list | None = None) -> list:
    items = []
    while True:
        item = await next_item(agen)
        items.append(item)
        if log is not None:
            log.append(("item", item))
        if isinstance(item, AudioSegmentEnd):
            return items


def test_scheduled_play_at_arithmetic_is_exact() -> None:
    anchor_epoch = 1_700_000_000_000
    hold_ms = avatar_module.PRESENTATION_AUDIO_HOLD_MS
    assert hold_ms == 0
    # Agreement with published mode by construction: a frame yielded at
    # anchor + 1250 ms is presented as published audio at that time plus
    # the presentation hold, and the customer schedule is that presented
    # time minus the lead, so with a zero lead the schedules coincide
    # for the same frame.
    presented_ms = anchor_epoch + 1250 + hold_ms
    assert _scheduled_play_at_ms(anchor_epoch, 100.0, 101.25, 0) == presented_ms
    assert _scheduled_play_at_ms(anchor_epoch, 100.0, 101.25, 200) == presented_ms - 200
    assert (
        _scheduled_play_at_ms(anchor_epoch, 100.0, 100.0, 200)
        == anchor_epoch + hold_ms - 200
    )
    # The helper takes no wall-clock "now" after anchoring, so a wall step
    # mid-segment cannot move the result: same monotonic inputs, same output.
    assert (
        _scheduled_play_at_ms(anchor_epoch, 100.0, 102.5, 200)
        == anchor_epoch + 2300 + hold_ms
    )
    table = [
        _scheduled_play_at_ms(anchor_epoch, 100.0, now, 200)
        for now in (100.0, 100.04, 100.08, 100.12)
    ]
    assert table == [
        anchor_epoch + hold_ms - 200,
        anchor_epoch + hold_ms - 160,
        anchor_epoch + hold_ms - 120,
        anchor_epoch + hold_ms - 80,
    ]
    assert all(b > a for a, b in zip(table, table[1:]))
    assert RPC_PLAYBACK_SCHEDULED == "lingospeak.playback_scheduled"
    event = PlaybackScheduledEvent(1, 2, 3, 4, 5)
    assert (
        event.play_at_ms,
        event.segment_seq,
        event.frame_index,
        event.sample_rate,
        event.samples_per_frame,
    ) == (1, 2, 3, 4, 5)


def test_lead_validation_rejects_bad_values() -> None:
    for bad in (True, -1, 5001, 200.0, "200"):
        with pytest.raises(ValueError, match="play_at_lead_ms"):
            make_generator(FakeEngine(), play_at_lead_ms=bad)

    async def scenario() -> None:
        for good in (0, 5000):
            gen = make_generator(FakeEngine(), play_at_lead_ms=good)
            await gen.aclose()

    asyncio.run(scenario())


def test_publish_audio_must_be_a_real_bool() -> None:
    for bad in ("false", 1, None):
        config = LingospeakAvatarConfig(avatar_package="unused", publish_audio=bad)
        with pytest.raises(ValueError, match="publish_audio"):
            config.validate_hosted_start()
        with pytest.raises(ValueError, match="publish_audio"):
            make_generator(FakeEngine(), publish_audio=bad)
        with pytest.raises(ValueError, match="publish_audio"):
            _make_runner(
                FakeRoom(),
                LingospeakAvatarConfig(
                    avatar_package="unused",
                    sender_identity=BOUND,
                    publish_audio=bad,
                ),
                engine=FakeEngine(),
            )


def test_customer_mode_emits_scheduled_per_speech_frame() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake, publish_audio=False)
        log: list = []
        scheduled: list = []
        record_playback(gen, log, scheduled)
        try:
            for frame in tone_frames(24000, 0.4):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            agen = gen.__aiter__()
            items = await consume_to_segment_end(agen, log)

            assert len(scheduled) == 10
            assert [ev.frame_index for ev in scheduled] == list(range(10))
            assert len({ev.segment_seq for ev in scheduled}) == 1
            assert all(ev.sample_rate == 24000 for ev in scheduled)
            assert all(ev.samples_per_frame == 960 for ev in scheduled)
            play_ats = [ev.play_at_ms for ev in scheduled]
            assert all(b >= a for a, b in zip(play_ats, play_ats[1:]))
            started_ev = next(ev for kind, ev in log if kind == "started")
            started_ms = int(started_ev.created_at * 1000)
            # play_at is presented-audio time minus the 200 ms lead, and
            # presented time is the first yield (started) plus the
            # presentation hold the published runner applies.
            hold_ms = avatar_module.PRESENTATION_AUDIO_HOLD_MS
            assert (
                started_ms + hold_ms
                <= scheduled[0].play_at_ms + 200
                <= started_ms + hold_ms + 5
            )
            # Each scheduled event is recorded before its frame's audio item.
            for pos, (kind, ev) in enumerate(log):
                if kind != "scheduled":
                    continue
                following = [
                    item
                    for item_kind, item in log[pos + 1 :]
                    if item_kind == "item" and isinstance(item, rtc.AudioFrame)
                ]
                assert following
            scheduled_at = [i for i, (k, _) in enumerate(log) if k == "scheduled"]
            audio_at = [
                i
                for i, (k, item) in enumerate(log)
                if k == "item" and isinstance(item, rtc.AudioFrame)
            ]
            assert len(audio_at) == 10
            assert all(s < a for s, a in zip(scheduled_at, audio_at))
            assert gen.stats["scheduled_frames"] == 10
            assert sum(1 for i in items if isinstance(i, rtc.AudioFrame)) == 10
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_default_mode_emits_no_scheduled_events() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        scheduled: list = []
        gen.on("playback_scheduled", scheduled.append)
        try:
            for frame in tone_frames(24000, 0.4):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            items = await consume_to_segment_end(gen.__aiter__())
            assert scheduled == []
            assert sum(1 for i in items if isinstance(i, rtc.AudioFrame)) == 10
            assert gen.stats["scheduled_frames"] == 0
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_idle_frames_emit_no_schedule() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake, publish_audio=False)
        scheduled: list = []
        gen.on("playback_scheduled", scheduled.append)
        agen = gen.__aiter__()
        try:
            for _ in range(3):
                item = await next_item(agen)
                assert isinstance(item, rtc.VideoFrame)
            assert scheduled == []
            for frame in tone_frames(24000, 0.4):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            await consume_to_segment_end(agen)
            assert len(scheduled) == 10
            assert [ev.frame_index for ev in scheduled] == list(range(10))
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_clear_accounting_unchanged_in_customer_mode() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake, publish_audio=False)
        log: list = []
        scheduled: list = []
        record_playback(gen, log, scheduled)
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
            assert len(scheduled) == 3

            at_clear = len(log)
            heard_ms = gen.clear()
            assert heard_ms == 120
            assert gen.stats["audio_frames_yielded"] == 3
            assert gen.stats["scheduled_frames"] == 3
            assert heard_ms == gen.stats["audio_frames_yielded"] * 40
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
            assert finished.playback_position == pytest.approx(0.12)
            assert finished.interrupted is True
            assert gen.stats["last_heard_ms"] == 120
            await wait_for_engine_interrupt(fake)

            for frame in tone_frames(24000, 0.2):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            await consume_to_segment_end(agen)
            finished_events = [ev for kind, ev in log if kind == "finished"]
            assert len(finished_events) == 2
            assert finished_events[1].playback_position == pytest.approx(0.2)
            assert finished_events[1].interrupted is False
            assert len(scheduled) == 8
            assert [ev.frame_index for ev in scheduled[3:]] == [0, 1, 2, 3, 4]
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_second_segment_schedule_restarts() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake, publish_audio=False)
        scheduled: list = []
        gen.on("playback_scheduled", scheduled.append)
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(24000, 0.4):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            await consume_to_segment_end(agen)
            first_segment = list(scheduled)
            await asyncio.sleep(0.02)
            for frame in tone_frames(24000, 0.2):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            await consume_to_segment_end(agen)
            second_segment = scheduled[len(first_segment) :]
            assert len(first_segment) == 10
            assert len(second_segment) == 5
            assert second_segment[0].segment_seq > first_segment[-1].segment_seq
            assert [ev.frame_index for ev in second_segment] == [0, 1, 2, 3, 4]
            assert second_segment[0].play_at_ms > first_segment[-1].play_at_ms
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_pipelined_segments_restart_schedule_before_first_end_consumed() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake, publish_audio=False)
        scheduled: list = []
        gen.on("playback_scheduled", scheduled.append)
        agen = gen.__aiter__()
        try:
            for frame in tone_frames(24000, 0.4):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            for frame in tone_frames(24000, 0.2):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            await consume_to_segment_end(agen)
            first_segment = list(scheduled)
            assert len(first_segment) == 10
            assert [ev.frame_index for ev in first_segment] == list(range(10))
            assert len({ev.segment_seq for ev in first_segment}) == 1
            await asyncio.sleep(0.02)
            await consume_to_segment_end(agen)
            second_segment = scheduled[len(first_segment) :]
            assert len(second_segment) == 5
            assert [ev.frame_index for ev in second_segment] == [0, 1, 2, 3, 4]
            assert len({ev.segment_seq for ev in second_segment}) == 1
            assert second_segment[0].segment_seq > first_segment[-1].segment_seq
            assert second_segment[0].play_at_ms > first_segment[-1].play_at_ms
            assert second_segment[0].play_at_ms - first_segment[-1].play_at_ms < 1000
            play_ats = [ev.play_at_ms for ev in scheduled]
            assert all(b >= a for a, b in zip(play_ats, play_ats[1:]))
        finally:
            await gen.aclose()

    asyncio.run(scenario())


class _FakePublication:
    async def wait_for_subscription(self) -> None:
        return None


def test_runner_publishes_no_audio_track_in_customer_mode(monkeypatch) -> None:
    audio_creates: list = []
    video_creates: list = []
    publishes: list = []

    def fake_create_audio(name, source):
        audio_creates.append((name, source))
        return ("audio-track", name)

    def fake_create_video(name, source):
        video_creates.append((name, source))
        return ("video-track", name)

    async def fake_publish(track, options):
        publishes.append((track, options))
        return _FakePublication()

    fake_rtc = types.ModuleType("fake_rtc")
    fake_rtc.__dict__.update(vars(rtc))
    fake_rtc.LocalAudioTrack = types.SimpleNamespace(create_audio_track=fake_create_audio)
    fake_rtc.LocalVideoTrack = types.SimpleNamespace(create_video_track=fake_create_video)
    monkeypatch.setattr(avatar_module, "rtc", fake_rtc)

    async def scenario() -> None:
        for publish_audio in (False, True):
            audio_creates.clear()
            video_creates.clear()
            publishes.clear()
            config = LingospeakAvatarConfig(
                avatar_package="unused",
                sender_identity=BOUND,
                publish_audio=publish_audio,
            )
            room = FakeRoom()
            room.local_participant.publish_track = fake_publish
            runner, receiver, gen = _make_runner(room, config, engine=FakeEngine())
            try:
                if not runner._room_connected_fut.done():
                    runner._room_connected_fut.set_result(None)
                await runner._publish_track()
                if publish_audio is False:
                    assert audio_creates == []
                    assert video_creates == [("avatar_video", runner._video_source)]
                    assert len(publishes) == 1
                    assert publishes[0][1].video_codec == rtc.VideoCodec.H264
                    # The declared encoding rate must be the rate the
                    # generator produces (config fps, 25 by default): a
                    # higher declared floor makes the native H264 encoder
                    # warn "Actual input framerate ... is different from
                    # framerate in setting ..." on every publish.
                    assert publishes[0][1].video_encoding.max_framerate == 25.0
                    assert runner._audio_publication is None
                else:
                    assert [name for name, _ in audio_creates] == ["avatar_audio"]
                    assert video_creates == [("avatar_video", runner._video_source)]
                    assert [track for track, _ in publishes] == [
                        ("audio-track", "avatar_audio"),
                        ("video-track", "avatar_video"),
                    ]
                    assert publishes[1][1].video_codec == rtc.VideoCodec.H264
            finally:
                await runner.aclose()
                await gen.aclose()

    asyncio.run(scenario())


class _NeverYieldingGenerator(LingospeakVideoGenerator):
    """Generator whose iteration never yields a frame."""

    def __aiter__(self):
        async def _never():
            await asyncio.Event().wait()
            yield  # pragma: no cover - unreachable by construction

        return _never()


def test_runner_start_publishes_tracks_before_first_frame(monkeypatch) -> None:
    fake_rtc = types.ModuleType("fake_rtc")
    fake_rtc.__dict__.update(vars(rtc))
    fake_rtc.LocalAudioTrack = types.SimpleNamespace(
        create_audio_track=lambda name, source: ("audio-track", name)
    )
    fake_rtc.LocalVideoTrack = types.SimpleNamespace(
        create_video_track=lambda name, source: ("video-track", name)
    )
    monkeypatch.setattr(avatar_module, "rtc", fake_rtc)

    async def scenario() -> None:
        published: list = []
        both_published = asyncio.Event()

        async def fake_publish(track, options=None):
            published.append(track)
            if len(published) == 2:
                both_published.set()
            return _FakePublication()

        room = FakeRoom()
        room.local_participant.publish_track = fake_publish
        config = LingospeakAvatarConfig(
            avatar_package="unused", sender_identity=BOUND
        )
        gen = _NeverYieldingGenerator(config, engine=FakeEngine())
        runner, receiver, _gen = _make_runner(room, config, generator=gen)
        try:
            await runner.start()
            # No frame was ever yielded, so only the eager publish at
            # start can have published both tracks.
            await asyncio.wait_for(both_published.wait(), timeout=5)
            assert runner._video_publication is not None
            # The forward loop's lazy publish is a no-op afterwards:
            # still exactly one audio and one video publication.
            await runner._publish_track()
            assert len(published) == 2
        finally:
            await runner.aclose()
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())


class _RecordingAVSync:
    def __init__(self) -> None:
        self.pushes: list = []

    async def push(self, frame) -> None:
        self.pushes.append(frame)

    async def aclose(self) -> None:
        return None


class _RecordingAudioRecv:
    def __init__(self) -> None:
        self.started = 0
        self.finished: list = []

    def notify_playback_started(self):
        self.started += 1
        return None

    def notify_playback_finished(self, playback_position=None, interrupted=None):
        self.finished.append((playback_position, interrupted))
        return None

    async def aclose(self) -> None:
        return None


class _LifecycleVideoGen:
    """Async iterable for `_forward_video` plus a `push_audio` sink for `_read_audio`.

    The segment end is gated on the first pushed audio frame, so the
    concurrent `_read_audio` loop provably sets playing state before the
    finished notify is evaluated.
    """

    def __init__(self, frames: list) -> None:
        self._frames = frames
        self.pushed: list = []
        self._pushed_event = asyncio.Event()

    async def push_audio(self, frame) -> None:
        self.pushed.append(frame)
        self._pushed_event.set()

    async def clear_buffer(self) -> None:
        return None

    def __aiter__(self):
        async def stream():
            for frame in self._frames:
                if isinstance(frame, AudioSegmentEnd):
                    await self._pushed_event.wait()
                yield frame

        return stream()


class _LifecycleAudioRecv(_RecordingAudioRecv):
    def __init__(self, frames: list) -> None:
        super().__init__()
        self._frames = frames

    def __aiter__(self):
        async def stream():
            for frame in self._frames:
                yield frame

        return stream()


class _PipelinedVideoGen:
    """Async iterable that yields only after `_read_audio` pushed every frame.

    The read loop consumes all received frames up front, so playing state
    set at receive time is reset by the first segment end long before the
    second segment ends. That is the pipelined producer case the segment
    end gate must survive on counted frames alone.
    """

    def __init__(self, frames: list, pushed_count: int) -> None:
        self._frames = frames
        self._pushed_count = pushed_count
        self.pushed: list = []
        self._ready = asyncio.Event()

    async def push_audio(self, frame) -> None:
        self.pushed.append(frame)
        if len(self.pushed) >= self._pushed_count:
            self._ready.set()

    async def clear_buffer(self) -> None:
        return None

    def __aiter__(self):
        async def stream():
            await self._ready.wait()
            for frame in self._frames:
                yield frame

        return stream()


async def _drive_forward_video(runner, frames: list) -> _RecordingAudioRecv:
    async def frame_stream():
        for frame in frames:
            yield frame

    av_sync = _RecordingAVSync()
    audio_recv = _RecordingAudioRecv()
    runner._video_gen = frame_stream()
    runner._av_sync = av_sync
    runner._audio_recv = audio_recv
    runner._video_publication = object()
    runner._audio_playing = True
    runner._playback_position = 0.0
    await runner._forward_video()
    runner._recorded_pushes = av_sync.pushes
    return audio_recv


def _audio_frame() -> rtc.AudioFrame:
    return rtc.AudioFrame(bytes(960 * 2), 24000, 1, 960)


def _video_frame() -> rtc.VideoFrame:
    return rtc.VideoFrame(16, 16, rtc.VideoBufferType.RGBA, bytes(16 * 16 * 4))


def test_receiver_frames_audio_at_engine_chunk_size() -> None:
    async def scenario() -> None:
        config = LingospeakAvatarConfig(
            avatar_package="unused",
            sender_identity=BOUND,
        )
        runner, receiver, gen = _make_runner(FakeRoom(), config, engine=FakeEngine())
        try:
            assert receiver._frame_size_ms == 40
        finally:
            await runner.aclose()
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())


def test_forward_video_drops_audio_but_counts_position() -> None:
    async def scenario_for(publish_audio: bool):
        config = LingospeakAvatarConfig(
            avatar_package="unused",
            sender_identity=BOUND,
            publish_audio=publish_audio,
        )
        runner, receiver, gen = _make_runner(FakeRoom(), config, engine=FakeEngine())
        try:
            audio1 = _audio_frame()
            video = _video_frame()
            audio2 = _audio_frame()
            recv = await _drive_forward_video(
                runner, [audio1, video, audio2, AudioSegmentEnd(interrupted=False)]
            )
            return recv, list(runner._recorded_pushes), [audio1, video, audio2]
        finally:
            await runner.aclose()
            await receiver.aclose()
            await gen.aclose()

    async def scenario() -> None:
        recv, pushes, frames = await scenario_for(False)
        assert pushes == [frames[1]]
        assert recv.started == 1
        assert len(recv.finished) == 1
        assert recv.finished[0][0] == pytest.approx(0.08)
        assert recv.finished[0][1] is False

        recv, pushes, frames = await scenario_for(True)
        # Video is held behind its audio and flushes at the segment end,
        # after the held audio tail. The presentation hold rechunks the
        # published audio, so assert the presented sample total and its
        # order, not the chunk layout or frame identity.
        audio_pushes = [p for p in pushes if isinstance(p, rtc.AudioFrame)]
        assert [p for p in pushes if isinstance(p, rtc.VideoFrame)] == [frames[1]]
        assert pushes[-1] is frames[1]
        assert b"".join(bytes(p.data) for p in audio_pushes) == (
            bytes(frames[0].data) + bytes(frames[2].data)
        )
        assert sum(p.duration for p in audio_pushes) == pytest.approx(0.08)
        assert recv.started == 1
        assert len(recv.finished) == 1
        assert recv.finished[0][0] == pytest.approx(0.08)
        assert recv.finished[0][1] is False

    asyncio.run(scenario())


def test_forward_video_customer_mode_interrupted_flag() -> None:
    async def scenario_for(publish_audio: bool):
        config = LingospeakAvatarConfig(
            avatar_package="unused",
            sender_identity=BOUND,
            publish_audio=publish_audio,
        )
        runner, receiver, gen = _make_runner(FakeRoom(), config, engine=FakeEngine())
        try:
            recv = await _drive_forward_video(
                runner, [_audio_frame(), AudioSegmentEnd(interrupted=True)]
            )
            return recv, list(runner._recorded_pushes)
        finally:
            await runner.aclose()
            await receiver.aclose()
            await gen.aclose()

    async def scenario() -> None:
        # Customer mode bypasses the presentation hold entirely: no
        # audio reaches the synchronizer, and the counted position is
        # the full yielded frame even though the end is interrupted.
        recv, pushes = await scenario_for(False)
        assert all(not isinstance(p, rtc.AudioFrame) for p in pushes)
        assert recv.started == 1
        assert len(recv.finished) == 1
        assert recv.finished[0][0] == pytest.approx(0.04)
        assert recv.finished[0][1] is True

        # Published mode has a zero presentation hold, so the full
        # frame was presented before the interrupted end, the presented
        # total and the counted position are 0.04 s, and the finished
        # notify still reports interrupted=False.
        recv, pushes = await scenario_for(True)
        audio_pushes = [p for p in pushes if isinstance(p, rtc.AudioFrame)]
        assert sum(p.duration for p in audio_pushes) == pytest.approx(0.04)
        assert len(recv.finished) == 1
        assert recv.finished[0][0] == pytest.approx(0.04)
        assert recv.finished[0][1] is False

    asyncio.run(scenario())


def test_read_audio_and_forward_video_lifecycle_without_preset_playing() -> None:
    async def scenario() -> None:
        config = LingospeakAvatarConfig(
            avatar_package="unused",
            sender_identity=BOUND,
            publish_audio=False,
        )
        runner, receiver, gen = _make_runner(FakeRoom(), config, engine=FakeEngine())
        try:
            recv_audio = _audio_frame()
            video = _video_frame()
            video_gen = _LifecycleVideoGen(
                [recv_audio, video, AudioSegmentEnd(interrupted=False)]
            )
            audio_recv = _LifecycleAudioRecv([recv_audio])
            av_sync = _RecordingAVSync()
            runner._video_gen = video_gen
            runner._audio_recv = audio_recv
            runner._av_sync = av_sync
            runner._video_publication = object()
            assert runner._audio_playing is False
            await asyncio.wait_for(
                asyncio.gather(runner._read_audio(), runner._forward_video()),
                timeout=5,
            )
            assert video_gen.pushed == [recv_audio]
            assert av_sync.pushes == [video]
            assert audio_recv.started == 1
            assert len(audio_recv.finished) == 1
            assert audio_recv.finished[0][0] == pytest.approx(0.04)
            assert audio_recv.finished[0][1] is False
            assert runner._audio_playing is False
        finally:
            await runner.aclose()
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())


def test_forward_video_pipelined_second_segment_finished_not_lost() -> None:
    async def scenario() -> None:
        config = LingospeakAvatarConfig(
            avatar_package="unused",
            sender_identity=BOUND,
            publish_audio=False,
        )
        runner, receiver, gen = _make_runner(FakeRoom(), config, engine=FakeEngine())
        try:
            video_gen = _PipelinedVideoGen(
                [
                    _audio_frame(),
                    AudioSegmentEnd(interrupted=False),
                    _audio_frame(),
                    AudioSegmentEnd(interrupted=True),
                ],
                pushed_count=2,
            )
            audio_recv = _LifecycleAudioRecv([_audio_frame(), _audio_frame()])
            runner._video_gen = video_gen
            runner._audio_recv = audio_recv
            runner._av_sync = _RecordingAVSync()
            runner._video_publication = object()
            assert runner._audio_playing is False
            await asyncio.wait_for(
                asyncio.gather(runner._read_audio(), runner._forward_video()),
                timeout=5,
            )
            assert len(audio_recv.finished) == 2
            assert audio_recv.finished[0][0] == pytest.approx(0.04)
            assert audio_recv.finished[0][1] is False
            assert audio_recv.finished[1][0] == pytest.approx(0.04)
            assert audio_recv.finished[1][1] is True
            assert audio_recv.started == 2
            assert runner._playback_position == 0.0
        finally:
            await runner.aclose()
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())


def test_forward_video_clear_after_pipelined_segment_notifies_interrupted() -> None:
    async def scenario() -> None:
        config = LingospeakAvatarConfig(
            avatar_package="unused",
            sender_identity=BOUND,
            publish_audio=False,
        )
        runner, receiver, gen = _make_runner(FakeRoom(), config, engine=FakeEngine())
        try:
            video_gen = _PipelinedVideoGen(
                [_audio_frame(), AudioSegmentEnd(interrupted=False), _audio_frame()],
                pushed_count=2,
            )
            audio_recv = _LifecycleAudioRecv([_audio_frame(), _audio_frame()])
            runner._video_gen = video_gen
            runner._audio_recv = audio_recv
            runner._av_sync = _RecordingAVSync()
            runner._video_publication = object()
            await asyncio.wait_for(
                asyncio.gather(runner._read_audio(), runner._forward_video()),
                timeout=5,
            )
            assert len(audio_recv.finished) == 1
            assert audio_recv.finished[0][1] is False
            runner._on_clear_buffer()
            for _ in range(200):
                if len(audio_recv.finished) >= 2:
                    break
                await asyncio.sleep(0.01)
            assert len(audio_recv.finished) == 2
            assert audio_recv.finished[1][0] == pytest.approx(0.04)
            assert audio_recv.finished[1][1] is True
        finally:
            await runner.aclose()
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())


def test_hosted_billing_refuses_customer_playback(monkeypatch) -> None:
    for name in (
        "LINGOSPEAK_HOSTED_BILLING",
        "LINGOSPEAK_HOSTED_LEASE_JSON",
        "LINGOSPEAK_BILLING_SERVICE_URL",
        "LINGOSPEAK_SERVICE_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    lease = HostedLease.from_dict(
        {
            "lease_id": "lease-test-1",
            "epoch": 1,
            "fence": 1,
            "room": "room-test",
            "session_id": "session-test",
            "worker_id": "worker-test",
            "dispatch_job_id": "job-test",
            "rate_revision": 1,
            "expires_at_unix_ms": 4102444800000,
            "stop_after_ms": 60000,
        }
    )

    def assert_refused(config, **gen_overrides) -> None:
        with pytest.raises(RuntimeError, match="customer playback") as excinfo:
            config.validate_hosted_start()
        assert "hosted billing" in str(excinfo.value)
        with pytest.raises(RuntimeError, match="customer playback"):
            make_generator(FakeEngine(), publish_audio=False, **gen_overrides)
        with pytest.raises(RuntimeError, match="customer playback"):
            _make_runner(FakeRoom(), config, engine=FakeEngine())

    # Config flag case.
    assert_refused(
        LingospeakAvatarConfig(
            avatar_package="unused",
            sender_identity=BOUND,
            publish_audio=False,
            hosted_billing=True,
        ),
        hosted_billing=True,
    )
    # Env case: LINGOSPEAK_HOSTED_BILLING=on with the flag off.
    monkeypatch.setenv("LINGOSPEAK_HOSTED_BILLING", "on")
    assert_refused(
        LingospeakAvatarConfig(
            avatar_package="unused",
            sender_identity=BOUND,
            publish_audio=False,
        )
    )
    monkeypatch.delenv("LINGOSPEAK_HOSTED_BILLING")
    # Lease-present case: refusal precedes lease and reporter checks.
    assert_refused(
        LingospeakAvatarConfig(
            avatar_package="unused",
            sender_identity=BOUND,
            publish_audio=False,
            hosted_lease=lease,
        ),
        hosted_lease=lease,
    )
    # Injected metering case: an enabled metering session is hosted billing
    # even with the config flag and env off.
    async def injected() -> None:
        session = MeteringSession(LeaseGuard(None, enabled=True), NullReporter())
        try:
            with pytest.raises(RuntimeError, match="customer playback"):
                LingospeakVideoGenerator(
                    LingospeakAvatarConfig(
                        avatar_package="unused", publish_audio=False
                    ),
                    engine=FakeEngine(),
                    metering=session,
                )
        finally:
            await session.aclose()
        counterpart_session = MeteringSession(
            LeaseGuard(None, enabled=True), NullReporter()
        )
        gen = LingospeakVideoGenerator(
            LingospeakAvatarConfig(avatar_package="unused", publish_audio=True),
            engine=FakeEngine(),
            metering=counterpart_session,
        )
        await gen.aclose()

    asyncio.run(injected())

    counterpart = LingospeakAvatarConfig(
        avatar_package="unused",
        sender_identity=BOUND,
        publish_audio=True,
        hosted_billing=True,
    )
    with pytest.raises(RuntimeError) as excinfo:
        counterpart.validate_hosted_start()
    assert "customer playback" not in str(excinfo.value)
    with pytest.raises(RuntimeError) as excinfo:
        make_generator(FakeEngine(), publish_audio=True, hosted_billing=True)
    assert "customer playback" not in str(excinfo.value)


class _StartFakeRoom(FakeRoom):
    async def connect(self, url, token) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False


class _StartFakeRunner:
    def __init__(self) -> None:
        self.started = False
        self.closed = False

    async def start(self) -> None:
        self.started = True

    async def aclose(self) -> None:
        self.closed = True


def _fake_make_runner(
    room, config, *, engine=None, generator=None, on_engine_fatal=None, schedule_rpc=True
):
    gen = (
        generator
        if generator is not None
        else LingospeakVideoGenerator(config, engine=FakeEngine())
    )
    return _StartFakeRunner(), types.SimpleNamespace(), gen


class _StartFakeAgentSession:
    user_state = "listening"
    agent_state = "initializing"

    def on(self, event, callback):
        return lambda: None

    def off(self, event, callback) -> None:
        return None


def test_session_and_worker_forward_scheduled_events(monkeypatch) -> None:
    monkeypatch.setattr(rtc, "Room", _StartFakeRoom)
    monkeypatch.setattr(avatar_module, "_make_runner", _fake_make_runner)
    # Generator creation now runs in a thread during start(); give it a
    # fake engine instead of the real helper subprocess.
    monkeypatch.setattr(
        LingospeakAvatarConfig, "create_engine", lambda self: FakeEngine()
    )
    event = PlaybackScheduledEvent(
        play_at_ms=1790000000120,
        segment_seq=3,
        frame_index=7,
        sample_rate=24000,
        samples_per_frame=960,
    )

    async def scenario() -> None:
        session = LingospeakAvatarSession(
            LingospeakAvatarConfig(
                avatar_package="unused",
                url="wss://127.0.0.1:7880",
                token="worker-token",
                publish_audio=False,
            )
        )
        session_received: list = []
        session.on("playback_scheduled", session_received.append)
        agent_room = types.SimpleNamespace(
            local_participant=types.SimpleNamespace(identity=BOUND),
            isconnected=lambda: False,
            on=lambda *args: None,
            off=lambda *args: None,
        )
        try:
            await session.start(_StartFakeAgentSession(), agent_room)
            assert session._runner.started is True
            assert session._generator is not None
            session._generator.emit("playback_scheduled", event)
            assert session_received == [event]
            assert session_received[0] is event
        finally:
            await session.aclose()

        worker = AvatarWorker(
            LingospeakAvatarConfig(
                avatar_package="unused",
                sender_identity=BOUND,
                publish_audio=False,
            )
        )
        worker_received: list = []
        worker.on("playback_scheduled", worker_received.append)
        try:
            await worker.start(url="wss://127.0.0.1:7880", token="worker-token")
            assert worker._runner.started is True
            assert worker._generator is not None
            worker._generator.emit("playback_scheduled", event)
            assert worker_received == [event]
            assert worker_received[0] is event
        finally:
            await worker.aclose()

    asyncio.run(scenario())


def test_bad_lead_rejected_before_connect_in_both_start_paths(monkeypatch) -> None:
    created: list = []

    class _TrackingRoom(_StartFakeRoom):
        def __init__(self) -> None:
            super().__init__()
            self.connect_calls = 0
            created.append(self)

        async def connect(self, url, token) -> None:
            self.connect_calls += 1
            await super().connect(url, token)

    make_runner_calls: list = []

    def _tracking_make_runner(room, config, *, engine=None, generator=None, on_engine_fatal=None):
        make_runner_calls.append(room)
        return _fake_make_runner(
            room, config, engine=engine, generator=generator, on_engine_fatal=on_engine_fatal
        )

    monkeypatch.setattr(rtc, "Room", _TrackingRoom)
    monkeypatch.setattr(avatar_module, "_make_runner", _tracking_make_runner)

    async def scenario() -> None:
        created.clear()
        make_runner_calls.clear()
        session = LingospeakAvatarSession(
            LingospeakAvatarConfig(
                avatar_package="unused",
                url="wss://127.0.0.1:7880",
                token="worker-token",
                publish_audio=False,
                play_at_lead_ms=5001,
            )
        )
        agent_room = types.SimpleNamespace(
            local_participant=types.SimpleNamespace(identity=BOUND),
            isconnected=lambda: False,
            on=lambda *args: None,
            off=lambda *args: None,
        )
        try:
            with pytest.raises(ValueError, match="play_at_lead_ms"):
                await session.start(_StartFakeAgentSession(), agent_room)
            assert make_runner_calls == []
            assert all(room.connect_calls == 0 for room in created)
        finally:
            await session.aclose()

        created.clear()
        make_runner_calls.clear()
        worker = AvatarWorker(
            LingospeakAvatarConfig(
                avatar_package="unused",
                sender_identity=BOUND,
                publish_audio=False,
                play_at_lead_ms=5001,
            )
        )
        try:
            with pytest.raises(ValueError, match="play_at_lead_ms"):
                await worker.start(url="wss://127.0.0.1:7880", token="worker-token")
            assert make_runner_calls == []
            assert all(room.connect_calls == 0 for room in created)
        finally:
            await worker.aclose()

    asyncio.run(scenario())


class _WorkerSenderRoom(FakeRoom):
    """Worker-side fake room whose local participant records outgoing RPCs.

    The worker room's local participant is the avatar, not the bound
    sender, so its identity is AVATAR while it records sends addressed
    to BOUND.
    """

    def __init__(self) -> None:
        super().__init__()
        self.local_participant = FakeSenderParticipant()
        self.local_participant.identity = AVATAR


def _scheduled_payload(
    segment_seq=3,
    frame_index=7,
    play_at_ms=1790000000120,
    sample_rate=24000,
    samples_per_frame=960,
) -> str:
    return json.dumps(
        {
            "segment_seq": segment_seq,
            "frame_index": frame_index,
            "play_at_ms": play_at_ms,
            "sample_rate": sample_rate,
            "samples_per_frame": samples_per_frame,
        }
    )


def _sender_output():
    room = FakeRoom(connected=False)
    session = LingospeakAvatarSession(LingospeakAvatarConfig(avatar_package="unused"))
    output = session.create_audio_output(room)
    return session, output


def test_make_runner_sends_schedule_rpc_to_bound_sender_only_in_customer_mode() -> None:
    event = PlaybackScheduledEvent(
        play_at_ms=1790000000120,
        segment_seq=3,
        frame_index=7,
        sample_rate=24000,
        samples_per_frame=960,
    )

    async def scenario_for(publish_audio: bool):
        config = LingospeakAvatarConfig(
            avatar_package="unused",
            sender_identity=BOUND,
            publish_audio=publish_audio,
        )
        room = _WorkerSenderRoom()
        runner, receiver, gen = _make_runner(room, config, engine=FakeEngine())
        try:
            gen.emit("playback_scheduled", event)
            if publish_audio is False:
                await settle(lambda: bool(room.local_participant.calls))
            else:
                await asyncio.sleep(0.05)
            return list(room.local_participant.calls)
        finally:
            await runner.aclose()
            await receiver.aclose()
            await gen.aclose()

    async def scenario() -> None:
        calls = await scenario_for(False)
        assert len(calls) == 1
        destination, method, payload = calls[0]
        assert destination == BOUND
        assert method == "lingospeak.playback_scheduled"
        assert json.loads(payload) == {
            "segment_seq": 3,
            "frame_index": 7,
            "play_at_ms": 1790000000120,
            "sample_rate": 24000,
            "samples_per_frame": 960,
        }
        assert await scenario_for(True) == []

    asyncio.run(scenario())


def test_schedule_rpc_failure_is_dropped_not_raised(caplog) -> None:
    async def scenario() -> None:
        config = LingospeakAvatarConfig(
            avatar_package="unused",
            sender_identity=BOUND,
            publish_audio=False,
        )
        room = _WorkerSenderRoom()
        room.local_participant.fail_next = 1
        runner, receiver, gen = _make_runner(room, config, engine=FakeEngine())
        try:
            with caplog.at_level(logging.DEBUG, logger="livekit.plugins.lingospeak"):
                gen.emit(
                    "playback_scheduled",
                    PlaybackScheduledEvent(1790000000120, 3, 7, 24000, 960),
                )
                await settle(lambda: len(room.local_participant.calls) == 1)
                await asyncio.sleep(0.02)
            assert len(room.local_participant.calls) == 1
            assert any(
                record.levelno == logging.DEBUG
                and "playback_scheduled" in record.getMessage()
                for record in caplog.records
            )
        finally:
            await runner.aclose()
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())


def test_sender_accepts_valid_schedule_from_avatar_only() -> None:
    async def scenario() -> None:
        session, output = _sender_output()
        received: list = []
        output.on_play_at = received.append
        data = types.SimpleNamespace(
            caller_identity=AVATAR, payload=_scheduled_payload()
        )
        assert output._handle_playback_scheduled(data) == "ok"
        assert received == [PlaybackScheduledEvent(1790000000120, 3, 7, 24000, 960)]

        other = types.SimpleNamespace(
            caller_identity=OTHER, payload=_scheduled_payload()
        )
        assert output._handle_playback_scheduled(other) == "reject"
        assert received == [PlaybackScheduledEvent(1790000000120, 3, 7, 24000, 960)]

        follow_up = types.SimpleNamespace(
            caller_identity=AVATAR,
            payload=_scheduled_payload(frame_index=8, play_at_ms=1790000000160),
        )
        assert output._handle_playback_scheduled(follow_up) == "ok"
        assert received == [
            PlaybackScheduledEvent(1790000000120, 3, 7, 24000, 960),
            PlaybackScheduledEvent(1790000000160, 3, 8, 24000, 960),
        ]

        room = FakeRoom()
        connected_session = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused")
        )
        connected_output = connected_session.create_audio_output(room)
        try:
            await asyncio.sleep(0.02)
            assert RPC_PLAYBACK_SCHEDULED in room.local_participant.rpc_handlers
        finally:
            task = getattr(connected_output, "_start_atask", None)
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    asyncio.run(scenario())


def test_sender_rejects_malformed_schedule_payloads() -> None:
    async def scenario() -> None:
        session, output = _sender_output()
        received: list = []
        output.on_play_at = received.append
        valid = {
            "segment_seq": 3,
            "frame_index": 7,
            "play_at_ms": 1790000000120,
            "sample_rate": 24000,
            "samples_per_frame": 960,
        }

        def variant(**changes) -> str:
            payload = dict(valid)
            payload.update(changes)
            return json.dumps(payload)

        missing = dict(valid)
        del missing["play_at_ms"]
        cases = [
            "not json",
            json.dumps([1, 2]),
            json.dumps(7),
            json.dumps(missing),
            variant(play_at_ms=True),
            variant(play_at_ms=1.5),
            variant(play_at_ms=-1),
            variant(sample_rate=999),
            variant(sample_rate=384001),
            variant(sample_rate="24000"),
            variant(samples_per_frame=0),
            variant(samples_per_frame=24001),
            variant(segment_seq=-1),
            variant(frame_index=-1),
            variant(frame_index=1.5),
            variant(extra_key=1),
            variant(segment_seq=2**63),
            variant(frame_index=2**63),
            variant(play_at_ms=2**53),
            "x" * 5000,
            _scheduled_payload() + " " * 5000,
            "é" * 3000,
            '"\ud800"',
        ]
        for payload in cases:
            data = types.SimpleNamespace(caller_identity=AVATAR, payload=payload)
            assert output._handle_playback_scheduled(data) == "reject", payload[:80]
        assert received == []

        valid_data = types.SimpleNamespace(
            caller_identity=AVATAR, payload=_scheduled_payload()
        )
        assert output._handle_playback_scheduled(valid_data) == "ok"
        assert received == [PlaybackScheduledEvent(1790000000120, 3, 7, 24000, 960)]

    asyncio.run(scenario())


def test_sender_rejects_out_of_order_schedule() -> None:
    async def scenario() -> None:
        session, output = _sender_output()
        received: list = []
        output.on_play_at = received.append

        def handle(segment_seq, frame_index, play_at_ms):
            return output._handle_playback_scheduled(
                types.SimpleNamespace(
                    caller_identity=AVATAR,
                    payload=_scheduled_payload(
                        segment_seq=segment_seq,
                        frame_index=frame_index,
                        play_at_ms=play_at_ms,
                    ),
                )
            )

        assert handle(3, 7, 1000) == "ok"
        assert handle(3, 7, 1040) == "reject"
        assert handle(3, 6, 1080) == "reject"
        assert handle(3, 8, 999) == "reject"
        assert handle(2, 0, 2000) == "reject"
        assert handle(4, 0, 2000) == "ok"
        assert received == [
            PlaybackScheduledEvent(1000, 3, 7, 24000, 960),
            PlaybackScheduledEvent(2000, 4, 0, 24000, 960),
        ]

    asyncio.run(scenario())


def test_sender_callback_exception_still_consumes(caplog) -> None:
    async def scenario() -> None:
        session, output = _sender_output()
        received: list = []
        calls = {"count": 0}

        def collector(event) -> None:
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("sink unavailable")
            received.append(event)

        output.on_play_at = collector
        with caplog.at_level(logging.WARNING, logger="livekit.plugins.lingospeak"):
            first = types.SimpleNamespace(
                caller_identity=AVATAR, payload=_scheduled_payload(play_at_ms=1000)
            )
            assert output._handle_playback_scheduled(first) == "ok"
        assert any(record.levelno >= logging.WARNING for record in caplog.records)
        second = types.SimpleNamespace(
            caller_identity=AVATAR,
            payload=_scheduled_payload(frame_index=8, play_at_ms=1040),
        )
        assert output._handle_playback_scheduled(second) == "ok"
        assert received == [PlaybackScheduledEvent(1040, 3, 8, 24000, 960)]

    asyncio.run(scenario())


def test_session_sender_mode_forwards_scheduled_events() -> None:
    async def scenario() -> None:
        agent_session = FakeAgentSession()
        sender_room = FakeSenderRoom()
        output_room = FakeRoom()
        avatar = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused")
        )
        output = avatar.create_audio_output(output_room)
        avatar.attach_to_agent_session(agent_session, sender_room)
        received: list = []
        avatar.on("playback_scheduled", received.append)
        event = PlaybackScheduledEvent(1790000000120, 3, 7, 24000, 960)
        try:
            await asyncio.sleep(0.02)
            handler = output_room.local_participant.rpc_handlers[
                RPC_PLAYBACK_SCHEDULED
            ]
            data = types.SimpleNamespace(
                caller_identity=AVATAR, payload=_scheduled_payload()
            )
            assert handler(data) == "ok"
            assert received == [event]

            avatar.detach_from_agent_session()
            assert output.on_play_at is None
            follow_up = types.SimpleNamespace(
                caller_identity=AVATAR,
                payload=_scheduled_payload(frame_index=8, play_at_ms=1790000000160),
            )
            assert handler(follow_up) == "reject"
            await asyncio.sleep(0.05)
            assert received == [event]
        finally:
            task = getattr(output, "_start_atask", None)
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    asyncio.run(scenario())


def test_schedule_dispatcher_routes_by_caller_identity() -> None:
    async def scenario() -> None:
        room = FakeRoom()
        session = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused")
        )
        output = session.create_audio_output(room)
        received: list = []
        output.on_play_at = received.append
        event = PlaybackScheduledEvent(1790000000120, 3, 7, 24000, 960)
        try:
            await asyncio.sleep(0.02)
            handler = room.local_participant.rpc_handlers[RPC_PLAYBACK_SCHEDULED]
            valid = types.SimpleNamespace(
                caller_identity=AVATAR, payload=_scheduled_payload()
            )
            assert handler(valid) == "ok"
            assert received == [event]

            other = types.SimpleNamespace(
                caller_identity=OTHER,
                payload=_scheduled_payload(frame_index=8, play_at_ms=1790000000160),
            )
            assert handler(other) == "reject"
            assert received == [event]

            same_from_avatar = types.SimpleNamespace(
                caller_identity=AVATAR,
                payload=_scheduled_payload(frame_index=8, play_at_ms=1790000000160),
            )
            assert handler(same_from_avatar) == "ok"
            assert received == [
                event,
                PlaybackScheduledEvent(1790000000160, 3, 8, 24000, 960),
            ]
        finally:
            task = getattr(output, "_start_atask", None)
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    asyncio.run(scenario())


def test_replacing_sender_output_clears_previous_output() -> None:
    async def scenario() -> None:
        avatar = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused")
        )
        received: list = []
        avatar.on("playback_scheduled", received.append)
        first = avatar.create_audio_output(FakeRoom(connected=False))
        second = avatar.create_audio_output(FakeRoom(connected=False))
        assert first.on_play_at is None

        event = PlaybackScheduledEvent(1790000000120, 3, 7, 24000, 960)
        data = types.SimpleNamespace(
            caller_identity=AVATAR, payload=_scheduled_payload()
        )
        assert first._handle_playback_scheduled(data) == "reject"
        assert first._last_schedule_segment_seq is None
        assert received == []

        assert second._handle_playback_scheduled(data) == "ok"
        assert received == [event]

        avatar.detach_from_agent_session()
        assert second.on_play_at is None
        assert first.on_play_at is None

    asyncio.run(scenario())


def test_blocked_schedule_sends_leave_no_tasks_after_acluse(caplog) -> None:
    class _BlockingParticipant(FakeSenderParticipant):
        def __init__(self) -> None:
            super().__init__()
            self.identity = AVATAR
            self.release = asyncio.Event()
            self.timeouts: list = []

        async def perform_rpc(
            self, *, destination_identity, method, payload, response_timeout=None
        ):
            self.calls.append((destination_identity, method, payload))
            self.timeouts.append(response_timeout)
            await self.release.wait()
            return "ok"

    class _BlockingRoom(FakeRoom):
        def __init__(self) -> None:
            super().__init__()
            self.local_participant = _BlockingParticipant()

    async def scenario() -> None:
        config = LingospeakAvatarConfig(
            avatar_package="unused",
            sender_identity=BOUND,
            publish_audio=False,
        )
        room = _BlockingRoom()
        runner, receiver, gen = _make_runner(room, config, engine=FakeEngine())
        try:
            with caplog.at_level(
                logging.DEBUG, logger="livekit.plugins.lingospeak"
            ):
                for index in range(70):
                    gen.emit(
                        "playback_scheduled",
                        PlaybackScheduledEvent(
                            1000 + index * 40, 3, index, 24000, 960
                        ),
                    )
                await asyncio.sleep(0.05)
            assert len(room.local_participant.calls) == 1
            assert room.local_participant.timeouts == [5.0]
            assert any(
                "queue full" in record.getMessage() for record in caplog.records
            )

            await runner.aclose()
            await gen.aclose()
            await asyncio.sleep(0.05)
            pending = [
                task
                for task in asyncio.all_tasks()
                if task.get_coro() is not None
                and "_drain" in task.get_coro().__qualname__
            ]
            assert pending == []

            gen.emit(
                "playback_scheduled",
                PlaybackScheduledEvent(9999, 3, 99, 24000, 960),
            )
            await asyncio.sleep(0.02)
            assert len(room.local_participant.calls) == 1
        finally:
            room.local_participant.release.set()
            try:
                await runner.aclose()
            except Exception:
                pass
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())


def test_schedule_rpc_round_trip_fake_room() -> None:
    class _RoundTripParticipant:
        def __init__(self, output) -> None:
            self.identity = AVATAR
            self.rpc_handlers: dict = {}
            self._rpc_handlers = self.rpc_handlers
            self.calls: list = []
            self._output = output

        def register_rpc_method(self, method, handler) -> None:
            self.rpc_handlers[method] = handler

        def unregister_rpc_method(self, method, handler) -> None:
            self.rpc_handlers.pop(method, None)

        async def perform_rpc(
            self, *, destination_identity, method, payload, response_timeout=None
        ):
            self.calls.append((destination_identity, method, payload))
            assert destination_identity == BOUND
            assert method == RPC_PLAYBACK_SCHEDULED
            return self._output._handle_playback_scheduled(
                types.SimpleNamespace(caller_identity=AVATAR, payload=payload)
            )

    async def scenario() -> None:
        session, output = _sender_output()
        received: list = []
        output.on_play_at = received.append

        config = LingospeakAvatarConfig(
            avatar_package="unused",
            sender_identity=BOUND,
            publish_audio=False,
        )
        worker_room = FakeRoom()
        worker_room.local_participant = _RoundTripParticipant(output)
        runner, receiver, gen = _make_runner(
            worker_room, config, engine=FakeEngine()
        )
        generated: list = []
        gen.on("playback_scheduled", generated.append)
        try:
            for frame in tone_frames(24000, 0.4):
                await gen.push_audio(frame)
            await gen.push_audio(AudioSegmentEnd(interrupted=False))
            await consume_to_segment_end(gen.__aiter__())
            await settle(lambda: len(received) == 10)
            assert generated == received
            assert len(received) == 10
            assert gen.stats["scheduled_frames"] == 10
        finally:
            await runner.aclose()
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())


def test_cleared_output_not_reregistered_on_late_connect() -> None:
    async def scenario() -> None:
        avatar = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused")
        )
        received: list = []
        avatar.on("playback_scheduled", received.append)
        late_room = FakeRoom(connected=False)
        first = avatar.create_audio_output(late_room)
        live_room = FakeRoom()
        second = avatar.create_audio_output(live_room)
        try:
            await asyncio.sleep(0.02)
            if not first._room_connected_fut.done():
                first._room_connected_fut.set_result(None)
            await asyncio.sleep(0.05)

            handlers = type(second)._playback_scheduled_handlers
            assert handlers.get((live_room, AVATAR)) == second._handle_playback_scheduled
            assert first._last_schedule_segment_seq is None

            handler = live_room.local_participant.rpc_handlers[
                RPC_PLAYBACK_SCHEDULED
            ]
            data = types.SimpleNamespace(
                caller_identity=AVATAR, payload=_scheduled_payload()
            )
            assert handler(data) == "ok"
            assert received == [
                PlaybackScheduledEvent(1790000000120, 3, 7, 24000, 960)
            ]
        finally:
            for output in (first, second):
                task = getattr(output, "_start_atask", None)
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

    asyncio.run(scenario())


def test_oversized_schedule_values_do_not_wedge_sender() -> None:
    async def scenario() -> None:
        session, output = _sender_output()
        received: list = []
        output.on_play_at = received.append

        def handle(segment_seq, frame_index, play_at_ms):
            return output._handle_playback_scheduled(
                types.SimpleNamespace(
                    caller_identity=AVATAR,
                    payload=_scheduled_payload(
                        segment_seq=segment_seq,
                        frame_index=frame_index,
                        play_at_ms=play_at_ms,
                    ),
                )
            )

        assert handle(3, 7, 1000) == "ok"
        assert handle(10**40, 8, 1040) == "reject"
        assert handle(2**63, 8, 1040) == "reject"
        assert handle(3, 8, 2**53) == "reject"
        assert handle(3, 8, 1040) == "ok"
        assert received == [
            PlaybackScheduledEvent(1000, 3, 7, 24000, 960),
            PlaybackScheduledEvent(1040, 3, 8, 24000, 960),
        ]

    asyncio.run(scenario())


def test_sender_callback_cancelled_error_still_consumes(caplog) -> None:
    async def scenario() -> None:
        session, output = _sender_output()
        received: list = []
        calls = {"count": 0}

        def collector(event) -> None:
            calls["count"] += 1
            if calls["count"] == 1:
                raise asyncio.CancelledError
            received.append(event)

        output.on_play_at = collector
        with caplog.at_level(logging.WARNING, logger="livekit.plugins.lingospeak"):
            first = types.SimpleNamespace(
                caller_identity=AVATAR, payload=_scheduled_payload(play_at_ms=1000)
            )
            assert output._handle_playback_scheduled(first) == "ok"
        assert any(record.levelno >= logging.WARNING for record in caplog.records)
        second = types.SimpleNamespace(
            caller_identity=AVATAR,
            payload=_scheduled_payload(frame_index=8, play_at_ms=1040),
        )
        assert output._handle_playback_scheduled(second) == "ok"
        assert received == [PlaybackScheduledEvent(1040, 3, 8, 24000, 960)]

    asyncio.run(scenario())


def test_interrupted_finish_seals_segment_against_late_schedule() -> None:
    async def scenario() -> None:
        session, output = _sender_output()
        received: list = []
        output.on_play_at = received.append

        def schedule(segment_seq, frame_index, play_at_ms):
            return output._handle_playback_scheduled(
                types.SimpleNamespace(
                    caller_identity=AVATAR,
                    payload=_scheduled_payload(
                        segment_seq=segment_seq,
                        frame_index=frame_index,
                        play_at_ms=play_at_ms,
                    ),
                )
            )

        def finish(interrupted):
            return output._handle_playback_finished(
                types.SimpleNamespace(
                    caller_identity=AVATAR,
                    payload=json.dumps(
                        {"playback_position": 0.28, "interrupted": interrupted}
                    ),
                )
            )

        assert schedule(3, 7, 1000) == "ok"
        assert finish(False) == "ok"
        # A normal finish does not seal: the scheduled tail still plays.
        assert schedule(3, 8, 1040) == "ok"
        assert finish(True) == "ok"
        # A schedule for the interrupted segment arriving after the
        # finished event is rejected without advancing state.
        assert schedule(3, 9, 1080) == "reject"
        assert schedule(4, 0, 1120) == "ok"
        assert received == [
            PlaybackScheduledEvent(1000, 3, 7, 24000, 960),
            PlaybackScheduledEvent(1040, 3, 8, 24000, 960),
            PlaybackScheduledEvent(1120, 4, 0, 24000, 960),
        ]

    asyncio.run(scenario())


class _BlockingLoopbackParticipant(FakeSenderParticipant):
    """Records RPCs, blocks every send until released, then loops back."""

    def __init__(self, output) -> None:
        super().__init__()
        self.identity = AVATAR
        self.release = asyncio.Event()
        self.output = output

    async def perform_rpc(
        self, *, destination_identity, method, payload, response_timeout=None
    ):
        self.calls.append((destination_identity, method, payload))
        await self.release.wait()
        if method == RPC_PLAYBACK_SCHEDULED:
            return self.output._handle_playback_scheduled(
                types.SimpleNamespace(caller_identity=AVATAR, payload=payload)
            )
        if method == avatar_module.RPC_PLAYBACK_FINISHED:
            return self.output._handle_playback_finished(
                types.SimpleNamespace(caller_identity=AVATAR, payload=payload)
            )
        return "ok"


async def _drive_blocked_drain(schedules_before, notify_position, schedules_after):
    session, output = _sender_output()
    order: list = []
    output.on_play_at = lambda ev: order.append(
        ("scheduled", ev.segment_seq, ev.frame_index)
    )

    def _finished(playback_position=None, interrupted=None) -> None:
        order.append(("finished", interrupted))

    output.on_playback_finished = _finished
    participant = _BlockingLoopbackParticipant(output)
    room = FakeRoom()
    room.local_participant = participant
    config = LingospeakAvatarConfig(
        avatar_package="unused",
        sender_identity=BOUND,
        publish_audio=False,
    )
    runner, receiver, gen = _make_runner(room, config, engine=FakeEngine())
    receiver._remote_participant = types.SimpleNamespace(identity=BOUND)
    send_task = asyncio.create_task(receiver._send_task())
    try:
        for event in schedules_before:
            gen.emit("playback_scheduled", event)
        await asyncio.sleep(0.05)
        receiver.notify_playback_finished(
            playback_position=notify_position, interrupted=True
        )
        await asyncio.sleep(0.05)
        for event in schedules_after:
            gen.emit("playback_scheduled", event)
        await asyncio.sleep(0.02)
        participant.release.set()
        await settle(
            lambda: len(participant.calls)
            >= len(schedules_before) + 1 + len(schedules_after)
        )
        await asyncio.sleep(0.05)
        return order, list(participant.calls)
    finally:
        participant.release.set()
        send_task.cancel()
        try:
            await send_task
        except asyncio.CancelledError:
            pass
        await runner.aclose()
        await receiver.aclose()
        await gen.aclose()


def _call_summary(calls) -> list:
    summary = []
    for _destination, method, payload in calls:
        data = json.loads(payload)
        if method == RPC_PLAYBACK_SCHEDULED:
            summary.append(("scheduled", data["segment_seq"], data["frame_index"]))
        else:
            summary.append(("finished", data["interrupted"]))
    return summary


def test_finished_notify_serialized_behind_queued_schedules() -> None:
    async def scenario() -> None:
        order, calls = await _drive_blocked_drain(
            [
                PlaybackScheduledEvent(1000, 3, 0, 24000, 960),
                PlaybackScheduledEvent(1040, 3, 1, 24000, 960),
                PlaybackScheduledEvent(1080, 3, 2, 24000, 960),
            ],
            0.12,
            [PlaybackScheduledEvent(1120, 4, 0, 24000, 960)],
        )
        assert [destination for destination, _method, _payload in calls] == [
            BOUND
        ] * 5
        expected = [
            ("scheduled", 3, 0),
            ("scheduled", 3, 1),
            ("scheduled", 3, 2),
            ("finished", True),
            ("scheduled", 4, 0),
        ]
        assert _call_summary(calls) == expected
        assert order == expected

    asyncio.run(scenario())


def test_interrupted_segment_schedules_precede_finished_when_drain_blocked() -> None:
    async def scenario() -> None:
        order, calls = await _drive_blocked_drain(
            [
                PlaybackScheduledEvent(2000, 4, 0, 24000, 960),
                PlaybackScheduledEvent(2040, 4, 1, 24000, 960),
                PlaybackScheduledEvent(2080, 4, 2, 24000, 960),
            ],
            0.12,
            [],
        )
        expected = [
            ("scheduled", 4, 0),
            ("scheduled", 4, 1),
            ("scheduled", 4, 2),
            ("finished", True),
        ]
        assert _call_summary(calls) == expected
        assert order == expected

    asyncio.run(scenario())


def test_schedule_dispatcher_routes_by_room_and_identity() -> None:
    async def scenario() -> None:
        room_a = FakeRoom()
        room_b = FakeRoom()
        session_a = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused")
        )
        session_b = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused")
        )
        output_a = session_a.create_audio_output(room_a)
        output_b = session_b.create_audio_output(room_b)
        received_a: list = []
        received_b: list = []
        output_a.on_play_at = received_a.append
        output_b.on_play_at = received_b.append
        try:
            await asyncio.sleep(0.02)
            handler_a = room_a.local_participant.rpc_handlers[RPC_PLAYBACK_SCHEDULED]
            handler_b = room_b.local_participant.rpc_handlers[RPC_PLAYBACK_SCHEDULED]
            first = types.SimpleNamespace(
                caller_identity=AVATAR, payload=_scheduled_payload()
            )
            assert handler_a(first) == "ok"
            assert received_a == [
                PlaybackScheduledEvent(1790000000120, 3, 7, 24000, 960)
            ]
            assert received_b == []
            second = types.SimpleNamespace(
                caller_identity=AVATAR,
                payload=_scheduled_payload(frame_index=8, play_at_ms=1790000000160),
            )
            assert handler_b(second) == "ok"
            assert received_b == [
                PlaybackScheduledEvent(1790000000160, 3, 8, 24000, 960)
            ]
            assert received_a == [
                PlaybackScheduledEvent(1790000000120, 3, 7, 24000, 960)
            ]
        finally:
            for output in (output_a, output_b):
                task = getattr(output, "_start_atask", None)
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

    asyncio.run(scenario())


def test_schedule_registries_pruned_after_teardown() -> None:
    async def scenario() -> None:
        outputs = []
        try:
            room = FakeRoom()
            session = LingospeakAvatarSession(
                LingospeakAvatarConfig(avatar_package="unused")
            )
            output = session.create_audio_output(room)
            outputs.append(output)
            await asyncio.sleep(0.02)
            handlers = type(output)._playback_scheduled_handlers
            dispatchers = type(output)._playback_scheduled_dispatchers
            assert handlers.get((room, AVATAR)) == output._handle_playback_scheduled
            assert room in dispatchers

            session.detach_from_agent_session()
            assert (room, AVATAR) not in handlers
            assert room not in dispatchers

            room2 = FakeRoom()
            session2 = LingospeakAvatarSession(
                LingospeakAvatarConfig(avatar_package="unused")
            )
            output2 = session2.create_audio_output(room2)
            outputs.append(output2)
            await asyncio.sleep(0.02)
            assert handlers.get((room2, AVATAR)) == output2._handle_playback_scheduled
            assert room2 in dispatchers

            for callback in list(room2._handlers.get("connection_state_changed", [])):
                callback(rtc.ConnectionState.CONN_DISCONNECTED)
            assert (room2, AVATAR) not in handlers
            assert room2 not in dispatchers
            assert RPC_PLAYBACK_SCHEDULED not in room2.local_participant.rpc_handlers
        finally:
            for output in outputs:
                task = getattr(output, "_start_atask", None)
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

    asyncio.run(scenario())


def test_schedule_sender_close_unsubscribes_from_generator() -> None:
    async def scenario() -> None:
        gen = make_generator(FakeEngine())
        try:
            config = LingospeakAvatarConfig(
                avatar_package="unused",
                sender_identity=BOUND,
                publish_audio=False,
            )
            sender = _PlaybackScheduleSender(FakeRoom(), config, gen)
            assert sender._enqueue in gen._events.get("playback_scheduled", {})
            sender.close()
            assert sender._enqueue not in gen._events.get("playback_scheduled", {})
            sender.close()
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_cleared_output_removes_connection_listener_before_disconnect() -> None:
    class RealContractRoom(FakeRoom):
        # Mirrors the pinned livekit 1.2.1 EventEmitter contract:
        # on() returns the callback itself, off() unregisters it.
        # No remover callable is ever returned.
        def on(self, event, cb):
            self._handlers.setdefault(event, []).append(cb)
            return cb

    async def scenario() -> None:
        outputs = []
        try:
            room = RealContractRoom()
            session = LingospeakAvatarSession(
                LingospeakAvatarConfig(avatar_package="unused")
            )
            first = session.create_audio_output(room)
            outputs.append(first)
            await asyncio.sleep(0.02)
            first_handler = first._schedule_room_disconnect_handler
            assert first_handler in room._handlers["connection_state_changed"]
            assert type(first)._playback_scheduled_handlers.get(
                (room, AVATAR)
            ) == first._handle_playback_scheduled

            # Replacement clears the first output while the room stays
            # connected: its listener must go, not wait for disconnect.
            second = session.create_audio_output(room)
            outputs.append(second)
            await asyncio.sleep(0.02)
            assert first._schedule_room_disconnect_handler is None
            remaining = room._handlers.get("connection_state_changed", [])
            assert first_handler not in remaining
            assert second._schedule_room_disconnect_handler in remaining

            second_handler = second._schedule_room_disconnect_handler
            session.detach_from_agent_session()
            assert second._schedule_room_disconnect_handler is None
            assert second_handler not in room._handlers.get(
                "connection_state_changed", []
            )
            assert (room, AVATAR) not in type(second)._playback_scheduled_handlers
            assert room not in type(second)._playback_scheduled_dispatchers

            # Disconnect path on a fresh room: firing the room handlers
            # prunes the registries and unregisters this listener too.
            room2 = RealContractRoom()
            session2 = LingospeakAvatarSession(
                LingospeakAvatarConfig(avatar_package="unused")
            )
            third = session2.create_audio_output(room2)
            outputs.append(third)
            await asyncio.sleep(0.02)
            third_handler = third._schedule_room_disconnect_handler
            assert third_handler in room2._handlers["connection_state_changed"]
            for callback in list(room2._handlers.get("connection_state_changed", [])):
                callback(rtc.ConnectionState.CONN_DISCONNECTED)
            assert third_handler not in room2._handlers.get(
                "connection_state_changed", []
            )
            assert (room2, AVATAR) not in type(third)._playback_scheduled_handlers
            assert room2 not in type(third)._playback_scheduled_dispatchers
            assert RPC_PLAYBACK_SCHEDULED not in room2.local_participant.rpc_handlers
        finally:
            for output in outputs:
                task = getattr(output, "_start_atask", None)
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

    asyncio.run(scenario())


def test_cleared_output_rejects_direct_schedule_invocation() -> None:
    async def scenario() -> None:
        session = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused")
        )
        first = session.create_audio_output(FakeRoom(connected=False))
        received: list = []
        first.on_play_at = received.append
        valid = types.SimpleNamespace(
            caller_identity=AVATAR, payload=_scheduled_payload()
        )
        assert first._handle_playback_scheduled(valid) == "ok"
        assert received == [
            PlaybackScheduledEvent(1790000000120, 3, 7, 24000, 960)
        ]
        second = session.create_audio_output(FakeRoom(connected=False))
        try:
            state_before = (
                first._last_schedule_segment_seq,
                first._last_schedule_frame_index,
                first._last_schedule_play_at_ms,
            )
            follow_up = types.SimpleNamespace(
                caller_identity=AVATAR,
                payload=_scheduled_payload(frame_index=8, play_at_ms=1790000000160),
            )
            assert first._handle_playback_scheduled(follow_up) == "reject"
            assert (
                first._last_schedule_segment_seq,
                first._last_schedule_frame_index,
                first._last_schedule_play_at_ms,
            ) == state_before
            assert received == [
                PlaybackScheduledEvent(1790000000120, 3, 7, 24000, 960)
            ]
        finally:
            for output in (first, second):
                task = getattr(output, "_start_atask", None)
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

    asyncio.run(scenario())


class _LoopbackParticipant(FakeSenderParticipant):
    """Records sends and routes them to a sender output in this process."""

    def __init__(self, identity: str) -> None:
        super().__init__()
        self.identity = identity
        self.output = None

    async def perform_rpc(
        self, *, destination_identity, method, payload, response_timeout=None
    ):
        self.calls.append((destination_identity, method, payload))
        assert destination_identity == BOUND
        assert method == RPC_PLAYBACK_SCHEDULED
        return self.output._handle_playback_scheduled(
            types.SimpleNamespace(caller_identity=AVATAR, payload=payload)
        )


def test_local_sender_session_emits_one_scheduled_event_per_frame() -> None:
    async def scenario() -> None:
        config = LingospeakAvatarConfig(
            avatar_package="unused",
            sender_identity=BOUND,
            publish_audio=False,
        )
        room = FakeRoom()
        room.local_participant = _LoopbackParticipant(BOUND)
        session = LingospeakAvatarSession(config)
        output = session.create_audio_output(FakeRoom(connected=False))
        room.local_participant.output = output
        runner, receiver, gen = _make_runner(room, config, engine=FakeEngine())
        _forward_playback_events(gen, session)
        received: list = []
        session.on("playback_scheduled", received.append)
        event = PlaybackScheduledEvent(1790000000120, 3, 7, 24000, 960)
        try:
            gen.emit("playback_scheduled", event)
            await asyncio.sleep(0.05)
            assert room.local_participant.calls == []
            assert received == [event]
        finally:
            await runner.aclose()
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())


def test_in_process_session_without_schedule_rpc_emits_once_per_frame() -> None:
    async def scenario() -> None:
        config = LingospeakAvatarConfig(
            avatar_package="unused",
            sender_identity=BOUND,
            publish_audio=False,
        )
        room = FakeRoom()
        room.local_participant = _LoopbackParticipant(AVATAR)
        session = LingospeakAvatarSession(config)
        output = session.create_audio_output(FakeRoom(connected=False))
        room.local_participant.output = output
        runner, receiver, gen = _make_runner(
            room, config, engine=FakeEngine(), schedule_rpc=False
        )
        _forward_playback_events(gen, session)
        received: list = []
        session.on("playback_scheduled", received.append)
        event = PlaybackScheduledEvent(1790000000120, 3, 7, 24000, 960)
        try:
            gen.emit("playback_scheduled", event)
            await asyncio.sleep(0.05)
            assert room.local_participant.calls == []
            assert received == [event]
        finally:
            await runner.aclose()
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())


def test_remote_sender_session_emits_one_scheduled_event_per_frame() -> None:
    async def scenario() -> None:
        sender_session = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused")
        )
        output = sender_session.create_audio_output(FakeRoom(connected=False))
        room = FakeRoom()
        room.local_participant = _LoopbackParticipant(AVATAR)
        room.local_participant.output = output
        config = LingospeakAvatarConfig(
            avatar_package="unused",
            sender_identity=BOUND,
            publish_audio=False,
        )
        runner, receiver, gen = _make_runner(room, config, engine=FakeEngine())
        received: list = []
        sender_session.on("playback_scheduled", received.append)
        event = PlaybackScheduledEvent(1790000000120, 3, 7, 24000, 960)
        try:
            gen.emit("playback_scheduled", event)
            await settle(lambda: len(room.local_participant.calls) == 1)
            await asyncio.sleep(0.02)
            assert received == [event]
        finally:
            await runner.aclose()
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())
