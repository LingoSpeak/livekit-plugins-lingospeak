"""Docs examples (issue 69, P1.5) run against the fake engine and fake room.

Every function in `examples/` is exercised here with a real
`LingospeakVideoGenerator` on the fake engine, plus the fake room from the
wire-contract suite for the Agents attach and raw byte-stream sender.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import wave
from array import array
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd, DataStreamAudioReceiver
from livekit.agents.voice.io import AudioOutput, AudioOutputCapabilities

from examples.agents_integration import attach_avatar
from examples.customer_playback import (
    CustomerPlaybackAudioOutput,
    speak_pcm_scheduled,
)
from examples.pcm_sources import (
    interrupt_now,
    speak_pcm,
    speak_reply,
    speak_wav,
    watch_playback,
)
from examples.wire_sender import (
    interrupt_reply,
    register_playback_handlers,
    stream_reply,
)
from livekit.plugins.lingospeak import (
    AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE,
    AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE,
    AUDIO_STREAM_TOPIC,
    RPC_CLEAR_BUFFER,
    RPC_PLAYBACK_FINISHED,
    RPC_PLAYBACK_STARTED,
    LingospeakAvatarConfig,
    LingospeakAvatarSession,
    LingospeakVideoGenerator,
    PlaybackScheduledEvent,
)
from livekit.plugins.lingospeak._resample import float_to_int16_bytes
from test_pcm import tone_floats
from test_unit import FakeEngine, collect_until_segment_end, make_generator
from test_wire_contract import AVATAR, BOUND, OTHER, FakeReader, FakeRoom, pcm_chunks


async def collected(gen):
    items = await collect_until_segment_end(gen.__aiter__())
    videos = [i for i in items if isinstance(i, rtc.VideoFrame)]
    audios = [i for i in items if isinstance(i, rtc.AudioFrame)]
    return items, videos, audios


async def byte_chunks(data: bytes, size: int):
    for offset in range(0, len(data), size):
        yield data[offset : offset + size]


def test_speak_pcm_int16_bytes_and_float_array_segments() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        log: list = []
        watch_playback(gen, log)
        try:
            pcm = float_to_int16_bytes(tone_floats(16000, 0.4))
            await speak_pcm(gen, byte_chunks(pcm, 777 * 2), 16000)
            items, videos, audios = await collected(gen)
            assert len(videos) == 10
            assert sum(a.samples_per_channel for a in audios) == 19200
            assert all(a.sample_rate == 48000 for a in audios)
            assert items[-1].interrupted is False
            assert ("finished", 0.4, False) in log

            async def float_chunk():
                yield tone_floats(44100, 0.4)

            await speak_pcm(gen, float_chunk(), 44100)
            _, videos, audios = await collected(gen)
            # Held repeats may precede/repeat speech pictures on a
            # later segment; distinct speech pictures are exact.
            assert len({bytes(v.data)[0] for v in videos if bytes(v.data)[0] != 255}) == 10
            assert sum(a.samples_per_channel for a in audios) == 19200
            assert fake.rate == 44100
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_speak_wav_file_streams_chunks_and_flushes(tmp_path) -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            mono_path = tmp_path / "reply.wav"
            with wave.open(str(mono_path), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(16000)
                wav.writeframes(float_to_int16_bytes(tone_floats(16000, 0.4)))
            await speak_wav(gen, mono_path)
            _, videos, audios = await collected(gen)
            assert len(videos) == 10
            assert sum(a.samples_per_channel for a in audios) == 19200

            stereo_path = tmp_path / "reply-stereo.wav"
            one_channel = array("h", (int(v * 32767) for v in tone_floats(24000, 0.2)))
            interleaved = array("h", [s for sample in one_channel for s in (sample, sample)])
            with wave.open(str(stereo_path), "wb") as wav:
                wav.setnchannels(2)
                wav.setsampwidth(2)
                wav.setframerate(24000)
                wav.writeframes(interleaved.tobytes())
            await speak_wav(gen, stereo_path)
            _, videos, audios = await collected(gen)
            assert len({bytes(v.data)[0] for v in videos if bytes(v.data)[0] != 255}) == 5
            assert sum(a.samples_per_channel for a in audios) == 9600

            bad_path = tmp_path / "reply-8bit.wav"
            with wave.open(str(bad_path), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(1)
                wav.setframerate(16000)
                wav.writeframes(bytes([128] * 1600))
            with pytest.raises(ValueError, match="16-bit PCM"):
                await speak_wav(gen, bad_path)
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_speak_reply_from_the_customers_own_pipeline() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            pcm = float_to_int16_bytes(tone_floats(24000, 0.6))

            async def tts_chunks():
                async for chunk in byte_chunks(pcm, 2400 * 2):
                    yield chunk

            await speak_reply(gen, tts_chunks(), 24000)
            _, videos, audios = await collected(gen)
            assert len(videos) == 15
            assert sum(a.samples_per_channel for a in audios) == 28800
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_interrupt_now_returns_heard_ms_and_watch_playback_logs_events() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        log: list = []
        watch_playback(gen, log)
        agen = gen.__aiter__()
        try:
            await gen.push_pcm(float_to_int16_bytes(tone_floats(24000, 1.0)), 24000)
            for _ in range(6):
                await asyncio.wait_for(agen.__anext__(), timeout=5)
            heard_ms = interrupt_now(gen)
            assert heard_ms > 0
            assert heard_ms % 40 == 0
            while True:
                item = await asyncio.wait_for(agen.__anext__(), timeout=5)
                if isinstance(item, AudioSegmentEnd):
                    break
            assert item.interrupted is True
            kinds = [entry[0] for entry in log]
            assert kinds.index("started") < kinds.index("finished")
            assert ("finished", heard_ms / 1000, True) in log
            assert interrupt_now(gen) == 0
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_attach_avatar_routes_agent_output_to_the_avatar_identity() -> None:
    async def scenario() -> None:
        room = FakeRoom(connected=False)
        agent_session = SimpleNamespace(output=SimpleNamespace(audio=None))
        avatar = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused", identity="my-avatar")
        )
        attach_avatar(agent_session, room, avatar)
        assert agent_session.output.audio is not None
        assert agent_session.output.audio._destination_identity == "my-avatar"

    asyncio.run(scenario())


class FakeWriter:
    def __init__(self, avatar_room, identity: str, attributes: dict) -> None:
        self._avatar_room = avatar_room
        self._identity = identity
        self.attributes = attributes
        self.chunks: list[bytes] = []

    async def write(self, data: bytes) -> None:
        self.chunks.append(data)

    async def aclose(self, **kwargs) -> None:
        handler = self._avatar_room.byte_stream_handlers[AUDIO_STREAM_TOPIC]
        handler(FakeReader(self.chunks, self.attributes), self._identity)


class FakeSenderParticipant:
    def __init__(self, avatar_room) -> None:
        self.identity = BOUND
        self._avatar_room = avatar_room
        self.stream_call: dict | None = None

    async def stream_bytes(
        self, name, *, topic, destination_identities, attributes
    ) -> FakeWriter:
        self.stream_call = {
            "name": name,
            "topic": topic,
            "destination_identities": destination_identities,
            "attributes": attributes,
        }
        return FakeWriter(self._avatar_room, self.identity, attributes)

    async def perform_rpc(self, *, destination_identity, method, payload, **kwargs):
        assert destination_identity == AVATAR
        assert method == RPC_CLEAR_BUFFER
        handler = self._avatar_room.local_participant.rpc_handlers[method]
        return handler(
            SimpleNamespace(caller_identity=self.identity, payload=payload)
        )


def test_register_playback_handlers_registers_both_rpc_methods() -> None:
    room = FakeRoom()
    calls: list[str] = []

    def on_started(data) -> str:
        calls.append("started")
        return "ok"

    def on_finished(data) -> str:
        calls.append("finished")
        return "ok"

    register_playback_handlers(room, on_started, on_finished)
    handlers = room.local_participant.rpc_handlers
    assert set(handlers) == {RPC_PLAYBACK_STARTED, RPC_PLAYBACK_FINISHED}
    assert handlers[RPC_PLAYBACK_STARTED] is on_started
    assert handlers[RPC_PLAYBACK_FINISHED] is on_finished
    assert handlers[RPC_PLAYBACK_STARTED](SimpleNamespace(payload="")) == "ok"
    assert handlers[RPC_PLAYBACK_FINISHED](SimpleNamespace(payload="{}")) == "ok"
    assert calls == ["started", "finished"]


def test_stream_reply_and_interrupt_reply_on_the_wire_contract() -> None:
    async def scenario() -> None:
        avatar_room = FakeRoom()
        receiver = DataStreamAudioReceiver(avatar_room, sender_identity=BOUND)
        await receiver.start()
        cleared: list[str] = []
        receiver.on("clear_buffer", lambda: cleared.append("clear"))
        fake = FakeEngine()
        gen = make_generator(fake)
        sender = FakeSenderParticipant(avatar_room)
        sender_room = SimpleNamespace(local_participant=sender)
        try:
            async def chunks():
                for chunk in pcm_chunks(16000, 0.4):
                    yield chunk

            await stream_reply(
                sender_room, chunks(), sample_rate=16000, destination_identity=AVATAR
            )
            assert sender.stream_call == {
                "name": "lingospeak-audio",
                "topic": AUDIO_STREAM_TOPIC,
                "destination_identities": [AVATAR],
                "attributes": {
                    AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE: "16000",
                    AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE: "1",
                },
            }

            received = []
            async for item in receiver:
                received.append(item)
                if isinstance(item, AudioSegmentEnd):
                    break
            assert received[-1].interrupted is False
            for item in received:
                await gen.push_audio(item)
            _, videos, audios = await collected(gen)
            assert len(videos) == 10
            assert sum(a.samples_per_channel for a in audios) == 19200

            sender.identity = OTHER
            assert (
                await interrupt_reply(sender_room, destination_identity=AVATAR)
                == "reject"
            )
            assert cleared == []
            sender.identity = BOUND
            assert (
                await interrupt_reply(sender_room, destination_identity=AVATAR)
                == "ok"
            )
            assert cleared == ["clear"]
        finally:
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())


def test_speak_pcm_interrupts_segment_when_chunks_raise() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            async def failing_chunks():
                yield float_to_int16_bytes(tone_floats(16000, 0.2))
                raise RuntimeError("synthesis failed")

            with pytest.raises(RuntimeError, match="synthesis failed"):
                await speak_pcm(gen, failing_chunks(), 16000)

            items = await collect_until_segment_end(gen.__aiter__())
            assert isinstance(items[-1], AudioSegmentEnd)
            assert items[-1].interrupted is True
            assert fake.interrupts == 1

            await speak_pcm(
                gen, byte_chunks(float_to_int16_bytes(tone_floats(16000, 0.2)), 640), 16000
            )
            items, _videos, _audios = await collected(gen)
            assert items[-1].interrupted is False
        finally:
            await gen.aclose()

    asyncio.run(scenario())


class FakeInnerOutput:
    """Records the frames and calls a composite output delegates to it."""

    def __init__(self) -> None:
        self.frames: list = []
        self.flushes = 0
        self.clears = 0

    async def capture_frame(self, frame) -> None:
        self.frames.append(frame)

    def flush(self) -> None:
        self.flushes += 1

    def clear_buffer(self) -> None:
        self.clears += 1


def int16_frame(samples, sample_rate: int = 24000):
    data = array("h", samples).tobytes()
    return rtc.AudioFrame(data, sample_rate, 1, len(samples)), data


def test_speak_pcm_scheduled_plays_slices_in_schedule_order() -> None:
    async def scenario() -> None:
        gen = LingospeakVideoGenerator(
            LingospeakAvatarConfig(
                avatar_package="unused", fps=25.0, publish_audio=False
            ),
            engine=FakeEngine(),
        )
        sink: list = []
        stops: list = []

        def play(samples, sample_rate, play_at_ms) -> None:
            sink.append((list(samples), sample_rate, play_at_ms))

        try:
            speak_task = asyncio.create_task(
                speak_pcm_scheduled(
                    gen,
                    [array("f", [0.5] * 9600)],
                    24000,
                    play,
                    stop=lambda: stops.append("stop"),
                )
            )
            await wait_until(
                lambda: gen._producer_segment is not None
                and gen._producer_segment.flushed
            )
            items = await asyncio.wait_for(
                collect_until_segment_end(gen.__aiter__()), timeout=10
            )
            await asyncio.wait_for(speak_task, timeout=10)
            assert isinstance(items[-1], AudioSegmentEnd)
            assert items[-1].interrupted is False
            assert stops == []
            assert len(sink) == 10
            assert all(len(samples) == 960 for samples, _rate, _at in sink)
            assert all(samples == [0.5] * 960 for samples, _rate, _at in sink)
            assert sum(len(samples) for samples, _rate, _at in sink) == 9600
            assert all(rate == 24000 for _samples, rate, _at in sink)
            times = [at for _samples, _rate, at in sink]
            assert all(b > a for a, b in zip(times, times[1:]))
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_speak_pcm_scheduled_interrupt_stops_sink() -> None:
    async def scenario() -> None:
        gen = LingospeakVideoGenerator(
            LingospeakAvatarConfig(
                avatar_package="unused", fps=25.0, publish_audio=False
            ),
            engine=FakeEngine(),
        )
        sink: list = []
        stops: list = []

        def play(samples, sample_rate, play_at_ms) -> None:
            sink.append((list(samples), sample_rate, play_at_ms))

        try:
            speak_task = asyncio.create_task(
                speak_pcm_scheduled(
                    gen,
                    [array("f", [0.5] * 24000)],
                    24000,
                    play,
                    stop=lambda: stops.append("stop"),
                )
            )
            consume_task = asyncio.create_task(
                collect_until_segment_end(gen.__aiter__())
            )
            for _ in range(500):
                if len(sink) >= 3:
                    break
                await asyncio.sleep(0.01)
            assert len(sink) >= 3
            gen.clear()
            items = await asyncio.wait_for(consume_task, timeout=10)
            await asyncio.wait_for(speak_task, timeout=10)
            assert items[-1].interrupted is True
            assert stops == ["stop"]
            frozen = len(sink)
            await asyncio.sleep(0.05)
            assert len(sink) == frozen
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_customer_playback_output_forwards_and_schedules() -> None:
    async def scenario() -> None:
        inner = FakeInnerOutput()
        sink: list = []
        out = CustomerPlaybackAudioOutput(
            inner,
            lambda samples, rate, at: sink.append((list(samples), rate, at)),
            sample_rate=24000,
        )
        frame1, data1 = int16_frame(range(2400))
        frame2, data2 = int16_frame(range(2400, 4800))
        await out.capture_frame(frame1)
        await out.capture_frame(frame2)
        assert [bytes(f.data) for f in inner.frames] == [data1, data2]

        base = 1790000000000
        for index in range(5):
            out.on_playback_scheduled(
                PlaybackScheduledEvent(
                    play_at_ms=base + index * 40,
                    segment_seq=0,
                    frame_index=index,
                    sample_rate=24000,
                    samples_per_frame=960,
                )
            )
        assert [len(samples) for samples, _rate, _at in sink] == [960] * 5
        joined = [s for samples, _rate, _at in sink for s in samples]
        assert joined == list(range(4800))
        assert [(rate, at) for _samples, rate, at in sink] == [
            (24000, base + index * 40) for index in range(5)
        ]

    asyncio.run(scenario())


def test_customer_playback_output_clear_drops_buffer() -> None:
    async def scenario() -> None:
        inner = FakeInnerOutput()
        sink: list = []
        stops: list = []
        out = CustomerPlaybackAudioOutput(
            inner,
            lambda samples, rate, at: sink.append((list(samples), rate, at)),
            sample_rate=24000,
            stop=lambda: stops.append("stop"),
        )
        frame, _data = int16_frame(range(2400))
        await out.capture_frame(frame)
        for index in range(2):
            out.on_playback_scheduled(
                PlaybackScheduledEvent(
                    play_at_ms=1790000000000 + index * 40,
                    segment_seq=0,
                    frame_index=index,
                    sample_rate=24000,
                    samples_per_frame=960,
                )
            )
        assert len(sink) == 2
        out.clear_buffer()
        assert stops == ["stop"]
        assert inner.clears == 1
        out.on_playback_scheduled(
            PlaybackScheduledEvent(
                play_at_ms=1790000000080,
                segment_seq=0,
                frame_index=2,
                sample_rate=24000,
                samples_per_frame=960,
            )
        )
        assert len(sink) == 2

    asyncio.run(scenario())


def test_customer_playback_output_rejects_multichannel() -> None:
    async def scenario() -> None:
        inner = FakeInnerOutput()
        out = CustomerPlaybackAudioOutput(
            inner, lambda samples, rate, at: None, sample_rate=24000
        )
        stereo = rtc.AudioFrame(bytes(2400 * 2 * 2), 24000, 2, 2400)
        with pytest.raises(ValueError, match="mono"):
            await out.capture_frame(stereo)
        assert inner.frames == []

    asyncio.run(scenario())


def test_customer_playback_output_flush_delegates() -> None:
    async def scenario() -> None:
        inner = FakeInnerOutput()
        out = CustomerPlaybackAudioOutput(
            inner, lambda samples, rate, at: None, sample_rate=24000
        )
        out.flush()
        assert inner.flushes == 1

    asyncio.run(scenario())


class StubScheduledAvatar:
    """Records pushes and captures the handlers the helper registers."""

    def __init__(self) -> None:
        self.handlers: dict = {}
        self.removed: list = []
        self.pushed: list = []
        self.flushes = 0
        self.clears = 0

    def on(self, event, callback):
        self.handlers[event] = callback
        return callback

    def off(self, event, callback) -> None:
        self.removed.append((event, callback))
        self.handlers.pop(event, None)

    async def push_pcm(self, samples, sample_rate, *, num_channels=1) -> None:
        self.pushed.append((list(samples), sample_rate))

    async def flush_segment(self) -> None:
        self.flushes += 1

    def clear(self) -> int:
        self.clears += 1
        return 0


def test_speak_pcm_scheduled_stops_on_rate_mismatch(caplog) -> None:
    async def scenario() -> None:
        avatar = StubScheduledAvatar()
        sink: list = []
        task = asyncio.create_task(
            speak_pcm_scheduled(
                avatar,
                [array("f", [0.5] * 1920)],
                24000,
                lambda samples, rate, at: sink.append((samples, rate, at)),
            )
        )
        for _ in range(500):
            if avatar.pushed:
                break
            await asyncio.sleep(0.01)
        assert avatar.pushed == [([0.5] * 1920, 24000)]
        assert avatar.flushes == 1

        scheduled = avatar.handlers["playback_scheduled"]
        scheduled(
            PlaybackScheduledEvent(
                play_at_ms=1790000000000,
                segment_seq=0,
                frame_index=0,
                sample_rate=16000,
                samples_per_frame=960,
            )
        )
        scheduled(
            PlaybackScheduledEvent(
                play_at_ms=1790000000040,
                segment_seq=0,
                frame_index=1,
                sample_rate=24000,
                samples_per_frame=960,
            )
        )
        assert sink == []

        avatar.handlers["playback_finished"](
            SimpleNamespace(playback_position=0.08, interrupted=False)
        )
        await asyncio.wait_for(task, timeout=5)
        assert sink == []
        assert avatar.handlers == {}
        assert {name for name, _cb in avatar.removed} == {
            "playback_scheduled",
            "playback_finished",
        }

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "24000" in warnings[0].getMessage()


def test_customer_playback_output_skips_mismatched_rate_segment(caplog) -> None:
    async def scenario() -> None:
        inner = FakeInnerOutput()
        sink: list = []
        out = CustomerPlaybackAudioOutput(
            inner,
            lambda samples, rate, at: sink.append(list(samples)),
            sample_rate=24000,
        )
        frame, _data = int16_frame(range(1920))
        await out.capture_frame(frame)
        out.on_playback_scheduled(sched(0, sample_rate=16000, samples_per_frame=640))
        out.on_playback_scheduled(sched(1, sample_rate=16000, samples_per_frame=640))
        assert sink == []
        bad, _ = int16_frame(range(960), sample_rate=16000)
        with pytest.raises(ValueError, match="sample rate"):
            await out.capture_frame(bad)
        assert len(inner.frames) == 1
        out.flush()
        frame, _data = int16_frame(range(5000, 5960))
        await out.capture_frame(frame)
        out.on_playback_scheduled(sched(0, segment_seq=1))
        assert sink == [list(range(5000, 5960))]

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    warnings = [
        r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
    ]
    assert len([w for w in warnings if "sample rate" in w]) == 1


def test_customer_playback_output_resyncs_after_mid_stream_mismatch(caplog) -> None:
    async def scenario() -> None:
        inner = FakeInnerOutput()
        sink: list = []
        out = CustomerPlaybackAudioOutput(
            inner,
            lambda samples, rate, at: sink.append(list(samples)),
            sample_rate=24000,
        )
        frame, _data = int16_frame(range(960))
        await out.capture_frame(frame)
        out.on_playback_scheduled(sched(0, segment_seq=0))
        assert sink == [list(range(960))]
        out.flush()
        frame, _data = int16_frame(range(1000, 1960))
        await out.capture_frame(frame)
        out.on_playback_scheduled(
            sched(0, segment_seq=1, sample_rate=16000, samples_per_frame=640)
        )
        assert sink == [list(range(960))]
        out.flush()
        frame, _data = int16_frame(range(2000, 2960))
        await out.capture_frame(frame)
        out.on_playback_scheduled(sched(0, segment_seq=2))
        assert sink == [list(range(960)), list(range(2000, 2960))]

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    warnings = [
        r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
    ]
    assert len([w for w in warnings if "sample rate" in w]) == 1


def test_customer_playback_output_schedule_during_capture_warns_and_resyncs(
    caplog,
) -> None:
    async def scenario() -> None:
        release = asyncio.Event()

        class BlockingInnerOutput(FakeInnerOutput):
            async def capture_frame(self, frame) -> None:
                await release.wait()
                self.frames.append(frame)

        inner = BlockingInnerOutput()
        sink: list = []
        out = CustomerPlaybackAudioOutput(
            inner,
            lambda samples, rate, at: sink.append(list(samples)),
            sample_rate=24000,
        )
        frame, _data = int16_frame(range(2400))
        capture_task = asyncio.create_task(out.capture_frame(frame))
        await wait_until(lambda: out._capture_in_flight == 1)
        out.on_playback_scheduled(sched(0))
        assert sink == []
        release.set()
        await capture_task
        out.on_playback_scheduled(sched(1))
        assert sink == [list(range(960, 1920))]

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert any(
        "arrived during capture_frame" in r.getMessage() for r in caplog.records
    )


def sched(frame_index, *, segment_seq=0, samples_per_frame=960, sample_rate=24000):
    return PlaybackScheduledEvent(
        play_at_ms=1790000000000 + frame_index * 40,
        segment_seq=segment_seq,
        frame_index=frame_index,
        sample_rate=sample_rate,
        samples_per_frame=samples_per_frame,
    )


async def wait_until(predicate, timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never became true")


class RealInnerOutput(AudioOutput):
    """A real AudioOutput inner that finishes its segment on flush."""

    def __init__(self) -> None:
        super().__init__(
            label="RealInner",
            capabilities=AudioOutputCapabilities(pause=False),
            next_in_chain=None,
            sample_rate=24000,
        )
        self.frames: list = []

    async def capture_frame(self, frame) -> None:
        await super().capture_frame(frame)
        self.frames.append(frame)

    def flush(self) -> None:
        super().flush()
        self.on_playback_finished(
            playback_position=0.24,
            interrupted=False,
            synchronized_transcript="hello",
        )

    def clear_buffer(self) -> None:
        pass


def test_customer_playback_output_forwards_playback_events_and_wait_for_playout() -> None:
    async def scenario() -> None:
        inner = RealInnerOutput()
        out = CustomerPlaybackAudioOutput(
            inner, lambda samples, rate, at: None, sample_rate=24000
        )
        started: list = []
        out.on("playback_started", started.append)
        frame, _data = int16_frame(range(2400))
        await out.capture_frame(frame)
        inner.on_playback_started(created_at=123.5)
        assert len(started) == 1
        assert started[0].created_at == 123.5

        playout_task = asyncio.create_task(out.wait_for_playout())
        out.flush()
        event = await asyncio.wait_for(playout_task, timeout=5)
        assert event.playback_position == 0.24
        assert event.interrupted is False
        assert event.synchronized_transcript == "hello"

    asyncio.run(scenario())


def test_customer_playback_output_buffer_retention_is_bounded() -> None:
    async def scenario() -> None:
        inner = FakeInnerOutput()
        sink: list = []
        out = CustomerPlaybackAudioOutput(
            inner,
            lambda samples, rate, at: sink.append(list(samples)),
            sample_rate=24000,
        )
        for index in range(25):
            frame, _data = int16_frame(range(index * 960, (index + 1) * 960))
            await out.capture_frame(frame)
            assert len(out._buffer) == 960
            out.on_playback_scheduled(sched(index))
            assert len(out._buffer) == 0
        joined = [s for samples in sink for s in samples]
        assert joined == list(range(24000))

    asyncio.run(scenario())


def test_customer_playback_output_resyncs_after_gap() -> None:
    async def scenario() -> None:
        inner = FakeInnerOutput()
        sink: list = []
        out = CustomerPlaybackAudioOutput(
            inner,
            lambda samples, rate, at: sink.append(list(samples)),
            sample_rate=24000,
        )
        frame, _data = int16_frame(range(4800))
        await out.capture_frame(frame)
        out.on_playback_scheduled(sched(0))
        out.on_playback_scheduled(sched(1))
        out.on_playback_scheduled(sched(4))
        assert sink == [
            list(range(0, 960)),
            list(range(960, 1920)),
            list(range(3840, 4800)),
        ]
        assert len(out._buffer) == 0

    asyncio.run(scenario())


def test_customer_playback_output_shortfall_advances_position() -> None:
    async def scenario() -> None:
        inner = FakeInnerOutput()
        sink: list = []
        out = CustomerPlaybackAudioOutput(
            inner,
            lambda samples, rate, at: sink.append(list(samples)),
            sample_rate=24000,
        )
        frame, _data = int16_frame(range(1920))
        await out.capture_frame(frame)
        out.on_playback_scheduled(sched(0))
        out.on_playback_scheduled(sched(2))
        assert sink == [list(range(0, 960))]
        frame, _data = int16_frame(range(1920, 3840))
        await out.capture_frame(frame)
        out.on_playback_scheduled(sched(3))
        assert sink == [list(range(0, 960)), list(range(2880, 3840))]

    asyncio.run(scenario())


def test_customer_playback_output_plays_new_audio_after_clear() -> None:
    async def scenario() -> None:
        inner = FakeInnerOutput()
        sink: list = []
        out = CustomerPlaybackAudioOutput(
            inner,
            lambda samples, rate, at: sink.append(list(samples)),
            sample_rate=24000,
        )
        frame, _data = int16_frame(range(2400))
        await out.capture_frame(frame)
        out.on_playback_scheduled(sched(0, segment_seq=0))
        out.clear_buffer()
        frame, _data = int16_frame(range(10000, 12400))
        await out.capture_frame(frame)
        out.on_playback_scheduled(sched(0, segment_seq=1))
        out.on_playback_scheduled(sched(1, segment_seq=1))
        assert sink == [
            list(range(0, 960)),
            list(range(10000, 10960)),
            list(range(10960, 11920)),
        ]

    asyncio.run(scenario())


def test_customer_playback_output_clear_with_raising_stop_still_delegates() -> None:
    async def scenario() -> None:
        inner = FakeInnerOutput()
        sink: list = []

        def bad_stop() -> None:
            raise RuntimeError("player gone")

        out = CustomerPlaybackAudioOutput(
            inner,
            lambda samples, rate, at: sink.append(list(samples)),
            sample_rate=24000,
            stop=bad_stop,
        )
        frame, _data = int16_frame(range(2400))
        await out.capture_frame(frame)
        out.clear_buffer()
        assert inner.clears == 1
        assert len(out._buffer) == 0
        out.on_playback_scheduled(sched(0))
        assert sink == []

    asyncio.run(scenario())


def test_speak_pcm_scheduled_resyncs_after_gap() -> None:
    async def scenario() -> None:
        avatar = StubScheduledAvatar()
        sink: list = []
        chunks = [array("f", [float(i) for i in range(4800)])]
        task = asyncio.create_task(
            speak_pcm_scheduled(
                avatar,
                chunks,
                24000,
                lambda samples, rate, at: sink.append(list(samples)),
            )
        )
        await wait_until(lambda: avatar.pushed)
        handler = avatar.handlers["playback_scheduled"]
        handler(sched(0))
        handler(sched(1))
        handler(sched(4))
        assert sink == [
            [float(i) for i in range(0, 960)],
            [float(i) for i in range(960, 1920)],
            [float(i) for i in range(3840, 4800)],
        ]
        avatar.handlers["playback_finished"](
            SimpleNamespace(playback_position=0.2, interrupted=False)
        )
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(scenario())


def test_speak_pcm_scheduled_shortfall_advances_position() -> None:
    async def scenario() -> None:
        avatar = StubScheduledAvatar()
        sink: list = []
        gate = asyncio.Event()

        async def chunks():
            yield array("f", [1.0] * 960)
            await gate.wait()
            yield array("f", [2.0] * 960)
            yield array("f", [3.0] * 960)
            yield array("f", [4.0] * 960)

        task = asyncio.create_task(
            speak_pcm_scheduled(
                avatar,
                chunks(),
                24000,
                lambda samples, rate, at: sink.append(list(samples)),
            )
        )
        await wait_until(lambda: len(avatar.pushed) == 1)
        handler = avatar.handlers["playback_scheduled"]
        handler(sched(0))
        handler(sched(2))
        assert sink == [[1.0] * 960]
        gate.set()
        await wait_until(lambda: avatar.flushes == 1)
        handler(sched(3))
        assert sink == [[1.0] * 960, [4.0] * 960]
        avatar.handlers["playback_finished"](
            SimpleNamespace(playback_position=0.16, interrupted=False)
        )
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(scenario())


def test_speak_pcm_scheduled_accepts_async_iterable_chunks() -> None:
    async def scenario() -> None:
        avatar = StubScheduledAvatar()
        sink: list = []

        async def chunks():
            yield array("f", [0.5] * 960)
            yield array("f", [0.25] * 960)

        task = asyncio.create_task(
            speak_pcm_scheduled(
                avatar,
                chunks(),
                24000,
                lambda samples, rate, at: sink.append(list(samples)),
            )
        )
        await wait_until(lambda: avatar.flushes == 1)
        assert avatar.pushed == [([0.5] * 960, 24000), ([0.25] * 960, 24000)]
        handler = avatar.handlers["playback_scheduled"]
        handler(sched(0))
        handler(sched(1))
        assert sink == [[0.5] * 960, [0.25] * 960]
        avatar.handlers["playback_finished"](
            SimpleNamespace(playback_position=0.08, interrupted=False)
        )
        await asyncio.wait_for(task, timeout=5)
        assert avatar.handlers == {}

    asyncio.run(scenario())


def test_speak_pcm_scheduled_stops_sink_when_chunks_raise() -> None:
    async def scenario() -> None:
        avatar = StubScheduledAvatar()
        sink: list = []
        stops: list = []

        async def failing_chunks():
            yield array("f", [0.5] * 960)
            raise RuntimeError("synthesis failed")

        with pytest.raises(RuntimeError, match="synthesis failed"):
            await speak_pcm_scheduled(
                avatar,
                failing_chunks(),
                24000,
                lambda samples, rate, at: sink.append(list(samples)),
                stop=lambda: stops.append("stop"),
            )
        assert stops == ["stop"]
        assert avatar.clears == 1
        assert avatar.pushed == [([0.5] * 960, 24000)]
        assert avatar.handlers == {}

    asyncio.run(scenario())


def test_speak_pcm_scheduled_raising_stop_still_finishes(caplog) -> None:
    async def scenario() -> None:
        avatar = StubScheduledAvatar()
        calls: list = []

        def bad_stop() -> None:
            calls.append("stop")
            raise RuntimeError("player gone")

        task = asyncio.create_task(
            speak_pcm_scheduled(
                avatar,
                [array("f", [0.5] * 960)],
                24000,
                lambda samples, rate, at: None,
                stop=bad_stop,
            )
        )
        await wait_until(lambda: avatar.pushed)
        avatar.handlers["playback_finished"](
            SimpleNamespace(playback_position=0.04, interrupted=True)
        )
        await asyncio.wait_for(task, timeout=5)
        assert calls == ["stop"]
        assert avatar.handlers == {}

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert any(
        "stop() failed" in record.getMessage() for record in caplog.records
    )


def test_customer_playback_output_drops_inflight_event_from_cleared_segment() -> None:
    async def scenario() -> None:
        inner = FakeInnerOutput()
        sink: list = []
        out = CustomerPlaybackAudioOutput(
            inner,
            lambda samples, rate, at: sink.append(list(samples)),
            sample_rate=24000,
        )
        frame, _data = int16_frame(range(2400))
        await out.capture_frame(frame)
        out.on_playback_scheduled(sched(0, segment_seq=0))
        assert sink == [list(range(0, 960))]
        out.clear_buffer()
        frame, _data = int16_frame(range(10000, 12400))
        await out.capture_frame(frame)
        out.on_playback_scheduled(sched(1, segment_seq=0))
        assert sink == [list(range(0, 960))]
        out.on_playback_scheduled(sched(0, segment_seq=1))
        out.on_playback_scheduled(sched(1, segment_seq=1))
        assert sink == [
            list(range(0, 960)),
            list(range(10000, 10960)),
            list(range(10960, 11920)),
        ]

    asyncio.run(scenario())


def test_customer_playback_output_flush_boundary_starts_next_segment() -> None:
    async def scenario() -> None:
        inner = FakeInnerOutput()
        sink: list = []
        out = CustomerPlaybackAudioOutput(
            inner,
            lambda samples, rate, at: sink.append(list(samples)),
            sample_rate=24000,
        )
        frame, _data = int16_frame(range(2400))
        await out.capture_frame(frame)
        out.on_playback_scheduled(sched(0, segment_seq=0))
        out.flush()
        frame, _data = int16_frame(range(10000, 12400))
        await out.capture_frame(frame)
        out.on_playback_scheduled(sched(0, segment_seq=1))
        out.on_playback_scheduled(sched(1, segment_seq=1))
        assert sink == [
            list(range(0, 960)),
            list(range(10000, 10960)),
            list(range(10960, 11920)),
        ]

    asyncio.run(scenario())


def test_speak_pcm_scheduled_cancel_stops_and_clears() -> None:
    async def scenario() -> None:
        avatar = StubScheduledAvatar()
        stops: list = []
        task = asyncio.create_task(
            speak_pcm_scheduled(
                avatar,
                [array("f", [0.5] * 960)],
                24000,
                lambda samples, rate, at: None,
                stop=lambda: stops.append("stop"),
            )
        )
        await wait_until(lambda: avatar.flushes == 1)
        task.cancel()
        await asyncio.wait({task}, timeout=5)
        assert task.cancelled()
        assert stops == ["stop"]
        assert avatar.clears == 1
        assert avatar.handlers == {}

    asyncio.run(scenario())


def test_customer_playback_output_raising_play_is_logged_and_alignment_kept(
    caplog,
) -> None:
    async def scenario() -> None:
        inner = FakeInnerOutput()
        calls: list = []

        def play(samples, rate, at) -> None:
            calls.append(list(samples))
            if len(calls) == 1:
                raise RuntimeError("player gone")

        out = CustomerPlaybackAudioOutput(inner, play, sample_rate=24000)
        frame, _data = int16_frame(range(1920))
        await out.capture_frame(frame)
        out.on_playback_scheduled(sched(0))
        out.on_playback_scheduled(sched(1))
        assert calls == [list(range(0, 960)), list(range(960, 1920))]
        assert len(out._buffer) == 0

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert any(
        "play() failed" in record.getMessage() for record in caplog.records
    )


def test_speak_pcm_scheduled_raising_play_is_logged_and_alignment_kept(
    caplog,
) -> None:
    async def scenario() -> None:
        avatar = StubScheduledAvatar()
        calls: list = []

        def play(samples, rate, at) -> None:
            calls.append(list(samples))
            if len(calls) == 1:
                raise RuntimeError("player gone")

        chunks = [array("f", [float(i) for i in range(1920)])]
        task = asyncio.create_task(
            speak_pcm_scheduled(avatar, chunks, 24000, play)
        )
        await wait_until(lambda: avatar.pushed)
        handler = avatar.handlers["playback_scheduled"]
        handler(sched(0))
        handler(sched(1))
        assert calls == [
            [float(i) for i in range(0, 960)],
            [float(i) for i in range(960, 1920)],
        ]
        avatar.handlers["playback_finished"](
            SimpleNamespace(playback_position=0.08, interrupted=False)
        )
        await asyncio.wait_for(task, timeout=5)

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert any(
        "play() failed" in record.getMessage() for record in caplog.records
    )
