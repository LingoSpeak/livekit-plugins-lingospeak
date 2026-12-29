"""Frozen standalone-worker audio wire contract, against the real framework receiver.

The fake room implements only the `rtc.Room` surface `DataStreamAudioReceiver`
uses (participant lookup, byte-stream handler registration, RPC registration).
Stream filtering, attribute parsing, segment-end and clear handling are the
pinned livekit-agents 1.9.2 receiver's own code, exercised here with two agent
participants in the room: the unbound agent joins first, the bound agent
second, and only the bound agent's audio may reach the generator.
"""

from __future__ import annotations

import asyncio
import math
from array import array
from types import SimpleNamespace

import pytest
from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd, DataStreamAudioReceiver

from livekit.plugins.lingospeak import (
    AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE,
    AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE,
    AUDIO_STREAM_TOPIC,
    RPC_CLEAR_BUFFER,
    RPC_PLAYBACK_FINISHED,
    RPC_PLAYBACK_SCHEDULED,
    RPC_PLAYBACK_STARTED,
    AvatarWorker,
    LingospeakAvatarConfig,
    LingospeakAvatarSession,
)
from livekit.plugins.lingospeak.avatar import _bind_agents_sender, _make_runner
from livekit.plugins.lingospeak._resample import float_to_int16_bytes
from test_unit import FakeEngine, make_generator

BOUND = "agent-bound"
OTHER = "agent-other"
AVATAR = "lingospeak-avatar"


class FakeLocalParticipant:
    def __init__(self, identity: str) -> None:
        self.identity = identity
        self.rpc_handlers: dict = {}
        self._rpc_handlers = self.rpc_handlers

    def register_rpc_method(self, method: str, handler) -> None:
        self.rpc_handlers[method] = handler

    def unregister_rpc_method(self, method: str) -> None:
        self.rpc_handlers.pop(method, None)


class FakeRoom:
    """Minimal room: the unbound agent is present first, the bound agent second."""

    def __init__(self, *, connected: bool = True) -> None:
        self._connected = connected
        self._handlers: dict[str, list] = {}
        self.byte_stream_handlers: dict[str, object] = {}
        self.local_participant = FakeLocalParticipant(AVATAR)
        active = rtc.ParticipantState.PARTICIPANT_STATE_ACTIVE
        self.remote_participants = {
            OTHER: SimpleNamespace(
                identity=OTHER, state=active, kind=rtc.ParticipantKind.PARTICIPANT_KIND_AGENT
            ),
            BOUND: SimpleNamespace(
                identity=BOUND, state=active, kind=rtc.ParticipantKind.PARTICIPANT_KIND_AGENT
            ),
        }

    def isconnected(self) -> bool:
        return self._connected

    def on(self, event: str, cb) -> None:
        self._handlers.setdefault(event, []).append(cb)

    def off(self, event: str, cb) -> None:
        handlers = self._handlers.get(event, [])
        if cb in handlers:
            handlers.remove(cb)

    def register_byte_stream_handler(self, topic: str, handler) -> None:
        self.byte_stream_handlers[topic] = handler

    def unregister_byte_stream_handler(self, topic: str) -> None:
        self.byte_stream_handlers.pop(topic, None)


class FakeReader:
    def __init__(self, chunks: list[bytes], attributes: dict[str, str]) -> None:
        self.info = SimpleNamespace(stream_id="stream-1", attributes=attributes)
        self._chunks = list(chunks)

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        if not self._chunks:
            raise StopAsyncIteration
        return self._chunks.pop(0)


class HangingReader:
    """Yields its chunks, then hangs forever instead of closing the stream."""

    def __init__(self, chunks: list[bytes], attributes: dict[str, str]) -> None:
        self.info = SimpleNamespace(stream_id="stream-hanging", attributes=attributes)
        self._chunks = list(chunks)
        self._never = asyncio.Event()

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        if self._chunks:
            return self._chunks.pop(0)
        await self._never.wait()
        raise StopAsyncIteration


