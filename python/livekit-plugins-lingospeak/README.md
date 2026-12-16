# livekit-plugins-lingospeak

LingoSpeak avatar plugin for LiveKit Agents - push speech audio in, get a
lip-synced talking avatar participant out, with synchronized video and speech
audio tracks.

## Install

Install from PyPI, with `livekit-api` for minting room tokens on your server:

```sh
pip install livekit-plugins-lingospeak livekit-api
```

Version requirement: the raw PCM, interruption and playback-event APIs
documented below (`push_pcm`, `clear()`, playback events, the audio-stream
constants) need plugin version 0.1.15 or later. That version is unreleased
at the time of writing and will ship in the next plugins release. The
latest published PyPI build (0.1.3) predates them, so those sections will
not run on it yet. The Agents quickstart below does run on 0.1.3.

As an alternative (for example, offline installs), install the older
`v0.1.0` wheel from the GitHub Release and verify its SHA-256 before
installing (hashes also recorded in `lingospeak-ai/docs/RELEASES.md` and
on the docs page <https://docs.lingospeak.ai/platforms/python>):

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

## Quickstart

Give your LiveKit voice agent a face: the avatar joins your room as its own
participant and publishes lip-synced video and voice. Your STT, LLM, TTS and
turn detection stay yours. The same quickstart is at
<https://docs.lingospeak.ai/platforms/livekit>.

Before you start: Python 3.11 or later, a LiveKit server or project, the
companion renderer program and an avatar package from the Install section
above, and your own voice providers.

### 1. Mint the avatar token on your server

Keep every API key and secret on your server. The browser never receives a
secret, and this package never mints a token, never reads a LiveKit API secret
and never logs a token value. Your server mints one publish-only token per
room for the avatar participant, and passes it to the plugin as config or as
`LIVEKIT_TOKEN`. Browsers join with a separate subscribe-only viewer token
your server mints for them.

```python
import os

from livekit import api


def mint_avatar_token(room_name: str) -> str:
    """Publish-only token for the avatar participant. Run this on your server."""
    grants = api.VideoGrants(
        room_join=True,
        room=room_name,
        can_publish=True,
        can_subscribe=False,
        # data stays on only so playback RPC replies reach the bound sender
        can_publish_data=True,
        can_publish_sources=["camera", "microphone"],
    )
    return (
        api.AccessToken(os.environ["LIVEKIT_API_KEY"], os.environ["LIVEKIT_API_SECRET"])
        .with_identity("lingospeak-avatar")
        .with_name("lingospeak-avatar")
        .with_grants(grants)
        .to_jwt()
    )
```

`livekit-api` provides `AccessToken` and `VideoGrants`
(`pip install livekit-api`). The minted identity above is the default
`lingospeak-avatar`; if you set a custom `LingospeakAvatarConfig.identity`,
mint the token with that same identity, or senders will address a
participant that never joins. The room URL and token come from
`LingospeakAvatarConfig(url=..., token=...)` or the `LIVEKIT_URL` and
`LIVEKIT_TOKEN` environment names. The avatar package path comes from
`LingospeakAvatarConfig(avatar_package=...)` or `LINGOSPEAK_AVATAR_PACKAGE`;
the shared encoder resource from `encoder_resource=` or
`LINGOSPEAK_ENCODER_RESOURCE`; the renderer program from `helper_binary=` or
`LINGOSPEAK_HELPER_BIN`.

### 2. Start the avatar beside your agent session

```python
import os

from livekit.agents import Agent, AgentSession, JobContext
from livekit.agents.voice.room_io import RoomOptions
from livekit.plugins.lingospeak import AvatarSession, LingospeakAvatarConfig


async def entrypoint(ctx: JobContext) -> None:
    await ctx.connect()
    room = ctx.room

    config = LingospeakAvatarConfig(
        avatar_package=os.environ["LINGOSPEAK_AVATAR_PACKAGE"],
        helper_binary=os.environ["LINGOSPEAK_HELPER_BIN"],
        url=os.environ["LIVEKIT_URL"],
        token=mint_avatar_token(room.name),  # from step 1, server-side only
    )
    avatar = AvatarSession(config)

    session = AgentSession(
        # ... your STT/LLM/TTS ...
    )
    # Stream the agent's speech to the avatar worker instead of publishing
    # it as a room audio track. Set this before session.start().
    session.output.audio = avatar.create_audio_output(room)
    await session.start(
        agent=Agent(instructions="You are a friendly assistant."),
        room=room,
        room_options=RoomOptions(audio_output=False),
    )
    await avatar.start(session, room)
    await avatar.wait_for_join()
```

Running outside a job (a local script against a loopback server), connect
your own `rtc.Room` with an agent token minted the same way, pass that room
where the example passes `ctx.room`, use `await session.start(agent=..., room=...)`
as above, and call `await avatar.aclose()` yourself at shutdown. Inside a
job, `aclose()` is registered for you at shutdown.

`AvatarSession.start` opens a second room connection for the avatar worker
and binds its audio to the agent that called `start()`: audio streams from
any other participant are ignored. The avatar joins publish-only as
`lingospeak-avatar` by default and publishes:

| Track | Content |
| --- | --- |
| `avatar_video` | H264 video, 512x512 at 25 fps |
| `avatar_audio` | Speech audio aligned to the video, at 48 kHz |

> **Warning** Play the voice once. The avatar publishes the synced voice
> itself. Do not also publish or play your agent's voice (a room audio
> track, a speaker stream, or a browser `<audio>` element), or listeners
> hear it twice. The wiring above prevents the double playback by
> construction: the agent's speech goes to the avatar over the data
> stream, and `RoomOptions(audio_output=False)` keeps the agent from
> publishing its own audio track.

