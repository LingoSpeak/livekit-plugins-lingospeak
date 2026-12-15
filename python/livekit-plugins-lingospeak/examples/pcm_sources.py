"""Reply audio sources that need no `AgentSession`: raw PCM, WAV files, and
the reply speech a customer's own microphone pipeline produces.

Every function takes a started avatar. `push_pcm` accepts little-endian
int16 bytes, `bytearray`, or `memoryview`, `array` buffers of type `h`,
`f`, or `d`, and numpy-like int16, float32, or float64 buffers. Pass
`num_channels` above 1 to downmix by averaging. Any positive sample rate
works. Samples are buffered into 40 ms chunks at the segment rate and the
published voice is resampled to the configured output rate (48 kHz by
default). Call `flush_segment` at the end of each reply.
"""

from __future__ import annotations

import wave
from collections.abc import AsyncIterable
from pathlib import Path
from typing import Any


async def speak_pcm(
    avatar: Any,
    chunks: AsyncIterable[Any],
    sample_rate: int,
    *,
    num_channels: int = 1,
) -> None:
    """Pushes each chunk as soon as it exists, then flushes the segment.

    If the chunk iterable (or a push) raises mid-reply, the segment is
    interrupted with `clear()` before the error propagates, so it never
    dangles open into the next reply.
    """
    try:
        async for chunk in chunks:
            await avatar.push_pcm(chunk, sample_rate, num_channels=num_channels)
    except BaseException:
        avatar.clear()
        raise
    await avatar.flush_segment()


async def speak_wav(avatar: Any, path: str | Path) -> None:
    """Streams a 16-bit PCM WAV file to the avatar, chunk by chunk."""
    with wave.open(str(path), "rb") as wav:
        if wav.getsampwidth() != 2:
            raise ValueError("WAV files must be 16-bit PCM (sample width 2)")
        frames_per_chunk = max(1, wav.getframerate() // 10)
        try:
            while True:
                data = wav.readframes(frames_per_chunk)
                if not data:
                    break
                await avatar.push_pcm(
                    data,
                    wav.getframerate(),
                    num_channels=wav.getnchannels(),
                )
        except BaseException:
            avatar.clear()
            raise
    await avatar.flush_segment()


async def speak_reply(
    avatar: Any,
    tts_chunks: AsyncIterable[Any],
    sample_rate: int,
) -> None:
    """Speaks the reply speech from your own voice pipeline.

    Your microphone audio never goes to the avatar. Your pipeline hears the
    person, transcribes, decides the reply, synthesizes it, and only the
    synthesized reply PCM reaches this function.

    If the iterable (or a push) raises mid-reply, the segment is
    interrupted with `clear()` before the error propagates.
    """
    try:
        async for chunk in tts_chunks:
            await avatar.push_pcm(chunk, sample_rate)
    except BaseException:
        avatar.clear()
        raise
    await avatar.flush_segment()


def watch_playback(avatar: Any, log: list) -> None:
    """Records playback events. Finished events carry position and outcome."""
    avatar.on("playback_started", lambda event: log.append(("started", event)))
    avatar.on(
        "playback_finished",
        lambda event: log.append(
            ("finished", event.playback_position, event.interrupted)
        ),
    )


def interrupt_now(avatar: Any) -> int:
    """Interrupts the current segment and returns the heard milliseconds."""
    return avatar.clear()