def pcm_chunks(rate: int, seconds: float, chunk_seconds: float = 0.1) -> list[bytes]:
    total = int(rate * seconds)
    per_chunk = int(rate * chunk_seconds)
    chunks = []
    sent = 0
    while sent < total:
        n = min(per_chunk, total - sent)
        samples = array(
            "f",
            (0.3 * math.sin(2 * math.pi * 300 * (sent + i) / rate) for i in range(n)),
        )
        chunks.append(float_to_int16_bytes(samples))
        sent += n
    return chunks


def stream_reader(
    rate: int, seconds: float, *, attributes: dict[str, str] | None = None
) -> FakeReader:
    attrs = (
        attributes
        if attributes is not None
        else {
            AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE: str(rate),
            AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE: "1",
        }
    )
    return FakeReader(pcm_chunks(rate, seconds), attrs)


def test_frozen_names_match_the_pinned_framework_contract() -> None:
    from livekit.agents.voice.avatar import _datastream_io as framework

    assert AUDIO_STREAM_TOPIC == framework.AUDIO_STREAM_TOPIC == "lk.audio_stream"
    assert RPC_CLEAR_BUFFER == framework.RPC_CLEAR_BUFFER == "lk.clear_buffer"
    assert RPC_PLAYBACK_STARTED == framework.RPC_PLAYBACK_STARTED == "lk.playback_started"
    assert RPC_PLAYBACK_FINISHED == framework.RPC_PLAYBACK_FINISHED == "lk.playback_finished"
    assert RPC_PLAYBACK_SCHEDULED == "lingospeak.playback_scheduled"
    assert AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE == "sample_rate"
    assert AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE == "num_channels"


def test_agents_output_addresses_only_the_avatar_identity() -> None:
    async def scenario() -> None:
        room = FakeRoom(connected=False)
        session = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused", identity="my-avatar")
        )
        output = session.create_audio_output(room, sample_rate=24000)
        assert output._destination_identity == "my-avatar"

    asyncio.run(scenario())


def test_other_agents_audio_is_ignored_bound_agents_drives_the_generator() -> None:
    async def scenario() -> None:
        room = FakeRoom()
        receiver = DataStreamAudioReceiver(room, sender_identity=BOUND)
        await receiver.start()
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            handle_stream = room.byte_stream_handlers[AUDIO_STREAM_TOPIC]
            # Unbound agent streams a full second at a different rate first.
            handle_stream(stream_reader(24000, 1.0), OTHER)
            # Bound agent streams 0.4 s at 16 kHz.
            handle_stream(stream_reader(16000, 0.4), BOUND)

            received = []
            async for item in receiver:
                received.append(item)
                if isinstance(item, AudioSegmentEnd):
                    break
            audio_frames = [i for i in received if isinstance(i, rtc.AudioFrame)]
            assert sum(f.samples_per_channel for f in audio_frames) == 6400
            assert all(f.sample_rate == 16000 for f in audio_frames)
            assert isinstance(received[-1], AudioSegmentEnd)
            assert received[-1].interrupted is False

            for item in received:
                await gen.push_audio(item)
            assert gen.stats["segments"] == 1

            items = []
            async for item in gen.__aiter__():
                items.append(item)
                if isinstance(item, AudioSegmentEnd):
                    break
            videos = [i for i in items if isinstance(i, rtc.VideoFrame)]
            audios = [i for i in items if isinstance(i, rtc.AudioFrame)]
            assert len(videos) == 10
            assert sum(a.samples_per_channel for a in audios) == 19200
            assert audios[0].sample_rate == 48000
            assert isinstance(items[-1], AudioSegmentEnd)
            assert items[-1].interrupted is False
        finally:
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())


def test_clear_buffer_rpc_is_accepted_only_from_the_bound_sender() -> None:
    async def scenario() -> None:
        room = FakeRoom()
        receiver = DataStreamAudioReceiver(room, sender_identity=BOUND)
        await receiver.start()
        cleared: list[str] = []
        receiver.on("clear_buffer", lambda: cleared.append("clear"))
        try:
            handler = room.local_participant.rpc_handlers[RPC_CLEAR_BUFFER]
            other = SimpleNamespace(caller_identity=OTHER, payload="")
            bound = SimpleNamespace(caller_identity=BOUND, payload="")
            assert handler(other) == "reject"
            assert cleared == []
            assert handler(bound) == "ok"
            assert cleared == ["clear"]
        finally:
            await receiver.aclose()

    asyncio.run(scenario())


