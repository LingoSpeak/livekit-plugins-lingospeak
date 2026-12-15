# livekit-plugins-lingospeak

LingoSpeak avatar plugin for LiveKit Agents: push speech audio in, get a
lip-synced talking avatar participant out, with synchronized video and speech
audio tracks.

The plugin is avatar-only: it includes no speech-to-text, language model, text-to-speech or voice activity detection. Bring your own providers, or push raw PCM audio.

The package lives in [`python/livekit-plugins-lingospeak`](python/livekit-plugins-lingospeak);
its README covers install, usage, credential rules, and how the companion
renderer program is installed separately and selected by config. The
[Audio sources guide](https://docs.lingospeak.ai/build/audio-sources)
covers PCM formats and rates, WAV files, microphone pipelines, the raw
byte-stream wire contract, interruption, playback events, and latency
rules, with runnable samples in
[`python/livekit-plugins-lingospeak/examples`](python/livekit-plugins-lingospeak/examples).

The Python package is on PyPI (latest published build 0.1.3):
`pip install livekit-plugins-lingospeak` — see the Install section of the
[Python package README](python/livekit-plugins-lingospeak/README.md#install).
The raw PCM, interruption and playback-event APIs need version 0.1.15 or
later, which is unreleased at the time of writing and ships in the next
plugins release.

The Node sender package lives in
[`nodejs/livekit-plugins-lingospeak`](nodejs/livekit-plugins-lingospeak). It
is sender-only (rendering stays in the Python worker) and is published to
npm as [`@lingospeak/livekit-plugin-lingospeak`](https://www.npmjs.com/package/@lingospeak/livekit-plugin-lingospeak):
install it with `npm install @lingospeak/livekit-plugin-lingospeak`. Its
README covers install, usage, options, and defaults.

Node `0.1.0` shipped via npm from `main`; the GitHub `v0.1.0` tag predates
the Node package, so the next tagged cut (`v0.2.0`) will be the first tagged
release to include it, per the pairing rules in `RELEASE.md`.
