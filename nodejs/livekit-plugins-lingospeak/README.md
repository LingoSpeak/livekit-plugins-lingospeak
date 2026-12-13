# @lingospeak/livekit-plugin-lingospeak (Node)

Node sender for the LingoSpeak LiveKit Agents avatar plugin. It wires an
`AgentSession`'s audio output to the remote avatar worker over the standard
LiveKit DataStream/RPC wire protocol (`lk.audio_stream`, `lk.clear_buffer`,
`lk.playback_started`, `lk.playback_finished`). Rendering stays in the remote
worker: the Python package (`python/livekit-plugins-lingospeak` in this
repository) runs the FeatherTalk engine and publishes the synchronized H264
video and speech audio tracks. There is no private transport and no Node-side
renderer in this package.

Status: published to npm as
[`@lingospeak/livekit-plugin-lingospeak`](https://www.npmjs.com/package/@lingospeak/livekit-plugin-lingospeak)
(version `0.1.0`).

## Install

```sh
npm install @lingospeak/livekit-plugin-lingospeak
```

Node `0.1.0` shipped via npm from `main`; the GitHub `v0.1.0` tag predates
the Node package, so the next tagged cut (`v0.2.0`) will be the first tagged
release to include it, per the pairing rules in `RELEASE.md` at the
repository root.

Requires Node `>=22`. The package is TypeScript strict, ESM (`type: module`).
To build from this repository instead, see Development below.

## Usage

```ts
import { AgentSession, Agent } from "@livekit/agents";
import { LingospeakAvatarSession } from "@lingospeak/livekit-plugin-lingospeak";

const room = /* your connected @livekit/rtc-node Room */;
const avatar = new LingospeakAvatarSession({
  // The Python worker publishes as `lingospeak-avatar`. The default is
  // `hosted-render-publisher`, so override it for the Python worker.
  destinationIdentity: "lingospeak-avatar",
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
| `destinationIdentity` | `hosted-render-publisher` | Remote avatar worker participant identity. Use `lingospeak-avatar` for the Python worker. |
| `sampleRate` | segment frames' own rate | Sample rate declared to the output constructor. |
| `waitPlaybackStart` | `true` | Defer the `playbackStarted` event until the worker invokes `lk.playback_started` (real playout timing). Mirrors Python `LingospeakAvatarSession.create_audio_output`. |
| `waitRemoteTrack` | `TrackKind.KIND_VIDEO` | Remote track kind to wait for before streaming starts. Pass `null` to stream as soon as the participant joins. |

`createAudioOutput(room)` builds the same `DataStreamAudioOutput` without
starting the session (mirrors Python `create_audio_output`). `audioOutput`
exposes the output wired by `start()`, or `null` before start / after
`aclose()`. `avatarIdentity` returns the destination identity and `provider`
returns `"lingospeak"`, per the base `AvatarSession` contract.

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

## Wire contract

Frozen strings shared with the Python worker, byte-identical to the Python
1.9.2 constants in `livekit/agents/voice/avatar/_datastream_io.py`:

- `lk.audio_stream` byte streams with `sample_rate` / `num_channels` string
  attributes, one stream per audio segment.
- `lk.clear_buffer` RPC (empty payload) on interruption. The receiver drops
  buffered audio for the open segment and discards its remaining bytes.
- `lk.playback_started` RPC (empty payload) and `lk.playback_finished` RPC
  with snake_case JSON (`playback_position`, `interrupted`,
  `synchronized_transcript`) back to the sender.

Renaming any of these breaks every deployed peer.

## Credentials

This package never mints a token and never reads a LiveKit API secret. Join
the room with a token minted server-side (for example in lingospeak-web,
where the API secret belongs) and pass the connected room to `start()`.

## Development

```sh
npm install
npm run typecheck # tsc --noEmit, src + tests
npm test          # vitest run: mock-wire tests against a fake Python-side receiver
npm run build     # tsc -> dist/ (src only)
npm pack --dry-run
```

The tarball allowlist is `dist`, `README.md` and `LICENSE` only (plus
`package.json`, which npm always includes). No `node_modules` and no model
assets ship in the tarball. `livekit-client` is pinned as a dependency but is
not imported by the sender: in Node Agents 1.11.0 the `Room` type comes from
`@livekit/rtc-node`, and `livekit-client` remains the browser-side package.

## License

MIT