def test_bad_stream_is_dropped_and_the_receiver_survives() -> None:
    async def scenario() -> None:
        from livekit.plugins.lingospeak.avatar import _BoundedDataStreamAudioReceiver

        room = FakeRoom()
        receiver = _BoundedDataStreamAudioReceiver(room, sender_identity=BOUND)
        await receiver.start()
        try:
            handle_stream = room.byte_stream_handlers[AUDIO_STREAM_TOPIC]
            handle_stream(stream_reader(16000, 0.1, attributes={}), BOUND)
            handle_stream(
                stream_reader(
                    16000,
                    0.1,
                    attributes={
                        AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE: "999999999",
                        AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE: "1",
                    },
                ),
                BOUND,
            )
            handle_stream(stream_reader(16000, 0.1), BOUND)

            received = []
            async for item in receiver:
                received.append(item)
                if isinstance(item, AudioSegmentEnd) and not item.interrupted:
                    break
            ends = [i for i in received if isinstance(i, AudioSegmentEnd)]
            assert [e.interrupted for e in ends] == [True, True, False]
            assert any(isinstance(i, rtc.AudioFrame) for i in received)
        finally:
            await receiver.aclose()

    asyncio.run(scenario())


def test_standalone_worker_refuses_to_start_without_a_bound_sender() -> None:
    async def scenario() -> None:
        worker = AvatarWorker(
            LingospeakAvatarConfig(
                avatar_package="unused", url="wss://127.0.0.1:7880", token="worker-token"
            )
        )
        with pytest.raises(ValueError, match="unbound sender"):
            await worker.start()
        assert worker._room is None
        assert worker._started is False
        await worker.aclose()

    asyncio.run(scenario())


def test_make_runner_refuses_an_unbound_sender() -> None:
    config = LingospeakAvatarConfig(avatar_package="unused")
    with pytest.raises(ValueError, match="unbound sender"):
        _make_runner(FakeRoom(), config, engine=FakeEngine())


def test_agents_mode_binds_to_the_calling_agent() -> None:
    unbound = LingospeakAvatarConfig(avatar_package="unused")
    bound = _bind_agents_sender(unbound, "agent-calling")
    assert bound.sender_identity == "agent-calling"
    assert unbound.sender_identity is None

    preset = LingospeakAvatarConfig(avatar_package="unused", sender_identity="agent-calling")
    assert _bind_agents_sender(preset, "agent-calling") is preset

    with pytest.raises(ValueError, match="start\\(\\)-calling agent"):
        _bind_agents_sender(preset, "agent-other")


def test_session_start_rejects_a_preset_sender_that_is_not_the_caller(monkeypatch) -> None:
    connected: list[tuple[str, str]] = []

    class FakeWorkerRoom:
        def __init__(self) -> None:
            self._connected = False

        async def connect(self, url: str, token: str) -> None:
            connected.append((url, token))
            self._connected = True

        def isconnected(self) -> bool:
            return False

        async def disconnect(self) -> None:
            self._connected = False

    monkeypatch.setattr(rtc, "Room", FakeWorkerRoom)

    class FakeAgentRoom:
        def __init__(self) -> None:
            self.local_participant = SimpleNamespace(identity="agent-calling")
            self.name = "test-room"

        def isconnected(self) -> bool:
            return False

        def on(self, *args) -> None:
            pass

        def off(self, *args) -> None:
            pass

    class FakeAgentSession:
        def on(self, *args) -> None:
            pass

        def off(self, *args) -> None:
            pass

    async def scenario() -> None:
        config = LingospeakAvatarConfig(
            avatar_package="unused",
            url="wss://127.0.0.1:7880",
            token="worker-token",
            sender_identity="agent-someone-else",
        )
        session = LingospeakAvatarSession(config)
        try:
            with pytest.raises(ValueError, match="start\\(\\)-calling agent"):
                await session.start(FakeAgentSession(), FakeAgentRoom())
            assert connected == []
            assert session._runner is None
            assert session._generator is None
        finally:
            await session.aclose()

    asyncio.run(scenario())


