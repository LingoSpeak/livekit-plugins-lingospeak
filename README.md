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
numbers `0.1.0` to pair with the Python release, is sender-only (rendering
stays in the Python worker), and is not yet published to npm: its
`package.json` is `private: true` until the npm scope and publish tokens are
chosen. Its README covers usage, the `lk.*` wire contract, and defaults.
