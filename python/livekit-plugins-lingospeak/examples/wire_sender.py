"""Raw byte-stream sender for pipelines that do not use LiveKit Agents.

One stream per reply segment, addressed to the avatar participant identity
only. Write each chunk as soon as it exists, and close the stream at the
end of the reply. Closing the stream ends the segment. Payloads are
little-endian int16 PCM bytes in any chunking. The `sample_rate` and
`num_channels` stream attributes are required and string-encoded.
"""

from __future__ import annotations

from collections.abc import AsyncIterable
from typing import Any

from livekit.plugins.lingospeak import (
    AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE,
    AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE,
    AUDIO_STREAM_TOPIC,
    RPC_CLEAR_BUFFER,
    RPC_PLAYBACK_FINISHED,
    RPC_PLAYBACK_STARTED,
)


async def stream_reply(
    room: Any,
    chunks: AsyncIterable[bytes],
    *,
    sample_rate: int,
    destination_identity: str,
    num_channels: int = 1,
) -> None:
    """Streams one reply segment to the avatar participant, then closes."""
    writer = await room.local_participant.stream_bytes(
        "lingospeak-audio",
        topic=AUDIO_STREAM_TOPIC,
        destination_identities=[destination_identity],
        attributes={
            AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE: str(sample_rate),
            AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE: str(num_channels),
        },
    )
    try:
        async for chunk in chunks:
            await writer.write(chunk)
    finally:
        await writer.aclose()


def register_playback_handlers(room: Any, on_started: Any, on_finished: Any) -> None:
    """Registers handlers for the avatar's playback RPCs. Call before streaming.

    A sender outside Agents must register both methods or the avatar's
    `lk.playback_started` / `lk.playback_finished` notifications fail in
    its receiver and are retried. The started handler receives an empty
    payload; the finished payload is JSON with `playback_position`
    seconds and `interrupted`.
    """
    room.local_participant.register_rpc_method(RPC_PLAYBACK_STARTED, on_started)
    room.local_participant.register_rpc_method(RPC_PLAYBACK_FINISHED, on_finished)


async def interrupt_reply(room: Any, *, destination_identity: str) -> str:
    """Interrupts the avatar segment by RPC from the bound sender."""
    return await room.local_participant.perform_rpc(
        destination_identity=destination_identity,
        method=RPC_CLEAR_BUFFER,
        payload="",
    )