def test_runner_aclose_without_start_completes_cleanly() -> None:
    async def scenario() -> None:
        config = LingospeakAvatarConfig(avatar_package="unused", sender_identity=BOUND)
        runner, receiver, gen = _make_runner(FakeRoom(), config, engine=FakeEngine())
        try:
            await runner.aclose()
        finally:
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())


def test_stereo_wire_stream_is_downmixed_to_true_duration() -> None:
    async def scenario() -> None:
        room = FakeRoom()
        receiver = DataStreamAudioReceiver(room, sender_identity=BOUND)
        await receiver.start()
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            rate, seconds = 16000, 0.4
            frames_total = int(rate * seconds)
            interleaved = array("h", [16384, 0] * frames_total)
            reader = FakeReader(
                [interleaved.tobytes()],
                {
                    AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE: str(rate),
                    AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE: "2",
                },
            )
            room.byte_stream_handlers[AUDIO_STREAM_TOPIC](reader, BOUND)
            received = []
            async for item in receiver:
                received.append(item)
                if isinstance(item, AudioSegmentEnd):
                    break
            for item in received:
                await gen.push_audio(item)
            fed = fake.fed_samples()
            assert len(fed) == frames_total
            assert all(abs(v - 0.25) < 1e-6 for v in fed)
            items = []
            async for item in gen.__aiter__():
                items.append(item)
                if isinstance(item, AudioSegmentEnd):
                    break
            audios = [i for i in items if isinstance(i, rtc.AudioFrame)]
            assert sum(a.samples_per_channel for a in audios) == 19200
        finally:
            await receiver.aclose()
            await gen.aclose()

    asyncio.run(scenario())


def test_sender_finishes_segment_for_bound_avatar_despite_bad_payloads() -> None:
    async def scenario() -> None:
        import json as _json

        room = FakeRoom(connected=False)
        session = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused", identity="my-avatar")
        )
        output = session.create_audio_output(room)
        output._pushed_duration = 2.0
        calls: list = []
        output.on_playback_finished = lambda **kw: calls.append(kw)  # type: ignore[method-assign]

        def finished(payload: str, caller: str = "my-avatar"):
            return output._handle_playback_finished(
                SimpleNamespace(caller_identity=caller, payload=payload)
            )

        def expect(payload: str, expected: dict) -> None:
            calls.clear()
            assert finished(payload) == "ok"
            assert calls == [expected]

        expect(
            _json.dumps({"playback_position": 1.5, "interrupted": False}),
            {"playback_position": 1.5, "interrupted": False},
        )
        expect(
            '{"playback_position": NaN, "interrupted": false}',
            {"playback_position": 2.0, "interrupted": False},
        )
        expect(
            '{"playback_position": Infinity, "interrupted": false}',
            {"playback_position": 2.0, "interrupted": False},
        )
        expect(
            _json.dumps({"playback_position": -1.0, "interrupted": False}),
            {"playback_position": 0.0, "interrupted": False},
        )
        # The wedge case: a position beyond the pushed duration must
        # still finish the segment, clamped, never strand it pending.
        expect(
            _json.dumps({"playback_position": 99.0, "interrupted": False}),
            {"playback_position": 2.0, "interrupted": False},
        )
        expect(
            _json.dumps({"playback_position": 1.0, "interrupted": "yes"}),
            {"playback_position": 1.0, "interrupted": True},
        )
        expect(
            _json.dumps({"playback_position": 1.0, "interrupted": 1}),
            {"playback_position": 1.0, "interrupted": True},
        )
        expect("not json", {"playback_position": 2.0, "interrupted": True})
        expect(_json.dumps([1.5, False]), {"playback_position": 2.0, "interrupted": True})
        expect(
            _json.dumps({"playback_position": 2.04, "interrupted": True}),
            {"playback_position": 2.0, "interrupted": True},
        )

        calls.clear()
        assert (
            finished(
                _json.dumps({"playback_position": 1.5, "interrupted": False}),
                caller="someone-else",
            )
            == "reject"
        )
        assert calls == []

    asyncio.run(scenario())


