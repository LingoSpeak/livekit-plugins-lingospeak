# pipecat-lingospeak

Give a Pipecat voice agent a talking avatar face: send the agent's speech
audio into the pipeline and stream lip-synced avatar video and voice to your
users, with the film playing between turns. The service is avatar-only. It
includes no speech-to-text, language model, text-to-speech or voice activity
detection, so your pipeline keeps handling the conversation and the avatar
shows the live video that follows the voice.

This package is the Pipecat counterpart of
[`livekit-plugins-lingospeak`](../livekit-plugins-lingospeak). Both render
through the same companion renderer program, installed separately for your
platform and pointed to by config, the `LINGOSPEAK_HELPER_BIN` environment
variable, or `PATH`. The packages never download or embed it. It is
published together with the LiveKit plugin under one version, so install
the two Python packages at matching versions. This integration is built
and maintained by LingoSpeak.

The renderer program is tested on Linux x86_64 (Ubuntu 24.04 or Debian 13 and
newer) and on Macs with Apple silicon. On Intel Macs it is built but not
tested. Linux ARM and Windows are not supported.

## Install

Install from PyPI:

```sh
pip install pipecat-lingospeak
```

Requires a Pipecat AI version in the supported range (declared in
[`pyproject.toml`](pyproject.toml); the install resolves compatible versions
beside the stack you already run) and Python 3.11 to 3.14. Tested with
`pipecat-ai` 1.19.0 on Python 3.12.

To install from this repository checkout instead, beside the plugin
package itself:

```sh
pip install ./python/livekit-plugins-lingospeak ./python/pipecat-lingospeak
```

## Usage

Add `LingospeakVideoService` to your pipeline after the TTS service and
before the output transport, and enable video output on the transport at the
avatar's frame size (512x512 by default):

```python
from livekit.plugins.lingospeak import LingospeakAvatarConfig
from lingospeak_pipecat import LingospeakVideoService

avatar = LingospeakVideoService(
    config=LingospeakAvatarConfig(avatar_package="path/to/avatar.lsavatar")
)

pipeline = Pipeline(
    [
        transport.input(),
        stt,
        user_aggregator,
        llm,
        tts,
        avatar,
        transport.output(),
        assistant_aggregator,
    ]
)
```

A complete runnable bot is in
[`examples/video-avatar-lingospeak-service.py`](examples/video-avatar-lingospeak-service.py).
Set `LINGOSPEAK_AVATAR_PACKAGE` to the avatar package to render. Keep every
provider API key in the environment of your server process only.

## Run the example

From a checkout of this repository, with the package and its plugin
installed, the provider keys the example uses set in your environment,
`LINGOSPEAK_AVATAR_PACKAGE` pointing at the avatar package to render, and
the companion renderer program installed and pointed to by
`LINGOSPEAK_HELPER_BIN` or `PATH`:

```sh
python python/pipecat-lingospeak/examples/video-avatar-lingospeak-service.py
```

## License and support

MIT. See [LICENSE](LICENSE). Report issues on the
[repository's issues page](https://github.com/LingoSpeak/livekit-plugins-lingospeak/issues);
for suspected vulnerabilities, follow the
[security policy](https://github.com/LingoSpeak/livekit-plugins-lingospeak/blob/main/SECURITY.md)
instead of opening a public issue.

## How it behaves in the pipeline

- **Voice in, avatar out.** `TTSAudioRawFrame` from a TTS service and
  `SpeechOutputAudioRawFrame` from a speech-to-speech service are fed to the
  avatar and not forwarded. The avatar's synchronized video
  (`OutputImageRawFrame`) and voice (the same audio frame type it received)
  are pushed downstream in their place, so speech plays exactly once.
- **End of a reply.** `TTSStoppedFrame` flushes the current reply segment
  locally and is not forwarded, because the avatar's voice follows after it.
- **Interruption.** `InterruptionFrame` clears the avatar's current reply
  and is forwarded, so the output transport drops queued media too.
- **Speaking state.** `UserStartedSpeakingFrame` puts the avatar in its
  listening motion and `UserStoppedSpeakingFrame` returns it to idle. Both
  frames are forwarded unchanged.
- **Idle.** While nothing is spoken the avatar keeps yielding idle frames,
  paced at the configured frame rate, so the face never freezes.
- **Audio formats.** Input frames may use any positive sample rate and any
  channel count. Multi-channel input is downmixed to mono for the avatar,
  and the avatar's voice is published at the configured output rate
  (`LingospeakAvatarConfig.audio_rate`, 48 kHz by default).

## Configuration

`LingospeakVideoService` takes a `LingospeakAvatarConfig` (the same config
type as the LiveKit plugin: avatar package, helper binary, dimensions,
frame rate, output audio rate), a pre-built `LingospeakVideoGenerator` when
you need one, or no arguments to use defaults and the environment. See the
`livekit-plugins-lingospeak` plugin README for config fields, credential
rules, and hosted metering.

## Checks (run locally)

```sh
# From this package directory, in a fresh venv:
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pip install -e ../livekit-plugins-lingospeak -e .
.venv/bin/python -m pytest tests/
.venv/bin/pyright
```

The tests drive the service through Pipecat's pipeline test harness against
a fake renderer, so they need no helper binary, avatar package, or network.

## Building distributions

The package version comes from `lingospeak_pipecat/version.py` inside this
directory, so the sdist builds standalone with no path outside the package:

```sh
pip install build==1.6.1
python -m build
```

This writes an sdist and a wheel to `dist/`. The wheel installs against
`pipecat-ai` and `livekit-plugins-lingospeak` from a registry:

```sh
pip install dist/*.whl
```
