# livekit-plugins-lingospeak

LingoSpeak avatar plugin for LiveKit Agents - push speech audio in, get a
lip-synced talking avatar participant out, with synchronized video and speech
audio tracks.

## Install

Install from PyPI, with `livekit-api` for minting room tokens on your server:

```sh
pip install livekit-plugins-lingospeak livekit-api
```

Requires Python 3.11 to 3.14, and a LiveKit Agents version in the
supported range (`livekit-agents` 1.9.2 or later, below version 2; the
`livekit` package 1.2.1 or later, below version 2). pip installs
compatible versions with the plugin, or keeps the versions your own
agent stack already uses when they are in range.
A companion renderer program is installed separately and pointed to by
config; this package never downloads or embeds it.

The two Python packages (`livekit-plugins-lingospeak` and
`pipecat-lingospeak`) are published together under one version, so
install them at matching versions. The install above resolves the
current release from PyPI.

### Companion renderer program

This package does not include the program that renders the avatar.
Install it separately for your platform: download a renderer tarball
(macOS universal or Linux x86_64) from this repository's
[releases page](https://github.com/LingoSpeak/livekit-plugins-lingospeak/releases).
The helper tarballs are attached to release v0.3.0 (helper 0.2.73,
with SHA256SUMS); they are verified to run with plugin 0.3.16.
Verify the download against the sums, and point the plugin at it with
`LingospeakAvatarConfig(helper_binary=...)`, the
`LINGOSPEAK_HELPER_BIN` environment variable, or by putting the program on
`PATH`.

The renderer program is tested on Linux x86_64 (Ubuntu 24.04 or Debian 13 and
newer) and on Macs with Apple silicon. On Intel Macs it is built but not
tested. Linux ARM and Windows are not supported.

## Quickstart

Give your LiveKit voice agent a face: the avatar joins your room as its own
participant and publishes lip-synced video and voice. Your STT, LLM, TTS and
turn detection stay yours. The same quickstart is at
<https://docs.lingospeak.ai/platforms/livekit>.

Before you start: Python 3.11 to 3.14, a LiveKit server or project, the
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

The published avatar video encoding defaults to a 2.5 Mbps bitrate cap
at the configured video fps (30 when unset) and a maintain-resolution
degradation preference, so bandwidth adaptation lands on framerate and
quantisation instead of scaling the picture down. A deployment can
override each setting independently with
`LINGOSPEAK_AVATAR_VIDEO_MAX_BITRATE` (bits per second),
`LINGOSPEAK_AVATAR_VIDEO_MAX_FRAMERATE` (frames per second), and
`LINGOSPEAK_AVATAR_VIDEO_DEGRADATION_PREFERENCE` (`balanced`,
`maintain-framerate`, `maintain-resolution`, or
`maintain-framerate-and-resolution`). Unset variables keep the
defaults; a set but invalid value fails startup with a named error.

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
| `avatar_video` | H264 video, 512x512 at 25 fps by default |
| `avatar_audio` | Speech audio aligned to the video, at 48 kHz by default |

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

`worker.start()` joins the room and starts accepting streams from the
participant named by `sender_identity`; that sender may join before or
after `start()` returns. Give the sender's token data publishing so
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
by averaging). Samples are buffered into 40 ms chunks at the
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
in this package.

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
`play_at_ms` (absolute epoch milliseconds): the frame's presented-audio
time minus `play_at_lead_ms` (200 ms by default), where presented-audio
time is the yield time plus the same presentation audio hold applied to
published audio, so your audio stays in sync with the held video exactly
as published audio does. Plus `segment_seq`, `frame_index`,
`sample_rate`, and `samples_per_frame` to slice your own audio buffer
by. Hand each slice to your player at its own `play_at_ms`. A
`play_at_ms` already in the past means play that chunk immediately:
never drop a chunk for lateness and never bunch catch-up chunks
together, because every chunk targets its own absolute time. When a
segment is interrupted, `playback_finished` carries
`interrupted=True`: drop every unplayed chunk of that segment and stop
your sink. On a clean finish, play the remaining scheduled tail, then
finish.

Runnable examples live in
[`examples/customer_playback.py`](examples/customer_playback.py):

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

### Server-started avatar (REST)

A server can start a session with one call and hand the joining
material to the customer, with no Agents framework on the customer side:

1. Create the session from your server with your API key
   (`POST /v1/avatar-sessions`, with an `Idempotency-Key` header and a
   body carrying `install_id`, `avatar_id`, the selected avatar kind, and
   `sdk` (`name`, `version`, `platform`, `os_version`)). The response
   carries the room name, the room URL, and a sender token for the
   bound sender identity. The worker token and lease material never
   reach the customer.

   Use `avatar_id` `maria`. An avatar that is still coming soon is
   refused with HTTP 409 and error code `avatar_coming_soon`; no session
   is created and nothing is charged. Do not retry: show the error's
   `message` to your user or raise it as is.
2. Join the room with that sender token. The sender grant set is
   `canPublishData` true, track publish false, and subscribe false, so
   the sender publishes and subscribes to no tracks and rides the data
   channel only.
3. Register both playback handlers (`lk.playback_started` and
   `lk.playback_finished`) before streaming, then stream each reply to
   destination identity `lingospeak-avatar` following the wire
   contract above.
4. End the session with `POST /v1/sessions/{id}/end` (body carrying
   `install_id`) when the conversation is over.

## Behavior

