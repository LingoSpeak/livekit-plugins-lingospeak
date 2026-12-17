"""Customer playback core: schedule events, lead validation, runner suppression.

`publish_audio=False` publishes video only. The generator emits one
`playback_scheduled` event per yielded speech frame, heard accounting is
unchanged, and hosted billing refuses the combination.
"""

from __future__ import annotations

import asyncio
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
    _make_runner,
    _scheduled_play_at_ms,
)
from test_unit import FakeEngine, make_generator, tone_frames
from test_wire_contract import BOUND, FakeRoom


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
    assert hold_ms == 20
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

        # Published mode goes through the 20 ms hold (480 samples at
        # 24 kHz): only the samples beyond the hold were presented
        # before the interrupted end dropped the held tail, so the
        # presented total and the counted position are 0.02 s, and the
        # finished notify still reports interrupted=False.
        recv, pushes = await scenario_for(True)
        audio_pushes = [p for p in pushes if isinstance(p, rtc.AudioFrame)]
        assert sum(p.duration for p in audio_pushes) == pytest.approx(0.02)
        assert len(recv.finished) == 1
        assert recv.finished[0][0] == pytest.approx(0.02)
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


def _fake_make_runner(room, config, *, engine=None, on_engine_fatal=None):
    gen = LingospeakVideoGenerator(config, engine=FakeEngine())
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

    def _tracking_make_runner(room, config, *, engine=None, on_engine_fatal=None):
        make_runner_calls.append(room)
        return _fake_make_runner(room, config, engine=engine, on_engine_fatal=on_engine_fatal)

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
