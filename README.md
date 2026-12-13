# livekit-plugins-lingospeak

LiveKit Agents avatar plugin for LingoSpeak: renders the FeatherTalk avatar from
streamed TTS audio and publishes synchronized H264 video and speech audio.

The package lives in [`python/livekit-plugins-lingospeak`](python/livekit-plugins-lingospeak);
its README covers install, usage, credential rules, and why the Rust engine runs
as a managed helper subprocess instead of an in-process extension.

The Python package is **not on PyPI yet**: install the `v0.1.0` wheel from
the GitHub Release with SHA-256 verification first — see the Install section
of the [Python package README](python/livekit-plugins-lingospeak/README.md#install).
A bare `pip install livekit-plugins-lingospeak` will not find it until PyPI
publication, gated on the `PYPI_API_TOKEN` Fort secret (see `RELEASE.md`).

The Node sender package lives in
[`nodejs/livekit-plugins-lingospeak`](nodejs/livekit-plugins-lingospeak). It
is sender-only (rendering stays in the Python worker) and is published to
npm as [`@lingospeak/livekit-plugin-lingospeak`](https://www.npmjs.com/package/@lingospeak/livekit-plugin-lingospeak):
install it with `npm install @lingospeak/livekit-plugin-lingospeak`. Its
README covers install, usage, the `lk.*` wire contract, and defaults.

Node `0.1.0` shipped via npm from `main`; the GitHub `v0.1.0` tag predates
the Node package, so the next tagged cut (`v0.2.0`) will be the first tagged
release to include it, per the pairing rules in `RELEASE.md`.
