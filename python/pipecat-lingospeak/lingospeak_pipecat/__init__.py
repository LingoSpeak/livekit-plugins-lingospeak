"""LingoSpeak avatar video service for Pipecat.

Exports `LingospeakVideoService`, a Pipecat video service (in the same
shape as Pipecat's Simli, HeyGen and Tavus services) that renders a local
LingoSpeak avatar from the bot's TTS audio and pushes synchronized avatar
video and voice into the pipeline. The package version always matches the
`livekit-plugins-lingospeak` version it builds on.
"""

from .video import LingospeakVideoService, LingospeakVideoSettings
from livekit.plugins.lingospeak.version import __version__

__all__: list[str] = [
    "LingospeakVideoService",
    "LingospeakVideoSettings",
    "__version__",
]
