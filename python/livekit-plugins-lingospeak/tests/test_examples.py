"""Docs examples (issue 69, P1.5) run against the fake engine and fake room.

Every function in `examples/` is exercised here with a real
`LingospeakVideoGenerator` on the fake engine, plus the fake room from the
wire-contract suite for the Agents attach and raw byte-stream sender.
"""

from __future__ import annotations

import asyncio
import sys
import wave
from array import array
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd, DataStreamAudioReceiver

from examples.agents_integration import attach_avatar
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
            assert len(videos) == 10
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
            assert len(videos) == 5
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
