# livekit-plugins-lingospeak

Give your voice agent a talking avatar participant: push speech audio in
and get a lip-synced avatar out, with synchronized video and speech audio
tracks. The plugin is avatar-only. It includes no speech-to-text, language
model, text-to-speech or voice activity detection, so bring your own
providers, or push speech audio directly.

This repository holds two packages on one shared version:

- **Python** ([`python/livekit-plugins-lingospeak`](python/livekit-plugins-lingospeak)),
  published to PyPI as `livekit-plugins-lingospeak`. It carries both the
  sender side and the avatar worker. Requires Python 3.11 or later. Its
  [README](python/livekit-plugins-lingospeak/README.md) covers install,
  the full quickstart, usage, and the credential rules.
- **Node** ([`nodejs/livekit-plugins-lingospeak`](nodejs/livekit-plugins-lingospeak)),
  published to npm as
  [`@lingospeak/livekit-plugin-lingospeak`](https://www.npmjs.com/package/@lingospeak/livekit-plugin-lingospeak).
  It is sender-only, because rendering stays in the Python worker.
  Requires Node 22 or later. Its
  [README](nodejs/livekit-plugins-lingospeak/README.md) covers install,
  usage, options, and defaults.

Use matching versions of the two packages. They are released together and
tested against each other.

## Install

Python, with `livekit-api` for minting room tokens on your server:

```sh
pip install livekit-plugins-lingospeak livekit-api
```

Requires a LiveKit Agents version in the supported range (declared in
[`pyproject.toml`](python/livekit-plugins-lingospeak/pyproject.toml); the
install resolves compatible versions beside the stack you already run).

Node, with the peer packages your app shares with the plugin:

```sh
npm install @lingospeak/livekit-plugin-lingospeak @livekit/agents @livekit/rtc-node
```

The supported peer ranges are declared in
[`package.json`](nodejs/livekit-plugins-lingospeak/package.json).

A companion renderer program renders the avatar. It is installed
separately for your platform and pointed to by config, environment
variable, or `PATH`. The packages never download or embed it. See
[Companion renderer program](python/livekit-plugins-lingospeak/README.md#companion-renderer-program)
in the Python README, and the
[platforms guide](https://docs.lingospeak.ai/platforms/livekit) for the
current download.

## Quickstart

The full worked quickstart lives in the
[Python package README](python/livekit-plugins-lingospeak/README.md#quickstart)
and at <https://docs.lingospeak.ai/platforms/livekit>. In outline:

1. **Mint the avatar token on your server.** Keep every API key and
   secret on your server. The browser never receives a secret. Your
   server mints one publish-only token per room for the avatar
   participant and passes it to the plugin as config or as `LIVEKIT_TOKEN`.
   Browsers join with a separate subscribe-only viewer token.
2. **Start the avatar beside your agent session.** The avatar joins the
   room as its own participant and publishes lip-synced video and voice.
   Stream your agent's speech to the avatar instead of publishing it as
   your own room audio track, so the voice plays exactly once. In Node,
   pass your connected room to `LingospeakAvatarSession.start()` before
   `session.start()`; see the
   [Node usage section](nodejs/livekit-plugins-lingospeak/README.md#usage).
3. **Close the avatar when the conversation ends.** Interruption and
   close behavior, raw PCM input, customer playback, and the standalone
   worker mode are covered in the Python README's
   [Usage](python/livekit-plugins-lingospeak/README.md#usage) sections.

Runnable samples are in
[`python/livekit-plugins-lingospeak/examples`](python/livekit-plugins-lingospeak/examples).
The [Audio sources guide](https://docs.lingospeak.ai/build/audio-sources)
covers audio formats, microphone input, interruption, playback events,
and latency rules.

## License and security

MIT. See [LICENSE](LICENSE). Dependency advisory notes are in
[SECURITY.md](SECURITY.md). Changes per release are in
[CHANGELOG.md](CHANGELOG.md).

## Development

### Checks (run locally)

Run every check locally before pushing or merging. The compat workflow
in [`.github/workflows/compat.yml`](.github/workflows/compat.yml)
additionally resolves against the newest published framework releases on
every push and pull request, and daily.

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

Prerequisites: Python 3.12 and uv for the checks above (the packages
themselves support Python 3.11 or later); Node >= 22 and npm. The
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

The release procedure for maintainers is in [RELEASE.md](RELEASE.md).
