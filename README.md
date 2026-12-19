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

Node `0.2.0` is published to npm from the tagged `v0.2.0` cut, the first
tagged release to include the Node package, per the pairing rules in
`RELEASE.md`.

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

## Avatar-path changes: run the offline quality gate

Before opening a PR that touches the avatar path, run the offline
quality gate from this repo checkout (or pass `--repo-root` for this
repo when running it from elsewhere):

    lingospeak-eval gate offline --repo plugins --repo-root . --candidate-ref HEAD --baseline-ref origin/main

It renders the standard corpus clip through this component at both
refs, scores both with the defect metrics, and fails when any metric
is worse beyond its band, any required arm is blocked, or the
reply-end ghosting detector regresses. Attach the verdict line to the
PR; reviewers must check it. Environment: LINGOSPEAK_AVATAR_CORPUS,
LINGOSPEAK_FACE_LANDMARKER_MODEL, LINGOSPEAK_AVATAR_PACKAGE,
LINGOSPEAK_AVATAR_ENCODER_RESOURCE, plus the eval syncnet and gate
extras (see the eval README).
