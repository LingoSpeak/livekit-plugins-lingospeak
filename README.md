# livekit-plugins-lingospeak

LingoSpeak avatar plugin for LiveKit Agents: push speech audio in, get a
lip-synced talking avatar participant out, with synchronized video and speech
audio tracks.

The plugin is avatar-only: it includes no speech-to-text, language model, text-to-speech or voice activity detection. Bring your own providers, or push speech audio directly.

The package lives in [`python/livekit-plugins-lingospeak`](python/livekit-plugins-lingospeak);
its README covers install, usage, credential rules, and how the companion
renderer program is installed separately and selected by config. The
[Audio sources guide](https://docs.lingospeak.ai/build/audio-sources)
covers audio formats, microphone input, interruption, playback events,
and latency rules, with runnable samples in
[`python/livekit-plugins-lingospeak/examples`](python/livekit-plugins-lingospeak/examples).

The Python package is on PyPI:
`pip install livekit-plugins-lingospeak` — see the Install section of the
[Python package README](python/livekit-plugins-lingospeak/README.md#install).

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
# Python (from the repository root; see RELEASE.md for the release gates;
# requirements-dev.txt + constraints-dev.txt pin the test tooling and
# its transitive versions for this repository's own environments only,
# never end-user installs)
python3 scripts/sync_version.py --check
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -c python/livekit-plugins-lingospeak/constraints-dev.txt -r python/livekit-plugins-lingospeak/requirements-dev.txt
uv pip install --python .venv/bin/python -c python/livekit-plugins-lingospeak/constraints.txt -e python/livekit-plugins-lingospeak
.venv/bin/pyright --pythonpath .venv/bin/python -p python/livekit-plugins-lingospeak
.venv/bin/python -m pytest python/livekit-plugins-lingospeak/tests/

# Node (in nodejs/livekit-plugins-lingospeak/)
npm install
npm run typecheck
npm test
npm run build
npm pack --dry-run
```

Prerequisites: Python 3.12 and uv; Node >= 22 and npm. The
`uv venv` creation is for a fresh checkout: skip it when `.venv`
already exists (re-running it fails). The Python command runs the
whole `tests/` suite, including the version-sync tests and the
live-integration guard tests (offline), plus the real-SFU two-agent
test, which skips itself when no `livekit-server` binary is present
(set `LIVEKIT_SERVER_BIN` or put one on `PATH` to run it); cases that
need a companion renderer program or avatar package likewise skip
when their environment variables are unset. The manual live script
`tests/live_integration.py` is not collected by pytest and is not
part of the gate; see the Python package README.
