# livekit-plugins-lingospeak

Give your voice agent a talking avatar participant: push speech audio in
and get a lip-synced avatar out, with synchronized video and speech audio
tracks. The plugin is avatar-only. It includes no speech-to-text, language
model, text-to-speech or voice activity detection, so bring your own
providers, or push speech audio directly.

This repository holds three packages. In this checkout they carry one
shared version, derived from a single source (see
[`scripts/sync_version.py`](scripts/sync_version.py)):

- **Python** ([`python/livekit-plugins-lingospeak`](python/livekit-plugins-lingospeak)),
  published to PyPI as `livekit-plugins-lingospeak`. It carries both the
  sender side and the avatar worker. Requires Python 3.11 to 3.14. Its
  [README](python/livekit-plugins-lingospeak/README.md) covers install,
  the full quickstart, usage, and the credential rules.
- **Pipecat** ([`python/pipecat-lingospeak`](python/pipecat-lingospeak)),
  published to PyPI as `pipecat-lingospeak`. It builds on the LiveKit
  plugin package above and is published together with it under one
  version. Requires Python 3.11 to 3.14. Its
  [README](python/pipecat-lingospeak/README.md) covers
  install, usage in a Pipecat pipeline, and how to run its example.
- **Node** ([`nodejs/livekit-plugins-lingospeak`](nodejs/livekit-plugins-lingospeak)),
  published to npm as
  [`@lingospeak/livekit-plugin-lingospeak`](https://www.npmjs.com/package/@lingospeak/livekit-plugin-lingospeak).
  It is sender-only, because rendering stays in the Python worker.
  Requires Node 22 or later. Its
  [README](nodejs/livekit-plugins-lingospeak/README.md) covers install,
  usage, options, and defaults.

The two Python packages are published together under one version, so
install them at matching versions. The Node package is published to npm
on its own track and its version numbers are independent of the Python
packages': install the current release of each package from its
registry; the numbers need not match. The Node sender and the Python
worker communicate over the wire contract in the
[Python README](python/livekit-plugins-lingospeak/README.md#standalone-worker-audio-wire-contract),
using the same stream topic and RPC names. From a checkout of this
repository, all three packages carry the shared version above and are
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

The picture is drawn by the Python avatar worker (the LiveKit or Pipecat
plugin) through a companion renderer program. The Node package draws nothing
itself: it only sends speech to that worker. The renderer program is installed
separately for your platform and pointed to by config, environment
variable, or `PATH`. The packages never download or embed it. See
[Companion renderer program](python/livekit-plugins-lingospeak/README.md#companion-renderer-program)
in the Python README, and the
[platforms guide](https://docs.lingospeak.ai/platforms/livekit) for
supported platforms. The renderer tarballs are on this repository's
[releases page](https://github.com/LingoSpeak/livekit-plugins-lingospeak/releases)
(attached to release v0.3.0 as helper 0.2.73, with SHA256SUMS, and
verified to run with plugin 0.3.18).

The renderer program is tested on Linux x86_64 (Ubuntu 24.04 or Debian 13 and
newer) and on Macs with Apple silicon. On Intel Macs it is built but not
tested. Linux ARM and Windows are not supported.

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

Run every check locally before pushing or merging. GitHub Actions run
the portable checks on every push and pull request
([`.github/workflows/ci.yml`](.github/workflows/ci.yml)); the daily
workflow in [`.github/workflows/daily.yml`](.github/workflows/daily.yml)
additionally resolves against the newest published framework releases
and installs the published packages.

```sh
# Python (from the repository root; see RELEASE.md for the release gates;
# requirements-dev.txt + constraints-dev.txt pin the test tooling and
# its transitive versions for this repository's own environments only,
# never end-user installs)
# create .venv as described in CONTRIBUTING.md, then:
bash scripts/check.sh

# Node (in nodejs/livekit-plugins-lingospeak/)
npm ci
npm run typecheck
npm test
npm run build
npm pack --dry-run
```

Prerequisites: Python 3.12 and uv for the checks above (the packages
themselves support Python 3.11 to 3.14); Node >= 22 and npm. The
Python command runs both `tests/` suites, including the version-sync tests and the
live-integration guard tests (offline), plus the real-SFU two-agent
test, which skips itself when no `livekit-server` binary is present
(set `LIVEKIT_SERVER_BIN` or put one on `PATH` to run it); cases that
need a companion renderer program or avatar package likewise skip
when their environment variables are unset. The manual live script
`tests/live_integration.py` is not collected by pytest and is not
part of the gate; see the Python package README.

The release procedure for maintainers is in [RELEASE.md](RELEASE.md).
