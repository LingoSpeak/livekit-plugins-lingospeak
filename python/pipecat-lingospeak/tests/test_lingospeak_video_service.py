"""Pipecat video service tests against a fake engine.

The fake engine follows the same protocol as the helper subprocess
contract used by `LingospeakVideoGenerator`, with small distinct-color
frames so channel order is observable. The service is driven through
Pipecat's own `run_test` pipeline harness, which exercises setup, frame
processing, and the end-of-pipeline stop path exactly as a real pipeline
does. No helper binary, avatar package, or network is involved.
"""

from __future__ import annotations

import asyncio
import math
from array import array
from collections import deque

import pytest
from pipecat.frames.frames import (
    InterruptionFrame,
    OutputImageRawFrame,
    SpeechOutputAudioRawFrame,
    TTSAudioRawFrame,
    TTSStoppedFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.tests.utils import SleepFrame, run_test

from livekit.plugins.lingospeak import LingospeakAvatarConfig, LingospeakVideoGenerator
from livekit.plugins.lingospeak._engine import STATE_IDLE, STATE_LISTENING, EngineFrame
from livekit.plugins.lingospeak._resample import float_to_int16_bytes

from lingospeak_pipecat import LingospeakVideoService, __version__
from lingospeak_pipecat.video import _bgra_to_rgb

WIDTH = 8
HEIGHT = 8
RATE = 16000
# One BGRA pixel with a distinct value per channel, so RGB conversion
# mistakes (wrong order, alpha kept) are visible byte for byte.
SPEECH_BGRA_PIXEL = bytes([10, 20, 30, 255])
IDLE_BGRA_PIXEL = bytes([1, 2, 3, 255])


class FakeEngine:
    """Each fed 40 ms chunk becomes one small frame in the pixel color."""

    def __init__(self) -> None:
        self.pending = array("f")
        self.rate = RATE
        self.flushed = False
        self.flush_count = 0
        self.interrupts = 0
        self.closes = 0
        self.states: list[int] = []
        self.helper_version = None
        self._replies: deque = deque()
        self._current: list | None = None

    def _current_reply(self) -> list:
        if self._current is None:
            self._current = [deque(), False]
            self._replies.append(self._current)
        return self._current

    def feed(self, samples: array, sample_rate: int) -> None:
        self.rate = sample_rate
        self.pending.extend(samples)
        chunk = int(self.rate * 0.04)
        reply = self._current_reply()
        while len(self.pending) >= chunk:
            piece = self.pending[:chunk]
            del self.pending[:chunk]
            reply[0].append(piece)

    def flush_tail(self) -> None:
        self.flushed = True
        self.flush_count += 1
        reply = self._current_reply()
        if self.pending:
            chunk = int(self.rate * 0.04)
            piece = self.pending[:]
            self.pending = array("f")
            piece.extend([0.0] * (chunk - len(piece)))
            reply[0].append(piece)
        reply[1] = True
        self._current = None

    def interrupt(self, presented=None) -> None:
        self.interrupts += 1
        self.pending = array("f")
        self.flushed = False
        self._replies.clear()
        self._current = None

    def pump_frames(self, presented=None) -> list[EngineFrame]:
        frames: list[EngineFrame] = []
        while self._replies:
            chunks, closed = self._replies[0]
            if not chunks:
                if closed:
                    self._replies.popleft()
                    continue
                break
            piece = chunks.popleft()
            ends = closed and not chunks
            frames.append(
                EngineFrame(
                    bgra=SPEECH_BGRA_PIXEL * (WIDTH * HEIGHT),
                    width=WIDTH,
                    height=HEIGHT,
                    audio_rate=self.rate,
                    audio=array("f", piece),
                    is_speech=any(abs(s) > 0.05 for s in piece),
                    ends_reply=ends,
                )
            )
            if ends:
                self._replies.popleft()
        if not self._replies:
            self.flushed = False
        return frames

    def idle_frame(self, presented=None) -> EngineFrame:
        return EngineFrame(
            bgra=IDLE_BGRA_PIXEL * (WIDTH * HEIGHT),
            width=WIDTH,
            height=HEIGHT,
            audio_rate=RATE,
            audio=array("f", [0.0] * int(RATE * 0.04)),
            idle=True,
        )

    def set_state(self, state_code: int) -> None:
        self.states.append(state_code)

    def close(self) -> None:
        self.closes += 1


def make_service(fake: FakeEngine) -> tuple[LingospeakVideoService, LingospeakVideoGenerator]:
    config = LingospeakAvatarConfig(
        avatar_package="unused",
        width=WIDTH,
        height=HEIGHT,
        audio_rate=RATE,
    )
    generator = LingospeakVideoGenerator(config, engine=fake)
    return LingospeakVideoService(generator=generator), generator


def tone_bytes(seconds: float, rate: int = RATE) -> bytes:
    total = int(rate * seconds)
    samples = array(
        "f",
        (0.3 * math.sin(2 * math.pi * 300 * i / rate) for i in range(total)),
    )
    return float_to_int16_bytes(samples)


def frames_of(frames, frame_type) -> list:
    return [f for f in frames if isinstance(f, frame_type)]


def test_bgra_to_rgb_exact_channel_order() -> None:
    bgra = bytes([10, 20, 30, 255, 40, 50, 60, 128])
    assert _bgra_to_rgb(bgra, 2, 1) == bytes([30, 20, 10, 60, 50, 40])


def test_bgra_to_rgb_rejects_wrong_size() -> None:
    with pytest.raises(ValueError, match="expected 8"):
        _bgra_to_rgb(b"\x00" * 7, 2, 1)


def test_version_matches_plugin_package() -> None:
    from livekit.plugins.lingospeak import __version__ as plugin_version

    assert __version__ == plugin_version


def test_tts_audio_in_avatar_video_and_voice_out() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        service, _generator = make_service(fake)
        sent = tone_bytes(0.2)

        down, _up = await run_test(
            service,
            frames_to_send=[
                TTSAudioRawFrame(audio=sent, sample_rate=RATE, num_channels=1),
                TTSStoppedFrame(),
                SleepFrame(sleep=0.6),
            ],
        )

        # The input frame was one 200 ms buffer. Downstream voice arrives as
        # 40 ms avatar chunks, so the input was consumed, not forwarded.
        voice = frames_of(down, TTSAudioRawFrame)
        assert voice
        assert all(len(f.audio) == int(RATE * 0.04) * 2 for f in voice)
        assert all(f.sample_rate == RATE and f.num_channels == 1 for f in voice)
        assert all(f.audio != sent for f in voice)

        # Speech and idle pictures both arrive, RGB-converted exactly.
        images = frames_of(down, OutputImageRawFrame)
        assert images
        assert all(f.size == (WIDTH, HEIGHT) and f.format == "RGB" for f in images)
        assert any(f.image == bytes([30, 20, 10]) * (WIDTH * HEIGHT) for f in images)
        assert any(f.image == bytes([3, 2, 1]) * (WIDTH * HEIGHT) for f in images)

        # The stop flushed the segment locally and was not passed on.
        assert fake.flush_count >= 1
        assert not frames_of(down, TTSStoppedFrame)

    asyncio.run(scenario())


def test_speech_stream_audio_comes_back_as_speech_stream() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        service, _generator = make_service(fake)

        down, _up = await run_test(
            service,
            frames_to_send=[
                SpeechOutputAudioRawFrame(
                    audio=tone_bytes(0.2), sample_rate=RATE, num_channels=1
                ),
                TTSStoppedFrame(),
                SleepFrame(sleep=0.6),
            ],
        )

        assert frames_of(down, SpeechOutputAudioRawFrame)
        assert not frames_of(down, TTSAudioRawFrame)

    asyncio.run(scenario())


def test_interruption_clears_reply_and_passes_on() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        service, _generator = make_service(fake)

        down, _up = await run_test(
            service,
            frames_to_send=[
                TTSAudioRawFrame(audio=tone_bytes(0.4), sample_rate=RATE, num_channels=1),
                SleepFrame(sleep=0.3),
                InterruptionFrame(),
                SleepFrame(sleep=0.3),
            ],
        )

        for _ in range(200):
            if fake.interrupts >= 1:
                break
            await asyncio.sleep(0.01)
        assert fake.interrupts >= 1
        # The interruption travels on so the output transport drops queued media.
        assert frames_of(down, InterruptionFrame)

    asyncio.run(scenario())


def test_user_speaking_frames_set_avatar_state_and_pass_on() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        service, _generator = make_service(fake)

        down, _up = await run_test(
            service,
            frames_to_send=[
                UserStartedSpeakingFrame(),
                UserStoppedSpeakingFrame(),
                SleepFrame(sleep=0.2),
            ],
        )

        assert frames_of(down, UserStartedSpeakingFrame)
        assert frames_of(down, UserStoppedSpeakingFrame)
        assert STATE_LISTENING in fake.states
        assert STATE_IDLE in fake.states

    asyncio.run(scenario())


def test_end_of_pipeline_closes_generator_once() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        service, _generator = make_service(fake)

        down, _up = await run_test(
            service,
            frames_to_send=[SleepFrame(sleep=0.2)],
        )
        assert frames_of(down, OutputImageRawFrame)
        assert fake.closes == 1

        # Cleanup after stop is a no-op and never double-closes the engine.
        await service.cleanup()
        assert fake.closes == 1

    asyncio.run(scenario())