def test_sender_finish_with_summation_error_position_is_not_repaired(caplog) -> None:
    """A normal finish whose position differs from the pushed duration
    only by float-summation error (the two sides sum the same total from
    differently chunked frames) finishes the segment without a repair
    warning; a deviation of one frame still repairs and logs."""
    import logging

    async def scenario() -> None:
        import json as _json

        room = FakeRoom(connected=False)
        session = LingospeakAvatarSession(
            LingospeakAvatarConfig(avatar_package="unused", identity="my-avatar")
        )
        output = session.create_audio_output(room)
        output._pushed_duration = 3.44
        calls: list = []
        output.on_playback_finished = lambda **kw: calls.append(kw)  # type: ignore[method-assign]

        def finished(payload: str) -> str:
            return output._handle_playback_finished(
                SimpleNamespace(caller_identity="my-avatar", payload=payload)
            )

        with caplog.at_level(logging.WARNING, logger="livekit.plugins.lingospeak"):
            # Supervisor-side sum of 86 x 0.04 s frames.
            accumulated = 0.0
            for _ in range(86):
                accumulated += 0.04
            assert accumulated != 3.44
            assert finished(
                _json.dumps({"playback_position": accumulated, "interrupted": False})
            ) == "ok"
            assert calls == [{"playback_position": 3.44, "interrupted": False}]
            assert not [r for r in caplog.records if "repaired" in r.getMessage()]

            caplog.clear()
            calls.clear()
            assert finished(
                _json.dumps({"playback_position": 3.48, "interrupted": False})
            ) == "ok"
            assert calls == [{"playback_position": 3.44, "interrupted": False}]
            assert [r for r in caplog.records if "repaired" in r.getMessage()]

    asyncio.run(scenario())


def _stream_attributes(rate: int) -> dict[str, str]:
    return {
        AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE: str(rate),
        AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE: "1",
    }


def test_idle_stream_without_close_ends_its_segment_in_bounded_time(monkeypatch) -> None:
    import livekit.plugins.lingospeak.avatar as avatar_module

    monkeypatch.setattr(avatar_module, "DATASTREAM_IDLE_TIMEOUT_SECONDS", 0.2)

    async def scenario() -> None:
        from livekit.plugins.lingospeak.avatar import _BoundedDataStreamAudioReceiver

        room = FakeRoom()
        receiver = _BoundedDataStreamAudioReceiver(room, sender_identity=BOUND)
        await receiver.start()
        try:
            handle_stream = room.byte_stream_handlers[AUDIO_STREAM_TOPIC]
            handle_stream(
                HangingReader(pcm_chunks(16000, 0.1), _stream_attributes(16000)),
                BOUND,
            )
            received = []

            async def collect_end():
                async for item in receiver:
                    received.append(item)
                    if isinstance(item, AudioSegmentEnd):
                        return item
                return None

            end = await asyncio.wait_for(collect_end(), timeout=5)
            assert end is not None
            assert end.interrupted is False
            assert any(isinstance(i, rtc.AudioFrame) for i in received)
        finally:
            await receiver.aclose()

    asyncio.run(scenario())


def test_superseded_stream_ends_before_the_new_stream_audio() -> None:
    async def scenario() -> None:
        from livekit.plugins.lingospeak.avatar import _BoundedDataStreamAudioReceiver

        room = FakeRoom()
        receiver = _BoundedDataStreamAudioReceiver(room, sender_identity=BOUND)
        await receiver.start()
        try:
            handle_stream = room.byte_stream_handlers[AUDIO_STREAM_TOPIC]
            handle_stream(
                HangingReader(pcm_chunks(16000, 0.1), _stream_attributes(16000)),
                BOUND,
            )
            first = await asyncio.wait_for(receiver.__anext__(), timeout=5)
            assert isinstance(first, rtc.AudioFrame)
            handle_stream(stream_reader(16000, 0.1), BOUND)
            received = [first]
            ends = 0
            while ends < 2:
                item = await asyncio.wait_for(receiver.__anext__(), timeout=5)
                received.append(item)
                if isinstance(item, AudioSegmentEnd):
                    ends += 1
            end_indexes = [
                i for i, item in enumerate(received) if isinstance(item, AudioSegmentEnd)
            ]
            assert [received[i].interrupted for i in end_indexes] == [False, False]
            between = received[end_indexes[0] + 1 : end_indexes[1]]
            assert any(isinstance(i, rtc.AudioFrame) for i in between)
        finally:
            await receiver.aclose()

    asyncio.run(scenario())
