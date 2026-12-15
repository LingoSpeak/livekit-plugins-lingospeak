# livekit-plugins-lingospeak

LingoSpeak avatar plugin for LiveKit Agents - push speech audio in, get a
lip-synced talking avatar participant out, with synchronized video and speech
audio tracks.

## Install

Install version 0.1.3 from PyPI:

```sh
pip install livekit-plugins-lingospeak==0.1.3
```

As an alternative (for example, offline installs), install the same `v0.1.0`
wheel from the GitHub Release and verify its SHA-256 before installing
(hashes also recorded in `lingospeak-ai/docs/RELEASES.md` and on the docs
page <https://docs.lingospeak.ai/platforms/python>):

```sh
curl -LO https://github.com/LingoSpeak/livekit-plugins-lingospeak/releases/download/v0.1.0/livekit_plugins_lingospeak-0.1.0-py3-none-any.whl
shasum -a 256 livekit_plugins_lingospeak-0.1.0-py3-none-any.whl
# expected: 4e48f8eef2b77a5db9f811dbe4aade2ba3256459f1eb3774f010850c8ead816c
pip install ./livekit_plugins_lingospeak-0.1.0-py3-none-any.whl
```

The wheel is pure Python and pins `livekit-agents==1.9.2` and `livekit==1.2.1`.
A companion renderer program is installed separately and pointed to by
config; this package never downloads or embeds it.

### Companion renderer program (macOS download)

On macOS, install the universal (arm64 + x86_64) companion renderer program
from the GitHub `v0.1.0` Release and verify its SHA-256 before extracting it:

```sh
curl -LO https://github.com/LingoSpeak/livekit-plugins-lingospeak/releases/download/v0.1.0/lingospeak-avatar-helper-0.1.0-macos-universal.tar.gz
shasum -a 256 lingospeak-avatar-helper-0.1.0-macos-universal.tar.gz
# expected: 1346c20ddddb3d2f4ce080f0b87f08509ecdb91ade45dba3a997de953ca49274
tar -xzf lingospeak-avatar-helper-0.1.0-macos-universal.tar.gz
export LINGOSPEAK_HELPER_BIN="$PWD/lingospeak-avatar-helper"
```

The download contains a single companion renderer program. Point the
plugin at it with `LingospeakAvatarConfig(helper_binary=...)`, the
`LINGOSPEAK_HELPER_BIN` environment variable, or by putting the program on
`PATH`.

As an alternative, build the companion renderer program from source in the
runtime repository:

```sh
git clone https://github.com/LingoSpeak/lingospeak-runtime
cd lingospeak-runtime
cargo build --release -p lingospeak-avatar --bin lingospeak-avatar-helper --features onnx
# binary: target/release/lingospeak-avatar-helper
```

## Usage

Tokens are minted server-side (in lingospeak-web, where the API secret belongs)
and passed to this plugin as session config. This package never mints a token,
never reads a LiveKit API secret, and never logs a token value. The room URL and
token come from `LingospeakAvatarConfig(url=..., token=...)` or the `LIVEKIT_URL`
and `LIVEKIT_TOKEN` environment names. The avatar package path comes from
`LingospeakAvatarConfig(avatar_package=...)` or `LINGOSPEAK_AVATAR_PACKAGE`; the
shared encoder resource from `encoder_resource=` or `LINGOSPEAK_ENCODER_RESOURCE`.

### With an AgentSession (in-process)

```python
from livekit.agents import AgentSession
from livekit.plugins.lingospeak import AvatarSession, LingospeakAvatarConfig

config = LingospeakAvatarConfig(
    avatar_package="/path/to/avatar-package.lsavatar",
    url="wss://rtc.example.com",          # minted server-side, passed in
    token="<room token for the avatar worker identity>",
)
avatar = AvatarSession(config)
session = AgentSession(
    # ... your STT/LLM/TTS ...
)
session.output.audio = avatar.create_audio_output(room)
await session.start(agent, room=room)
await avatar.start(session, room=room)
await avatar.wait_for_join()
```

`AvatarSession.start` opens a second room connection for the avatar worker,
receives the agent's TTS segments over the LiveKit data stream on that
connection, and publishes tracks named `avatar_video` (H264, 512x512 at 25 fps)
and `avatar_audio` (48 kHz speech) from the worker participant
(`lingospeak-avatar` by default). Call `await avatar.aclose()` at shutdown; it
 releases the runner, generator, companion program and worker connection.

### Standalone worker (avatar apart from the agent)

```python
import asyncio
from livekit.plugins.lingospeak import AvatarWorker, LingospeakAvatarConfig

async def main() -> None:
    worker = AvatarWorker(
        LingospeakAvatarConfig(
            avatar_package="/path/to/avatar-package.lsavatar",
            sender_identity="<the agent participant identity bound to this avatar>",
        )
    )
    await worker.start(url="wss://rtc.example.com", token="<server-minted token>")
    try:
        await worker.wait_closed()
    finally:
        await worker.aclose()

asyncio.run(main())
```

The agent side streams TTS audio with the framework's
`DataStreamAudioOutput(room=agent_room, destination_identity="lingospeak-avatar")`.

## Raw PCM (no AgentSession)

On a `LingospeakVideoGenerator`, `LingospeakAvatarSession`, or started
`AvatarWorker`, push raw PCM directly and flush at the end of each reply:

```python
await avatar.push_pcm(pcm_bytes_or_floats, sample_rate)  # any rate, any chunking
await avatar.flush_segment()
```

`samples` may be little-endian int16 bytes (or `bytearray` /
`memoryview`), an `array` of `h`, `f`, or `d`, or a numpy-like
int16/float32/float64 buffer, mono by default (`num_channels=` downmixes
by averaging). Samples are buffered into 40 ms engine chunks at the
segment rate and the published voice is resampled to the configured
output rate. `flush_segment()` matches a clean `AudioSegmentEnd`: it
flushes the buffered tail and ends the segment after the last frame.
Do not mix `push_pcm` and the Agents data-stream path inside one
segment.

Runnable versions of every sample on the
[Audio sources guide](https://docs.lingospeak.ai/build/audio-sources)
live in [`examples/`](examples/) in this package and run in
`tests/test_examples.py` against the fake-room harness.

## Standalone-worker audio wire contract

A sender that is not using the Agents path streams one reply segment at a
time to the avatar worker participant. The frozen contract (also in the
`avatar.py` module docstring) is:

- Byte streams on topic `lk.audio_stream`, addressed to the avatar worker
  participant identity only. Closing the stream ends the segment.
- Stream attributes `sample_rate` and `num_channels` (string-encoded
  integers) are required. The payload is little-endian int16 PCM bytes in
  any chunking.
- The worker accepts audio only from its bound sender identity
  (`LingospeakAvatarConfig.sender_identity`): the `start()`-calling agent
  in Agents mode, the claim-bound identity in hosted mode. Audio streams
  from other participants are ignored. A standalone worker refuses to start
  with `sender_identity` unset; Agents mode binds to the agent that calls
  `start()` and rejects a preset identity that does not match it.
- Interruption is the `lk.clear_buffer` RPC from the bound sender to the
  avatar participant. It discards the rest of the open stream and every
  queued frame, interrupts the renderer, and ends the segment as
  interrupted. Calls from any other participant are rejected.
- The worker notifies only the bound sender: `lk.playback_started` when
  the first audio frame of a segment plays, and `lk.playback_finished`
  (with `playback_position` seconds and `interrupted`) when it ends or is
  cleared.
- Play-once: the avatar publishes the synced voice itself, so the sender
  must not also publish or play the same speech.

The contract names are exported from the package
(`AUDIO_STREAM_TOPIC`, `AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE`,
`AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE`, `RPC_CLEAR_BUFFER`,
`RPC_PLAYBACK_STARTED`, `RPC_PLAYBACK_FINISHED`).

## Behavior

- Incoming segments are fed to the renderer in 40 ms chunks at the segment's own
  rate; the renderer aligns each 40 ms video frame with that frame's slice of the
  reply audio. Published speech audio is that aligned audio, resampled to 48 kHz.
- Between segments the worker publishes idle animation (the avatar at rest) at
  25 fps with no audio track content.
- An interruption drops every queued frame and partial chunk, interrupts the
  renderer, and emits an interrupted segment end. No stale mouth motion survives it.
- `clear()` (on the generator, session, or worker) interrupts the same way
  and returns the heard milliseconds of the interrupted segment: speech
  frames already yielded, 40 ms each. It returns 0 with no segment active.
- Playback events: `playback_started` fires on a segment's first yielded
  frame and `playback_finished` (`playback_position` seconds, `interrupted`)
  when the segment ends or is cleared. Subscribe with `.on(...)` on the
  generator, `AvatarSession`, or `AvatarWorker`. The bound sender also
  receives these as the `lk.playback_started` / `lk.playback_finished`
  RPCs described in the wire contract above.
- Queues are bounded (125 frames, five seconds, by default). When the renderer
  runs ahead of the publisher the oldest frame pair is dropped, video and its
  aligned audio together, so A/V sync is kept.
- Close is deterministic: runner, generator, companion program and room
  connection are released in that order, and `aclose()` is idempotent.

## Companion renderer program

The renderer runs as a separate companion program, installed separately
and pointed to by config. This package never downloads or embeds it.
See the Install section above for how to install it and select it.

## Development

```sh
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python pytest build twine
uv pip install --python .venv/bin/python -e python/livekit-plugins-lingospeak
python -m pytest python/livekit-plugins-lingospeak/tests/test_unit.py
```

Live integration against a real SFU is manual (it needs server-minted
credentials in the environment and deletes its own rooms afterwards):

```sh
LINGOSPEAK_AVATAR_PACKAGE=/path/to/avatar-package.lsavatar \
LINGOSPEAK_HELPER_BIN=/path/to/lingospeak-avatar-helper \
  .venv/bin/python python/livekit-plugins-lingospeak/tests/live_integration.py
```

Pass `--jsonl PATH` to also write one v2 envelope JSON line per scenario
result (run/scenario/helper/avatar digests plus the subscriber's last video
frame sequence and monotonic timestamp); `--run-id` overrides the derived
run id. Results still print as JSON on stdout.

Required environment for the live script: `LIVEKIT_URL` (or pass `--url`),
`LSW_LIVEKIT_AGENT_API_KEY` and `LSW_LIVEKIT_AGENT_API_SECRET` to mint the worker,
agent and subscriber tokens in-process, plus `LSW_LIVEKIT_API_KEY` and
`LSW_LIVEKIT_API_SECRET` for the room-delete API call. Values are never printed.

## License

MIT
