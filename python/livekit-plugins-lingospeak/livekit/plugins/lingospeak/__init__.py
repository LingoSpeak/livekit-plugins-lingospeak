"""LingoSpeak avatar plugin for LiveKit Agents.

Exports the avatar session and runner surface for the Agents framework: a
`VideoGenerator` that feeds the Rust FeatherTalk engine (as a managed helper
subprocess) from streamed TTS audio and yields synchronized video and audio
frames, an `AvatarSession` that joins the agent's room as its own worker
participant, and a standalone `AvatarWorker` for deployments that run the avatar
apart from the agent. See `avatar.py` for the data flow and credential rules.
"""

from .avatar import (
    AvatarWorker,
    LingospeakAvatarConfig,
    LingospeakAvatarSession,
    LingospeakVideoGenerator,
    run_avatar_worker,
)
from .metering import (
    HostedLease,
    HttpServiceReporter,
    IntervalReporter,
    LeaseGuard,
    MeterInterval,
    MeteringSession,
    NullReporter,
    ReportOutcome,
    StopReason,
)

from .version import __version__

AvatarSession = LingospeakAvatarSession

__all__ = [
    "AvatarSession",
    "AvatarWorker",
    "HostedLease",
    "HttpServiceReporter",
    "IntervalReporter",
    "LeaseGuard",
    "LingospeakAvatarConfig",
    "LingospeakAvatarSession",
    "LingospeakVideoGenerator",
    "MeterInterval",
    "MeteringSession",
    "NullReporter",
    "ReportOutcome",
    "StopReason",
    "run_avatar_worker",
]
