# livekit-plugins-lingospeak

A LiveKit Agents avatar plugin that renders the LingoSpeak FeatherTalk avatar
(Maria) from streamed TTS audio and publishes synchronized H264 video and speech
audio tracks. The inference engine is the Rust `lingospeak-avatar` crate from the
`lingospeak-runtime` repository, driven by this package through a small helper
binary (see "Why a helper binary" below).

## Install

`livekit-plugins-lingospeak` is **not on PyPI yet**. Install the `v0.1.0`
wheel from the GitHub Release and verify its SHA-256 before installing
(hashes also recorded in `lingospeak-ai/docs/RELEASES.md` and on the docs
page <https://docs.lingospeak.ai/platforms/python>):

```sh
curl -LO https://github.com/LingoSpeak/livekit-plugins-lingospeak/releases/download/v0.1.0/livekit_plugins_lingospeak-0.1.0-py3-none-any.whl
shasum -a 256 livekit_plugins_lingospeak-0.1.0-py3-none-any.whl
# expected: 4e48f8eef2b77a5db9f811dbe4aade2ba3256459f1eb3774f010850c8ead816c
pip install ./livekit_plugins_lingospeak-0.1.0-py3-none-any.whl
```

PyPI publication is a future step, gated on the owner provisioning
`PYPI_API_TOKEN` in Fort (see `RELEASE.md` at the repository root). After
that gate is met, `pip install livekit-plugins-lingospeak` will work; until
then it will not find this package.

The wheel is pure Python and pins `livekit-agents==1.9.2` and `livekit==1.2.1`.
The Rust helper binary is a separate, versioned artifact (this package never
downloads or embeds it).

### Helper binary (macOS release tarball)

On macOS, install the universal (arm64 + x86_64) helper from the GitHub
`v0.1.0` Release and verify its SHA-256 before extracting it:

```sh
curl -LO https://github.com/LingoSpeak/livekit-plugins-lingospeak/releases/download/v0.1.0/lingospeak-avatar-helper-0.1.0-macos-universal.tar.gz
shasum -a 256 lingospeak-avatar-helper-0.1.0-macos-universal.tar.gz
# expected: 1346c20ddddb3d2f4ce080f0b87f08509ecdb91ade45dba3a997de953ca49274
tar -xzf lingospeak-avatar-helper-0.1.0-macos-universal.tar.gz
export LINGOSPEAK_HELPER_BIN="$PWD/lingospeak-avatar-helper"
```

The tarball contains a single `lingospeak-avatar-helper` binary. Point the
plugin at it with `LingospeakAvatarConfig(helper_binary=...)`, the
`LINGOSPEAK_HELPER_BIN` environment variable, or by putting the binary on
`PATH`.

As an alternative, build the helper from source in the runtime repository:

```sh
git clone https://github.com/LingoSpeak/lingospeak-runtime
cd lingospeak-runtime
cargo build --release -p lingospeak-avatar --bin lingospeak-avatar-helper
# binary: target/release/lingospeak-avatar-helper
```

## Usage

Tokens are minted server-side (in lingospeak-web, where the API secret belongs)
and passed to this plugin as session config. This package never mints a token,
never reads a LiveKit API secret, and never logs a token value. The room URL and
token come from `LingospeakAvatarConfig(url=..., token=...)` or the `LIVEKIT_URL`
and `LIVEKIT_TOKEN` environment names. The avatar package path comes from
`LingospeakAvatarConfig(avatar_package=...)` or `LINGOSPEAK_AVATAR_PACKAGE`; the
shared encoder resource from `encoder_resource=` or `LINGOSPEAK_ENCODER_RESOURCE`.

### With an AgentSession (in-process)

```python
from livekit.agents import AgentSession
from livekit.plugins.lingospeak import AvatarSession, LingospeakAvatarConfig

config = LingospeakAvatarConfig(
    avatar_package="/path/to/maria.lsavatar",
    url="wss://rtc.example.com",          # minted server-side, passed in
    token="<room token for the avatar worker identity>",
)
avatar = AvatarSession(config)
session = AgentSession(
    # ... your STT/LLM/TTS ...
    audio_output=avatar.create_audio_output(room),
)
await session.start(agent, room=room)
await avatar.start(session, room=room)
await avatar.wait_for_join()
```

`AvatarSession.start` opens a second room connection for the avatar worker,
receives the agent's TTS segments over the LiveKit data stream on that
connection, and publishes tracks named `avatar_video` (H264, 512x512 at 25 fps)
and `avatar_audio` (48 kHz speech) from the worker participant
(`lingospeak-avatar` by default). Call `await avatar.aclose()` at shutdown; it
releases the runner, generator, engine helper and worker connection.

### Standalone worker (avatar apart from the agent)

```python
import asyncio
from livekit.plugins.lingospeak import AvatarWorker, LingospeakAvatarConfig

async def main() -> None:
    worker = AvatarWorker(
        LingospeakAvatarConfig(avatar_package="/path/to/maria.lsavatar")
    )
    await worker.start(url="wss://rtc.example.com", token="<server-minted token>")
    try:
        await worker.wait_closed()
    finally:
        await worker.aclose()

asyncio.run(main())
```

The agent side streams TTS audio with the framework's
`DataStreamAudioOutput(room=agent_room, destination_identity="lingospeak-avatar")`.

## Behavior

- Incoming segments are fed to the engine in 40 ms chunks at the segment's own
  rate; the engine aligns each 40 ms video frame with that frame's slice of the
  reply audio. Published speech audio is that aligned audio, resampled to 48 kHz.
- Between segments the worker publishes idle animation (the avatar at rest) at
  25 fps with no audio track content.
- Interruption (`clear_buffer` from the agent, or `AudioSegmentEnd(interrupted=True)`
  on the receiver) drops every queued frame and partial chunk, interrupts the
  engine, and emits an interrupted segment end. No stale mouth motion survives it.
- Queues are bounded (125 frames, five seconds, by default). When the engine runs
  ahead of the publisher the oldest frame pair is dropped, video and its aligned
  audio together, so A/V sync is kept.
- Close is deterministic: runner, generator, helper subprocess and room
  connection are released in that order, and `aclose()` is idempotent.

## Why a helper binary, not PyO3

The cooperative Rust engine is confined to one thread by design (its Core ML
model handles are not `Send`), and its first pump compiles the models, which
takes seconds. An in-process PyO3 class would be unsendable, forcing a single
Python owner thread anyway, and could not release the GIL during that first
pump, freezing the event loop. The helper binary owns the engine on its own
thread in its own process: the Python side stays a pure, easily installed wheel,
a crashed engine cannot take the agent down, and the length-prefixed stdio
protocol (documented in the helper's module doc in lingospeak-runtime) can be
driven from other languages later.

Platform note: speech rendering currently requires the Core ML loader, so the
helper renders speech on Apple platforms. A portable ONNX loader has landed
in lingospeak-runtime behind `--features onnx`, but the release helper build
does not enable it, so on other platforms the engine opens, idle frames work,
and the speech load fails as a failed engine load until a helper is built
with the `onnx` feature enabled.

## Development

```sh
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python pytest build twine
uv pip install --python .venv/bin/python -e python/livekit-plugins-lingospeak
python -m pytest python/livekit-plugins-lingospeak/tests/test_unit.py
```

Live integration against a real SFU is manual (it needs server-minted
credentials in the environment and deletes its own rooms afterwards):

```sh
LINGOSPEAK_AVATAR_PACKAGE=/path/to/maria.lsavatar \
LINGOSPEAK_HELPER_BIN=/path/to/lingospeak-avatar-helper \
  .venv/bin/python python/livekit-plugins-lingospeak/tests/live_integration.py
```

Required environment for the live script: `LIVEKIT_URL` (or pass `--url`),
`LSW_LIVEKIT_AGENT_API_KEY` and `LSW_LIVEKIT_AGENT_API_SECRET` to mint the worker,
agent and subscriber tokens in-process, plus `LSW_LIVEKIT_API_KEY` and
`LSW_LIVEKIT_API_SECRET` for the room-delete API call. Values are never printed.

## License

MIT
