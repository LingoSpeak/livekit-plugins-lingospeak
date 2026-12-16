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

## Checks (run locally)

This repository uses no GitHub Actions and never had a CI workflow.
Run every check locally before pushing or merging:

```sh
# Python (from the repository root; see RELEASE.md for the release gates)
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python pytest build twine
uv pip install --python .venv/bin/python -e python/livekit-plugins-lingospeak
.venv/bin/python -m pytest python/livekit-plugins-lingospeak/tests/test_unit.py

# Node (in nodejs/livekit-plugins-lingospeak/)
npm install
npm run typecheck
npm test
npm run build
```

Prerequisites: Python 3.12 and uv; Node >= 22 and npm. The Python
suite above is the release-gate unit suite (`RELEASE.md`). The wider
tests under `python/livekit-plugins-lingospeak/tests/` also run under
the same venv, and the unit
suite also runs ephemerally with
`uv run --with pytest pytest tests/test_unit.py` from
`python/livekit-plugins-lingospeak/`. The live-integration tests skip
themselves unless their environment variables are set.
