"""Real-helper voice integrity (voice-clock fix): every fed chunk presents
exactly once, in order, through the plugin with the real subprocess
helper - no duplicated, missing, or added (silence) voice samples.

Env-gated like the other real-helper tests: set LINGOSPEAK_HELPER_BIN
to a real helper binary and LINGOSPEAK_AVATAR_PACKAGES_DIR to a
directory holding {maria,arman,joon,kwame}.lsavatar. Skipped otherwise.

The fed clip encodes each 40 ms chunk with a distinct RMS level
(period-7 amplitude pattern over a continuous-phase 300 Hz tone), so
the presented chunk RMS sequence must match the fed sequence exactly:
a duplicated, dropped, shifted, or silenced chunk breaks the sequence.
"""
import asyncio
import math
import os
import statistics
from array import array

import pytest
from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd

from livekit.plugins.lingospeak import LingospeakAvatarConfig, LingospeakVideoGenerator
from livekit.plugins.lingospeak._engine import SubprocessEngine, _parse_version_tuple

RATE = 48000
CHUNK = RATE * 40 // 1000
CHUNKS = 860  # 34.4 s
LEVELS = [0.10 + 0.2 * (i % 7) / 6 for i in range(7)]
AVATARS = ("maria", "arman", "joon", "kwame")
RUNS = 5


def _clip() -> array:
    samples = array("f")
    for index in range(CHUNKS):
        amp = LEVELS[index % 7]
        start = index * CHUNK
        samples.extend(
            amp * math.sin(2 * math.pi * 300 * (start + i) / RATE)
            for i in range(CHUNK)
        )
    return samples


def _chunk_levels(samples: array) -> list[int]:
    """Nearest fed level index per 40 ms chunk, by RMS."""
    levels = []
    for start in range(0, len(samples) - CHUNK + 1, CHUNK):
        piece = samples[start : start + CHUNK]
        rms = math.sqrt(sum(v * v for v in piece) / CHUNK)
        levels.append(min(range(7), key=lambda k: abs(rms - LEVELS[k] / math.sqrt(2))))
    return levels


def _generator(binary: str, package: str) -> LingospeakVideoGenerator:
    encoder = os.environ.get("LINGOSPEAK_ENCODER_RESOURCE")
    engine = SubprocessEngine(
        binary, package, encoder_resource=encoder, startup_timeout=60
    )
    parsed = _parse_version_tuple(engine.helper_version)
    assert parsed is not None and parsed >= (0, 2, 8), (
        f"helper version {engine.helper_version!r} too old for this test"
    )
    config = LingospeakAvatarConfig(
        avatar_package=package, helper_binary=binary, fps=1000.0
    )
    return LingospeakVideoGenerator(config, engine=engine)


async def _collect(gen, until_end: bool = True) -> list:
    items = []
    agen = gen.__aiter__()
    try:
        while True:
            item = await asyncio.wait_for(agen.__anext__(), timeout=120)
            items.append(item)
            if until_end and isinstance(item, AudioSegmentEnd):
                return items
    finally:
        pass


def _audio_samples(items: list) -> array:
    out = array("f")
    voice = [item for item in items if isinstance(item, rtc.AudioFrame)]
    # The helper draws a closing fade after the last fed chunk; its
    # silent frames follow the voice and are not part of it.
    while voice and not any(voice[-1].data):
        voice.pop()
    for item in voice:
        assert any(item.data), "silent audio frame yielded inside a reply"
        data = array("h")
        data.frombytes(bytes(item.data))
        out.extend(v / 32768.0 for v in data)
    return out


def _run_clip(binary: str, package: str) -> None:
    async def scenario() -> tuple[list, list]:
        gen = _generator(binary, package)
        finished: list = []
        gen.on("playback_finished", finished.append)
        try:
            producer = asyncio.create_task(_produce(gen))
            items = await _collect(gen)
            await producer
            return items, finished
        finally:
            await gen.aclose()

    async def _produce(gen) -> None:
        await gen.push_pcm(_clip(), RATE)
        await gen.flush_segment()

    items, finished = asyncio.run(scenario())
    assert items[-1].interrupted is False
    presented = _audio_samples(items)
    got = _chunk_levels(presented)
    want = [i % 7 for i in range(CHUNKS)]
    assert got == want, (
        f"presented chunk levels diverge at "
        f"{next((i for i, (g, w) in enumerate(zip(got, want)) if g != w), None)}: "
        f"got {len(got)} chunks, want {CHUNKS}"
    )
    assert len(finished) == 1
    # Playback position also counts the closing fade's frames.
    fade = sum(isinstance(i, rtc.AudioFrame) for i in items) - CHUNKS
    assert abs(finished[0].playback_position - (CHUNKS + fade) * 0.04) < 0.041


def _run_interrupt(binary: str, package: str) -> None:
    async def scenario() -> tuple[list, list, list]:
        gen = _generator(binary, package)
        finished: list = []
        gen.on("playback_finished", finished.append)
        agen = gen.__aiter__()
        received: list = []

        async def consume() -> None:
            end_at = None
            async for item in agen:
                received.append(item)
                if isinstance(item, AudioSegmentEnd):
                    end_at = len(received)
                elif end_at is not None and len(received) >= end_at + 10:
                    return

        consumer = asyncio.create_task(consume())
        try:
            producer = asyncio.create_task(_produce(gen))
            deadline = asyncio.get_event_loop().time() + 60
            while (
                sum(1 for i in received if isinstance(i, rtc.AudioFrame)) < 50
                and asyncio.get_event_loop().time() < deadline
            ):
                await asyncio.sleep(0.02)
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)
            gen.clear_buffer()
            await asyncio.wait_for(consumer, timeout=30)
            return received, finished, []
        finally:
            await gen.aclose()
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)

    async def _produce(gen) -> None:
        await gen.push_pcm(_clip(), RATE)
        await gen.flush_segment()

    received, finished, _ = asyncio.run(scenario())
    ends = [i for i, item in enumerate(received) if isinstance(item, AudioSegmentEnd)]
    assert len(ends) == 1 and received[ends[0]].interrupted is True
    before_end = received[: ends[0]]
    audio_before = [i for i in before_end if isinstance(i, rtc.AudioFrame)]
    assert audio_before, "no voice presented before interrupt"
    # Nothing stale presents after the interrupted end: no audio at all.
    assert not any(
        isinstance(i, rtc.AudioFrame) for i in received[ends[0] + 1 :]
    ), "audio presented after interrupted segment end"
    assert len(finished) == 1 and finished[0].interrupted is True
    # Heard time is exact: one 40 ms chunk per presented audio frame.
    assert abs(
        finished[0].playback_position - len(audio_before) * 0.04
    ) < 0.041, (finished[0].playback_position, len(audio_before))


def test_real_helper_voice_exactly_once_per_avatar():
    binary = os.environ.get("LINGOSPEAK_HELPER_BIN")
    packages_dir = os.environ.get("LINGOSPEAK_AVATAR_PACKAGES_DIR")
    if not binary or not packages_dir:
        pytest.skip(
            "LINGOSPEAK_HELPER_BIN / LINGOSPEAK_AVATAR_PACKAGES_DIR not set"
        )
    for avatar in AVATARS:
        package = os.path.join(packages_dir, f"{avatar}.lsavatar")
        if not os.path.exists(package):
            pytest.skip(f"avatar package missing: {package}")
        for _run in range(RUNS):
            _run_clip(binary, package)
        _run_interrupt(binary, package)