- Incoming segments are fed to the renderer in 40 ms chunks at the segment's own
  rate; the renderer aligns each 40 ms video frame with that frame's slice of the
  reply audio. Published speech audio is that aligned audio, resampled to 48 kHz.
- Between segments the worker publishes idle frames (the film as filmed,
  at rest) at 25 fps with no audio track content.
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
  runs ahead of the publisher, a pumped batch larger than the cap waits pending
  and meters in as the queue drains, so no speech frame is dropped to make
  room and A/V sync is kept.
- Close is deterministic: runner, generator, companion program and room
  connection are released in that order, and `aclose()` is idempotent.
- Debug frame tap (development only, off by default): when the
  `LSW_DEBUG_FRAME_TAP_DIR` environment variable names a folder, each
  generator also copies every video and audio frame it is about to hand to
  the publisher into a fresh subfolder of that folder, losslessly:
  `video.bin` holds zlib-compressed I420 video payloads, `audio.pcm` holds
  raw int16 audio, `index.jsonl` indexes each frame with its sequence,
  wall-clock and monotonic handoff timestamps and a SHA-256 of the
  uncompressed payload, and `manifest.json` records counts and drops.
  `LSW_DEBUG_FRAME_TAP_MAX_BYTES` overrides the hard per-session cap
  (2 GiB by default); reaching the cap, a full tap queue or a disk error
  drops tap records and logs once, never affecting publishing. With the
  variable unset there is no tap object and nothing is written. The same
  opt-in is available per generator as `frame_tap_dir=`.

## API

Exported from `livekit.plugins.lingospeak` (the package `__all__`, plus
`__version__`):

| Name | Kind | What it is |
| --- | --- | --- |
| `AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE` | Constant | Stream attribute carrying the channel count (`num_channels`) |
| `AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE` | Constant | Stream attribute carrying the sample rate (`sample_rate`) |
| `AUDIO_STREAM_TOPIC` | Constant | Byte-stream topic, one stream per reply segment (`lk.audio_stream`) |
| `AvatarState` | Type alias | `"idle" \| "listening" \| "thinking"` avatar states |
| `AvatarSession` | Alias | `LingospeakAvatarSession` under its short name |
| `AvatarWorker` | Class | Standalone avatar participant for one room, apart from any agent session |
| `HostedLease` | Class | One hosted lease claim: identity, fencing epoch/fence, and budget expiry |
| `HttpServiceReporter` | Class | Reports meter intervals and lease renewals to the billing service, retaining pending intervals for retry |
| `IntervalReporter` | Protocol | Contract for reporting meter intervals and renewing leases |
| `LeaseGuard` | Class | Tracks lease validity against a monotonic deadline and fires the stop callback once |
| `LingospeakAvatarConfig` | Class | All avatar configuration: paths, room connection, published tracks, listening-state and hosted-metering inputs |
| `LingospeakAvatarSession` | Class | In-process avatar session: joins the agent's room as its own participant and publishes the avatar tracks |
| `LingospeakVideoGenerator` | Class | Push speech audio or raw PCM in, iterate synchronized video and audio frames out |
| `MeterInterval` | Class | One metered usage interval envelope |
| `MeteringSession` | Class | Owns the interval accumulator, the reporter task, and the renewal watchdog |
| `PlaybackFinishedEvent` | Event | A segment ended: `playback_position` seconds and `interrupted` |
| `PlaybackScheduledEvent` | Class | One-frame customer-playback schedule: `play_at_ms`, `segment_seq`, `frame_index`, `sample_rate`, `samples_per_frame` |
| `PlaybackStartedEvent` | Event | A segment's first frame played |
| `RPC_CLEAR_BUFFER` | Constant | Interruption RPC name (`lk.clear_buffer`) |
| `RPC_PLAYBACK_FINISHED` | Constant | Segment-finished RPC name (`lk.playback_finished`) |
| `RPC_PLAYBACK_SCHEDULED` | Constant | Per-frame schedule RPC name (`lingospeak.playback_scheduled`) |
| `RPC_PLAYBACK_STARTED` | Constant | Segment-started RPC name (`lk.playback_started`) |
| `RPC_SET_STATE` | Constant | Listening-state RPC name (`lingospeak.set_state`) |
| `NullReporter` | Class | Reporter that acknowledges every interval and never renews |
| `ReportOutcome` | Class | One report attempt's outcome: `ack`, `retry`, or `stop`, plus any returned lease |
| `StopReason` | Enum | Why hosted metering stopped |
| `filter_non_tls_ice_servers` | Function | Returns ICE servers with every TLS TURN (`turns:`) URL removed, keeping STUN and TURN over UDP or TCP |
| `non_tls_rtc_config` | Function | Builds an RTC configuration from ICE servers with TLS TURN excluded |
| `run_avatar_worker` | Function | Runs one `AvatarWorker` until its room disconnects, then releases everything |
| `__version__` | Constant | Package version string |

Also exported, from their submodules: `LeaseRejected`, `IntervalAccumulator`,
`METER_ENVELOPE_V2`, `USER_AGENT`, `path_digest` and `sha256_digest` from
`livekit.plugins.lingospeak.metering`, and `PcmSamples` (the accepted
`push_pcm` buffer types) from `livekit.plugins.lingospeak.avatar`.

## Companion renderer program

The renderer runs as a separate companion program, installed separately
and pointed to by config. This package never downloads or embeds it.
See the Install section above for how to install it and select it.

## License

MIT
