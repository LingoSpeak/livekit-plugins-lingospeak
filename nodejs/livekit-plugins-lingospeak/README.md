# @lingospeak/livekit-plugin-lingospeak (Node)

LingoSpeak avatar plugin for LiveKit Agents (Node): send the agent's speech
audio to the avatar and get a lip-synced talking avatar participant out, with
synchronized video and speech audio tracks.

This package draws nothing itself: it only sends speech to the Python
avatar worker
([`livekit-plugins-lingospeak`](https://github.com/LingoSpeak/livekit-plugins-lingospeak/tree/main/python/livekit-plugins-lingospeak)),
which draws the picture through a companion renderer program. That program is
tested on Linux x86_64 (Ubuntu 24.04 or Debian 13 and newer) and on Macs with
Apple silicon; on Intel Macs it is built but not tested; Linux ARM and Windows
are not supported.

Status: published to npm as
[`@lingospeak/livekit-plugin-lingospeak`](https://www.npmjs.com/package/@lingospeak/livekit-plugin-lingospeak).

## Install

```sh
npm install @lingospeak/livekit-plugin-lingospeak
```

Requires Node `>=22`. The package declares `@livekit/agents` (^1.11.0)
and `@livekit/rtc-node` (^1.2.4) as peer dependencies, so install them
beside it and your app and the plugin share one copy of each:

```sh
npm install @lingospeak/livekit-plugin-lingospeak @livekit/agents @livekit/rtc-node
```

The package is TypeScript strict, ESM (`type: module`).
To build from this repository instead, see Development below.

## Usage

```ts
import { AgentSession, Agent, initializeLogger } from "@livekit/agents";
import { LingospeakAvatarSession } from "@lingospeak/livekit-plugin-lingospeak";

initializeLogger({ pretty: true }); // once, before constructing sessions
const room = /* your connected @livekit/rtc-node Room */;
const avatar = new LingospeakAvatarSession({
  // No override needed for the Python worker: the default destination
  // identity is `lingospeak-avatar`, matching its published identity.
});
const session = new AgentSession({ /* ... your STT/LLM/TTS ... */ });
await avatar.start(session, room); // before session.start()
await session.start({ agent, room });
await avatar.waitForJoin();
```

`start()` calls `super.start(agentSession, room)` first, then assigns
`agentSession.output.audio` to a `DataStreamAudioOutput` for the avatar room,
matching the Node SDK's own avatar session pattern in `@livekit/agents`
1.11.0. Options:

| Option | Default | Meaning |
| --- | --- | --- |
| `destinationIdentity` | `lingospeak-avatar` | Remote avatar worker participant identity. Use `hosted-render-publisher` for a hosted-render deployment. |
| `sampleRate` | segment frames' own rate | Sample rate declared to the output constructor. |
| `waitPlaybackStart` | `true` | Defer the `playbackStarted` event until the worker signals that playback has started (real playout timing). Mirrors Python `LingospeakAvatarSession.create_audio_output`. |
| `waitRemoteTrack` | `TrackKind.KIND_VIDEO` | Remote track kind to wait for before streaming starts. Pass `null` to stream as soon as the participant joins. |
| `senderIdentity` | `undefined` | Preset identity for your room connection. A preset that differs from the room's local participant throws once that identity is known. |
| `maxSegmentSeconds` | `120` | Longest accepted segment in seconds. Audio past the cap is dropped unsent (a dropped push resolves rather than rejects). `0` disables the cap. |
| `onPlaybackScheduled` | none | Callback for customer-playback schedules. When omitted, accepted schedules are validated and dropped. |

Same-host deployments that must not use TLS TURN servers can build an
explicit RTC configuration from the server's advertised ICE list with
`nonTlsRtcConfig(iceServers)` (which keeps STUN and TURN over UDP or TCP
and drops every `turns:` URL) and pass it as `rtcConfig` when connecting
the room. Without this opt-in the room connects with no explicit RTC
configuration, so the advertised servers apply unchanged. Mirrors the
Python package's `non_tls_rtc_config` / `filter_non_tls_ice_servers`.
`filterNonTlsIceServers(iceServers)` returns just the filtered server
list.

`createAudioOutput(room)` builds the same `DataStreamAudioOutput` without
starting the session (mirrors Python `create_audio_output`). `audioOutput`
exposes the output wired by `start()`, or `null` before start / after
`aclose()`. `avatarIdentity` returns the destination identity and `provider`
returns `"lingospeak"`, per the base `AvatarSession` contract.

Disconnecting and rejoining (new room, new session) in the same Node process
is supported: each `start()` / `createAudioOutput(room)` registers the
playback RPC handlers on that room's local participant. In
`@livekit/agents` 1.11.0 the SDK registers those handlers only once per
process, so without per-room registration a rejoined session would stream
audio but never receive `playbackStarted` / `playbackFinished`.

The exported `parsePlaybackFinishedPayload` also stamps each finished payload
with receipt times (`receivedAtMs` wall clock and `monotonicMs` from
`performance.now()`), always from the local clocks: worker-stamped
`received_at_ms` / `monotonic_ms` wire fields are ignored. It returns `null`
for invalid payloads (unparseable JSON, a non-object document, or a
wrong-typed field), and the finished handler rejects those with `"reject"`
without emitting a finished event. A finite `playbackPosition` is clamped to
`[0, MAX_PLAYBACK_POSITION_SECONDS]` and `synchronizedTranscript` is truncated
to `MAX_SYNCHRONIZED_TRANSCRIPT_LENGTH` characters.

## Raw PCM

After `start()`, send raw PCM without an `AgentSession` TTS path:

```ts
await avatar.pushPcm(samples, sampleRate, { numChannels });
await avatar.flushSegment();
```

`pushPcm(samples, sampleRate, options?)` accepts `Int16Array`,
`Float32Array`, `Float64Array`, and `Uint8Array` little-endian int16
bytes (including `Buffer`). Float samples are clamped to [-1, 1] with
non-finite values converted to silence, then scaled to int16. Chunking
may split anywhere inside a segment: a trailing odd byte and a
trailing partial multi-channel frame carry to the next call and drop
at `flushSegment()`. `pushPcm` snapshots the sample buffer when it is
called, so the caller may reuse or mutate the buffer immediately
afterwards. The sample rate must be an integer between 1 and
384000 and must stay constant within a segment; call `flushSegment()`
before changing it. `numChannels` (default 1) must be 1 or 2, must
also stay constant within a segment, and is preserved on the wire.
Do not mix `pushPcm` with frames captured through
`agentSession.output.audio` inside the same segment: finish the
segment with `flushSegment()` before switching between raw PCM and
the framework audio path. This package does not resample on the sender:
the segment rate travels in the stream attributes and the avatar
worker resamples its published track. `pushPcm` before `start()`
rejects with a not-started error and captures nothing, as does a push
with an invalid rate, channel count, or sample type. Calls are
serialized in order, so `pushPcm` / `flushSegment` / `pushPcm` /
`flushSegment` can be pipelined without awaiting each call.

## Relation to the Python package

The Python package exposes both sides: `LingospeakAvatarSession` (sender plus
in-process worker), `LingospeakVideoGenerator`, `AvatarWorker` and
`run_avatar_worker` (standalone renderer). This Node package is sender-only,
because the Node Agents SDK has no equivalent local renderer surface here:
its `AvatarSession` base is the sender contract above, and rendering stays in
the Python worker process. The exported `AvatarSession` name is an alias for
`LingospeakAvatarSession`, mirroring the Python package's alias.

Differences from the Python sender, recorded rather than worked around:

- No `clearBufferTimeout` option in Node 1.11.0 (Python passes `None`). None
  is invented here.
- The Node base `start()` does not assign the audio output (the Python base
  does via `create_audio_output`). This subclass assigns it after
  `super.start()`.
- `waitForJoin()` waits for a video track publication from the destination
  participant (inherited base behavior).

## Compatibility

This package is published to npm on its own track: its version numbers
are independent of the Python package's and need not match it. Install
the current release of each package from its registry. The two
communicate over the wire contract in the
[Python README](https://github.com/LingoSpeak/livekit-plugins-lingospeak/blob/main/python/livekit-plugins-lingospeak/README.md#standalone-worker-audio-wire-contract)
(same stream topic and RPC names). From a checkout of this repository
the packages carry one shared, tested version.

## Credentials

This package never mints a token and never reads a LiveKit API secret. Join
the room with a token minted server-side (on your server, where the API
secret belongs) and pass the connected room to `start()`.

## Example

A runnable raw-PCM sender example is in
[`examples/avatar-sender.mjs`](examples/avatar-sender.mjs). It imports
the published package, so install that first, set `LIVEKIT_URL` and
`LIVEKIT_TOKEN` (a token minted server-side for a room where the avatar
worker participant is running), then run it from a directory where the
package is installed:

```sh
npm install @lingospeak/livekit-plugin-lingospeak
LIVEKIT_URL=wss://your-server.example LIVEKIT_TOKEN=... node examples/avatar-sender.mjs
```

The example connects a room, starts an avatar session, sends one short
silent PCM segment with `pushPcm()` / `flushSegment()`, and disconnects.
Replace the silent segment with your own audio, or use the
`AgentSession` usage above for the framework audio path.

## Development

```sh
npm install
npm run typecheck # tsc --noEmit, src + tests
npm test          # vitest run: tests against a fake Python-side receiver
npm run build     # tsc -> dist/ (src only)
npm pack --dry-run
```

The tarball allowlist is `dist`, `README.md` and `LICENSE` only (plus
`package.json`, which npm always includes). No `node_modules` and no model
assets ship in the tarball. In Node Agents 1.11.0 the `Room` type comes from
`@livekit/rtc-node`.

## License

MIT