Keep one avatar session per conversation, in one room. Start it when the
conversation starts and close it when the conversation ends.

### Interruptions and close

When the user interrupts, the framework clears the agent's audio output.
The plugin drops every queued frame and partial chunk, interrupts the
renderer, and ends the segment as interrupted, so no stale mouth motion
survives a barge-in. Programs that drive the avatar directly can interrupt
it themselves; see the Behavior section below and the Audio sources page in
the docs (<https://docs.lingospeak.ai/build/audio-sources>).

Call `await avatar.aclose()` when the conversation is over. It releases the
runner, generator, companion program and worker connection in that order,
the avatar leaves the room, and it is safe to call more than once. In a
hosted deployment that close also flushes the final usage interval, so
reporting stops when the session closes.

## Usage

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

`worker.start()` waits until the participant named by `sender_identity`
has joined the room, so in a single process connect that sender first (or
run `start()` as a task), and give the sender's token data publishing so
its `lk.clear_buffer` RPC and the avatar's playback RPC replies flow.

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
segment. The sample rate must stay constant within one segment; flush
before changing it, or the push is rejected. A segment longer than
`max_segment_seconds` (120 seconds by default) is interrupted rather
than fed without bound.

Runnable versions of every sample on the
[Audio sources guide](https://docs.lingospeak.ai/build/audio-sources)
live in [`examples/`](https://github.com/LingoSpeak/livekit-plugins-lingospeak/tree/main/python/livekit-plugins-lingospeak/examples)
in this package and run in `tests/test_examples.py` against the fake-room
harness.

### Customer playback (you play the voice)

Set `publish_audio=False` on `LingospeakAvatarConfig` when you play the
voice yourself. The avatar then publishes video only and never publishes
or captures its `avatar_audio` track, so the voice cannot play twice from
the avatar participant. Double playback is impossible by construction on
the avatar side: with publication and capture both closed, no copy of
the voice ever leaves the avatar participant, whatever the customer
sends it. That covers the avatar participant only. Playing the same
speech twice through your own side is still possible, so use exactly one
scheduled sink: your own player, driven by the schedule. The default
`AgentSession` audio output has no per-chunk timing input and is not a
supported sink in this mode. Do not also play the same speech through
another output, track, or device.

In this mode the generator, `AvatarSession`, and `AvatarWorker` emit a
`playback_scheduled` event per yielded speech frame. Each event carries
`play_at_ms` (absolute epoch milliseconds, scheduled `play_at_lead_ms`
before the frame, 200 ms by default), plus `segment_seq`, `frame_index`,
`sample_rate`, and `samples_per_frame` to slice your own audio buffer by.
Hand each slice to your player at its own `play_at_ms`. A `play_at_ms`
already in the past means play that chunk immediately: never drop a
chunk for lateness and never bunch catch-up chunks together, because
every chunk targets its own absolute time. When a segment is interrupted,
`playback_finished` carries `interrupted=True`: drop every unplayed
chunk of that segment and stop your sink. On a clean finish, play the
remaining scheduled tail, then finish.

Runnable examples live in
[`examples/customer_playback.py`](examples/customer_playback.py) and run
in `tests/test_examples.py`:

- `speak_pcm_scheduled(avatar, chunks, sample_rate, play, stop=...)` for
  `push_pcm` users. It pushes float mono PCM at one constant rate, cuts
  each scheduled slice from the buffered samples by `samples_per_frame`,
  and calls your non-blocking `play(slice, sample_rate, play_at_ms)`.
  `play` owns delaying the slice in your player until `play_at_ms`.
- `CustomerPlaybackAudioOutput(inner, play, sample_rate=..., stop=...)`
  for Agents users. It wraps the session audio output, forwards every
  frame to it byte for byte, buffers the int16 samples, and plays
  scheduled slices itself. Wire its `on_playback_scheduled` to the
  session's `playback_scheduled` event as the primary route: the
  session re-emits every accepted schedule there in both in-process and
  sender modes. In sender mode only, the inner output's `on_play_at`
  is an alternative route that bypasses the session event. Never wire
  both routes, and do not assign `on_play_at` in avatar-session mode,
  where the inner output receives no schedules, so that route is dead
  and also overwrites the session forwarding callback.

Hosted billing refuses the combination of `publish_audio=False` with
hosted billing, because hosted time is billed from played speech, which
the worker cannot observe in this mode.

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
  cleared. A sender outside Agents must register handlers for both RPC
  methods (`register_rpc_method`) before streaming, or these notifications
  fail in the receiver and are retried.
  cleared.
- Customer playback: in `publish_audio=False` mode the worker sends one
  `lingospeak.playback_scheduled` RPC per speech frame to the bound
  sender only. The payload carries `segment_seq`, `frame_index`,
  `play_at_ms`, `sample_rate`, and `samples_per_frame`. Python senders
  receive each accepted schedule through the validated sender output's
  `on_play_at` callback and through the session's `playback_scheduled`
  event. Schedules from any other participant are rejected, and a lost
  schedule shows up as a `frame_index` gap that the next absolute
  `play_at_ms` resyncs.
- Listening state: `set_state("idle" | "listening" | "thinking")` on the
  generator, `AvatarSession`, or `AvatarWorker`, or the
  `lingospeak.set_state` RPC from the bound sender only (plain state name
  payload; other callers and unknown states are rejected). In Agents mode
  the state is wired automatically: the user speaking means listening,
  the agent thinking means thinking, otherwise idle. The avatar never
  switches to listening while it is itself speaking; speech wins, and a
  listening request made during speech applies when the segment ends.
- Play-once: the avatar publishes the synced voice itself, so the sender
  must not also publish or play the same speech.

The contract names are exported from the package
(`AUDIO_STREAM_TOPIC`, `AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE`,
`AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE`, `RPC_CLEAR_BUFFER`,
`RPC_PLAYBACK_STARTED`, `RPC_PLAYBACK_FINISHED`, `RPC_SET_STATE`,
`RPC_PLAYBACK_SCHEDULED`).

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
  The four interruption names are distinct entry points to the same act:
  the framework runner hook `clear_buffer()` (returns nothing), the
  public `clear()` above (returns heard milliseconds), the wire RPC
  `lk.clear_buffer` from the bound sender, and the `interrupt_now`
  example wrapper around `clear()`.
- Avatar state: `set_state("idle" | "listening" | "thinking")` tells the
  avatar whether the user is speaking, the agent is thinking, or neither.
  In Agents mode `AvatarSession.start()` wires it automatically from the
  session's user and agent state events, and the bound sender can set it
  on the wire with the `lingospeak.set_state` RPC. Speech wins: the avatar
  never switches to listening while it is itself speaking.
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

Real-SFU two-agent test (`tests/test_real_sfu_two_agent.py`): starts a local
prebuilt `livekit-server` binary on 127.0.0.1 with a per-run throwaway key
pair, joins two agents plus the avatar runner in one room, and asserts that
only the bound agent's audio drives the avatar, the avatar token is
publish-only for media with the data permission the control RPCs need, and
no credential appears in participant metadata or attributes. The engine is
in-memory, so no companion renderer program or avatar package is needed.
The test skips cleanly when no server binary is present:

```sh
livekit-server --version   # or set LIVEKIT_SERVER_BIN=/path/to/livekit-server
.venv/bin/python -m pytest python/livekit-plugins-lingospeak/tests/test_real_sfu_two_agent.py -v
```

Locally the server uses a free port block inside 21400-21499. Pin the
signalling port with `LIVEKIT_SERVER_PORT` (for example `7880` in CI). To
run the test in CI, put a prebuilt server binary on `PATH` (or set
`LIVEKIT_SERVER_BIN`), install the package as above, and run the same
pytest command. A GitHub Actions step for a Linux runner:

```yaml
- name: Install the LiveKit server binary
  run: |
    curl -fsSLO https://github.com/livekit/livekit/releases/download/v1.14.0/livekit_1.14.0_linux_amd64.tar.gz
    tar -xzf livekit_1.14.0_linux_amd64.tar.gz livekit-server
    sudo install -m 0755 livekit-server /usr/local/bin/livekit-server
- name: Real-SFU two-agent test
  env:
    LIVEKIT_SERVER_PORT: "7880"
  run: .venv/bin/python -m pytest python/livekit-plugins-lingospeak/tests/test_real_sfu_two_agent.py -v
```

## License

MIT
