"""LingoSpeak avatar plugin for LiveKit Agents.

Exports the avatar session and runner surface for the Agents framework: a
`LingospeakVideoGenerator` that feeds the companion renderer program (as a managed
helper subprocess) from streamed TTS audio and yields synchronized video and audio
frames, an `AvatarSession` that joins the agent's room as its own worker
participant, a standalone `AvatarWorker` (and `run_avatar_worker`) for deployments
that run the avatar apart from the agent, the wire constants and playback event
types, and the hosted-metering types from `metering.py`. See `avatar.py` for the
data flow and credential rules.
"""

from .avatar import (
    AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE,
    AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE,
    AUDIO_STREAM_TOPIC,
    IMAGE_DIGEST_ENV_VAR,
    RPC_CLEAR_BUFFER,
    RPC_PLAYBACK_FINISHED,
    RPC_PLAYBACK_SCHEDULED,
    RPC_PLAYBACK_STARTED,
    RPC_SET_STATE,
    AvatarState,
    AvatarWorker,
    LingospeakAvatarConfig,
    LingospeakAvatarSession,
    LingospeakVideoGenerator,
    filter_non_tls_ice_servers,
    non_tls_rtc_config,
    PlaybackFinishedEvent,
    PlaybackScheduledEvent,
    PlaybackStartedEvent,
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

from ._frame_tap import FRAME_TAP_ENV_VAR, FRAME_TAP_MAX_BYTES_ENV_VAR
from .version import __version__

# Short name for `LingospeakAvatarSession`, kept for existing imports.
AvatarSession = LingospeakAvatarSession

__all__: list[str] = [
    "AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE",
    "AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE",
    "AUDIO_STREAM_TOPIC",
    "AvatarState",
    "FRAME_TAP_ENV_VAR",
    "FRAME_TAP_MAX_BYTES_ENV_VAR",
    "IMAGE_DIGEST_ENV_VAR",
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
    "PlaybackFinishedEvent",
    "PlaybackScheduledEvent",
    "PlaybackStartedEvent",
    "RPC_CLEAR_BUFFER",
    "RPC_PLAYBACK_FINISHED",
    "RPC_PLAYBACK_SCHEDULED",
    "RPC_PLAYBACK_STARTED",
    "RPC_SET_STATE",
    "NullReporter",
    "ReportOutcome",
    "StopReason",
    "filter_non_tls_ice_servers",
    "non_tls_rtc_config",
    "run_avatar_worker",
]
