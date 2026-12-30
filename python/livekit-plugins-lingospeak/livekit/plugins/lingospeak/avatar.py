"""The LingoSpeak avatar for LiveKit Agents: a `VideoGenerator` and the sessions around it.

Data flow, in the shape the Agents framework expects (see
`livekit.agents.voice.avatar` in livekit-agents 1.9.2):

- TTS audio arrives at the `VideoGenerator` through `push_audio`, as `rtc.AudioFrame`
  segments from an `AudioReceiver` (in production a `DataStreamAudioReceiver` on the
  worker's room). Raw PCM arrives through `push_pcm` (int16 or float buffers at any
  rate, no `AgentSession` or `rtc.AudioFrame` involved) and ends with `flush_segment`,
  matching `AudioSegmentEnd(interrupted=False)`. Either way samples are converted to
  float, buffered into 40 ms chunks, and fed to
  the engine at the segment's own rate. The engine keeps its first rate for the reply and
  aligns each output frame with exactly that frame's 40 ms of audio.
- The generator's async iterator pumps the engine (on one serialized executor thread, the
  only thread that touches the helper), and yields each drawn frame as an audio frame
  resampled to the published 48 kHz track followed by its video frame. Between segments
  it yields idle frames (the avatar at rest, package only) at the video rate, with no
  audio, paced by wall clock.
- `AvatarRunner` owns publishing and AV synchronization. This module subclasses it to
  set the video codec (H264 by default, chosen because smaller frames are cheaper
  to encode and are hardware-decoded on common platforms) and
  to hold presented video behind its paired audio (see `_CodecAvatarRunner`). The
  generator's yield queue is capped at `max_queued_frames`; a pumped batch larger
  than the cap waits in a pending deque and meters in as the queue drains, so no
  speech frame is dropped to make room when the engine runs ahead of the publisher.

Interruption follows the framework contract. `clear_buffer` (fired when the agent's
audio output is cleared, via the receiver's `clear_buffer` RPC) drops every queued frame
and partial chunk, interrupts the engine, and makes the iterator emit
`AudioSegmentEnd(interrupted=True)` instead of any stale mouth motion. A segment that
ends normally flushes the engine tail and emits `AudioSegmentEnd(interrupted=False)`
right after the frame that ends the reply, which is what makes the runner notify the
agent that playback finished. The same accounting is customer-visible:
`clear()` interrupts like `clear_buffer` and returns the heard milliseconds
of the interrupted segment (speech frames already yielded, 40 ms each), and
the generator emits `playback_started` on a segment's first yielded frame
and `playback_finished` (with `playback_position` seconds and `interrupted`)
when its segment end is yielded. `LingospeakAvatarSession` and
`AvatarWorker` forward both events and delegate `clear()`. After an
interrupted segment end, the iterator also drains the engine's
post-interrupt closing frames (the model's closing pictures over five
frames or 200 ms) as video-only frames, so the mouth closes over those
frames instead of cutting from the last speech frame to the rest
picture in one pair.

Standalone-worker audio wire contract (frozen against livekit-agents 1.9.2):

- Stream topic: byte streams on topic `lk.audio_stream`
  (`AUDIO_STREAM_TOPIC`), one stream per reply segment. Closing the stream
  (its trailer) ends the segment.
- Destination identity: the avatar worker participant identity. The sender
  addresses the stream to that identity only (the Agents path does this in
  `create_audio_output` via `destination_identity`). In Agents mode that
  identity is `LingospeakAvatarConfig.identity`; standalone, it is the
  identity minted into the worker token.
- Stream attributes: `sample_rate` and `num_channels`, both string-encoded
  integers (`AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE` /
  `AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE`). A stream missing either attribute, or
  with values out of range, is dropped with an interrupted segment end; the
  receiver keeps running for the next stream. Payload is little-endian int16 PCM bytes, sent in any
  chunking; the receiver reframes it to audio frames at `sample_rate`.
- Sender binding: the receiver accepts frames only from the bound sender
  identity (`LingospeakAvatarConfig.sender_identity`): the `start()`-calling
  agent in Agents mode, the claim-bound identity in hosted mode. Streams
  from any other participant are ignored, and a `lk.clear_buffer` RPC from
  anyone else is rejected. A standalone worker refuses to start without a
  bound sender identity instead of binding to whichever agent joins first;
  Agents mode binds to the `start()`-calling agent and rejects a preset
  `sender_identity` that does not match that agent.
- Segment end: a normally closed stream yields
  `AudioSegmentEnd(interrupted=False)` after the engine tail flush. An
  interruption (below) yields `AudioSegmentEnd(interrupted=True)`.
- Interrupt: the bound sender calls RPC `lk.clear_buffer` on the avatar
  participant (`RPC_CLEAR_BUFFER`). The receiver discards the rest of the
  open stream, drops queued receiver frames, and emits `clear_buffer`; the
  runner calls `clear_buffer` here, which drops every queued generator
  frame and partial chunk and interrupts the engine.
- Playback events: the runner notifies only the bound sender, by RPC
  `lk.playback_started` (`RPC_PLAYBACK_STARTED`) on the first played audio
  frame and `lk.playback_finished` (`RPC_PLAYBACK_FINISHED`, JSON payload
  with `playback_position` seconds and `interrupted`) when the segment ends
  or is cleared.
- Listening state: `set_state("idle" | "listening" | "thinking")` on the
  generator, `LingospeakAvatarSession`, and `AvatarWorker` sends helper
  protocol command 6 (`state`, one u8 byte: 0 idle, 1 listening, 2
  thinking) to the engine; helper shutdown moved from 6 to 11 to free it.
  The helper reports its capability in the ready payload (UTF-8 JSON
  `{"v": "<helper version>", "caps": ["state"]}`; state is enabled by a `state`
  cap, falling back to version 0.2.8 or later). With no such report the
  engine runs in legacy mode: state is never sent to the helper (an
  older helper treats command 6 as shutdown), `set_state` logs one
  warning naming the minimum helper version and otherwise does nothing,
  and shutdown uses the empty command 6 both helper generations accept.
  The bound sender may also set it by RPC `lingospeak.set_state`
  (`RPC_SET_STATE`) with the plain state name as the payload; calls from
  any other participant and payloads that are not one of the three state
  names are rejected. In Agents mode the session wires the state
  automatically: the user speaking means listening, the agent thinking
  means thinking, otherwise idle. The avatar never switches to listening
  while it is itself speaking: speech wins, and a listening request made
  during speech is applied when the segment ends. The same wiring and
  mapping apply in datastream sender mode (no in-process generator):
  `attach_to_agent_session(agent_session, room)` after
  `create_audio_output(room)` sends the wired state to the standalone
  worker by that RPC, addressed to this session's avatar identity, only
  when the wired state changes; a failed RPC is logged at debug and
  retried on the next state change, never raised into the session. In
  that mode `set_state(...)` sends the same RPC for hand-driven
  customers.
- Play-once: the avatar publishes the synced voice itself (`avatar_audio`),
  so the sender's agent must not also publish or play the same speech.
- Customer playback: with `publish_audio=False` the avatar publishes video
  only and never publishes or captures `avatar_audio`. The generator emits
  `playback_scheduled` per yielded speech frame, carrying absolute epoch
  millisecond `play_at_ms`: the frame's presented-audio time minus
  `play_at_lead_ms` (default 200), where presented-audio time is the yield
  time plus `PRESENTATION_AUDIO_HOLD_MS`, the same hold published audio
  receives in the runner, so customer audio aligns with the held video as
  published audio does. Plus the segment sequence, frame index, sample
  rate and samples per frame the customer slices its own audio by. Hosted
  billing refuses this combination. In this mode the worker also sends one
  `lingospeak.playback_scheduled` (`RPC_PLAYBACK_SCHEDULED`) RPC per
  yielded speech frame to the bound sender only, with the same five
  fields as a JSON payload. The datastream sender accepts a schedule
  only from the avatar identity it is bound to, validates every field
  and the per-segment ordering, rejects malformed or out-of-order
  payloads without changing state, and re-emits accepted events as
  `playback_scheduled` on the session. No other participant receives a
  schedule or can drive sender schedule state.

Credentials are never minted or logged here. A worker/token pair is session config
(`LingospeakAvatarConfig.url` / `.token`, falling back to the `LIVEKIT_URL` /
`LIVEKIT_TOKEN` environment variable names): minting stays server-side, where the API
secret belongs. The avatar package path, encoder resource path and helper binary path
are likewise config or the `LINGOSPEAK_AVATAR_PACKAGE`,
`LINGOSPEAK_ENCODER_RESOURCE` and `LINGOSPEAK_HELPER_BIN` environment names. Nothing in
this package hardcodes a path or a credential, and no token value is ever logged.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import math
import os
import shutil
import sys
import time
from array import array
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Literal,
    Protocol,
    TypeAlias,
    cast,
    overload,
)

from livekit import rtc
from livekit.agents.voice.avatar import (
    AudioSegmentEnd,
    AvatarOptions,
    AvatarRunner,
    DataStreamAudioOutput,
    DataStreamAudioReceiver,
    VideoGenerator,
)
from livekit.agents import utils
from livekit.agents.voice.avatar import AvatarSession as _BaseAvatarSession
from livekit.agents.voice.io import PlaybackFinishedEvent, PlaybackStartedEvent

from ._engine import (
    STATE_IDLE,
    STATE_LISTENING,
    STATE_THINKING,
    Engine,
    MSG_FRAME,
    EngineError,
    _parse_frame,
    EngineFrame,
    SubprocessEngine,
    _parse_version_tuple,
)
from ._frame_tap import FrameTap, frame_tap_dir_from_env
from ._join import join_room
from .version import __version__
from .metering import (
    DEFAULT_CALLER_DISCONNECT_GRACE_S,
    DEFAULT_CALLER_GONE_END_S,
    HostedLease,
    HttpServiceReporter,
    IntervalReporter,
    LeaseGuard,
    MeteringSession,
)
from ._resample import Resampler, float_to_int16_bytes, int16_to_float

if TYPE_CHECKING:
    from livekit.agents.voice.agent_session import AgentSession
    from livekit.rtc._proto.room_pb2 import _DegradationPreference

log = logging.getLogger("livekit.plugins.lingospeak")

_REPORTER_NOT_CONFIGURED = (
    "hosted billing is enabled but no metering reporter is configured: set "
    "LingospeakAvatarConfig.interval_reporter or the "
    "LINGOSPEAK_BILLING_SERVICE_URL and LINGOSPEAK_SERVICE_TOKEN environment "
    "variables. Refusing to discard usage reports."
)

# What to check for each hosted metering stop reason. The fallback entry
# covers any reason without its own line.
_METERING_STOP_CHECKS = {
    "expired": (
        "check the hosted lease expiry (and this machine's clock), "
        "then claim a fresh lease"
    ),
    "revoked": "check why the billing service revoked this lease before claiming another",
    "stale_fence": (
        "check that exactly one worker runs this lease; "
        "a newer worker has taken it over"
    ),
    "terminal": "check this lease's state with the billing service, then claim a new lease",
    "insufficient_balance": (
        "check the billing account balance for this lease and top it up, "
        "then claim a new lease"
    ),
    "forbidden": (
        "check that LINGOSPEAK_SERVICE_TOKEN may report for this lease "
        "with the billing service at LINGOSPEAK_BILLING_SERVICE_URL"
    ),
    "unauthenticated": (
        "check that LINGOSPEAK_SERVICE_TOKEN is set and valid for the "
        "billing service at LINGOSPEAK_BILLING_SERVICE_URL"
    ),
    "no_lease": (
        "check that a hosted lease was provided (the hosted_lease config "
        "value or LINGOSPEAK_HOSTED_LEASE_JSON)"
    ),
    "caller_disconnected_timeout": (
        "check the caller connection; the caller stayed disconnected "
        "past the grace period"
    ),
    "stopped": (
        "check the billing service for this lease and that "
        "LINGOSPEAK_BILLING_SERVICE_URL and LINGOSPEAK_SERVICE_TOKEN are set"
    ),
}

FRAME_SECONDS = 0.04
# Video frames are held back this many frames behind their paired audio in
# the runner. Presented-output measurement showed the mouth sitting
# about one frame late against the paired voice, so one frame (40 ms)
# comes off the earlier two-frame hold. Retune only together with a
# presented-output measurement like that one, never from the draw path
# alone.
PRESENTATION_VIDEO_DELAY_FRAMES = 1
# Audio frames are held back this many milliseconds in the runner before
# they are pushed beside their video, shifting presented audio later
# against the held video. The hold is zero while the helper carries its
# own 20 ms sample-granular mouth-lead compensation, which already
# centres the presented lead near zero; a positive hold here would
# stack a second full 20 ms shift on top. Raise it only together with
# a matching helper retune. The mouth lead is temporary: it goes once
# the model closes the mouth in pauses itself, and this hold with it.
PRESENTATION_AUDIO_HOLD_MS = 0
ENGINE_ERROR_BUDGET = 3
OUTPUT_AUDIO_RATE = 48000
DEFAULT_AVATAR_IDENTITY = "lingospeak-avatar"
SEGMENT_END_IDLE_GRACE_FRAMES = 25
DATASTREAM_IDLE_TIMEOUT_SECONDS = 10.0
FEED_CREDIT_FRAMES = 25
POKE_TOPUP_FRAMES = 25
# Idle pictures the yield queue is topped up to at rest. A reply's first
# picture waits behind every one of them, one 40 ms slot each, so the
# default holds only three: more were measured starting replies late.
IDLE_FRAMES_AHEAD_ENV_VAR = "LINGOSPEAK_AVATAR_IDLE_FRAMES_AHEAD"
DEFAULT_IDLE_FRAMES_AHEAD = 3
IDLE_FRAMES_AHEAD_RANGE = (3, 25)
# Engine lookahead mirrored plugin-side: a reply frame is drawable only
# once this many fed frames are ahead of it (3 on current helpers). The
# mid-segment wait below only decides
# between waiting for the pump and drawing a direct idle, so a stale
# mirror with an older helper self-corrects within
# MIDSEGMENT_PUMP_WAIT_MAX_FRAMES pace intervals.
ENGINE_LOOKAHEAD_FRAMES = 3
# Segment-start feed frontier, in fed 40 ms chunks: until a segment's
# first speech frame yields, the producer feeds the engine only this
# many chunks ahead. A poke draws every drawable frame before returning
# any of them, so fed-ahead at the first poke is the first presented
# frame's wait: ungated, the producer can be at the FEED_CREDIT_FRAMES
# bound and the first frame waits for that whole batch draw, which is
# where the segment-start wait sits, not in audio arrival. Capping
# the start feed at lookahead
# plus two bounds the first batch to the first three drawable frames;
# the first yield lifts the gate and the normal feed credit applies
# while presentation runs from the queue. The gate is sticky-off per
# segment after SEGMENT_START_GATE_MAX_S (see `_wait_segment_start_gate`)
# so a helper whose real lookahead exceeds this frontier can never
# deadlock the producer against a poke that draws nothing.
SEGMENT_START_FEED_FRAMES = ENGINE_LOOKAHEAD_FRAMES + 2
SEGMENT_START_GATE_MAX_S = 0.6
# Segment-head sound hold, in seconds: at a segment's start, while no
# newer speaking picture has been drawn yet, the first sound waits for
# its picture instead of playing under a repeated one, up to this long.
# A cold engine's first batch draw is the slowest draw of the call, so
# without the hold the greeting's sound runs ahead of the mouth.
# Past the cap the held sound plays as before; nothing is bent or
# faded, and mid-segment held sound is unchanged.
SEGMENT_HEAD_SOUND_HOLD_MAX_S = 0.25
# Bounded producer-branch wait/retry while fed-ahead frames are merely in
# flight (see the producer branch in `_generate_loop`): at most this many
# pace intervals with no yield, under the 5-identical-pair frozen floor
# and well under SEGMENT_END_IDLE_GRACE_FRAMES of stall.
MIDSEGMENT_PUMP_WAIT_MAX_FRAMES = 4
# A late picture does not stop the sound: the reply's next 40 ms plays
# under the newest picture that has arrived, within the lag bound
# below. Older pictures for sound already played are dropped, so a
# slow engine still moves the mouth at the rate it draws. After this
# many frames of sound with no picture received from the engine (2 s)
# the helper counts as stuck and the held picture goes out with silence.
HELD_SOUND_MAX_FRAMES = 50
# Most frame slots a late picture may lag the sound it plays beside
# (80 ms at the 25 fps frame period). A late picture older than this
# is left out and the last picture holds instead: while the engine
# draws behind realtime no picture for the current sound exists yet,
# and showing each late picture in turn keeps the mouth that far
# behind the sound for as long as the deficit lasts and past its end.
# Leaving the old ones out lets the first picture drawn for sound not
# yet played present in step at once when the engine recovers.
LATE_PICTURE_MAX_LAG_SLOTS = 2
# How long a push waits for its feed command. A feed queued behind a
# drawing poke completes later, so the audio behind it keeps arriving and
# can play while that picture is late.
FEED_WAIT_S = 0.005
# Receiver-side tolerance for playback positions, in seconds. The two
# sides sum the same total duration from differently chunked frames, so
# a normal finish can differ by float-summation error alone. One
# microsecond is far above that error and far below one audio frame, so
# a position within it of the pushed bound is exact, not repaired.
_PLAYBACK_POSITION_TOLERANCE_S = 1e-6
# Closing-frame drain bounds: the helper's closing run is five frames, and
# the drain must never delay the interrupted segment's aftermath beyond
# that contract, whatever a misbehaving helper sends.
# Bound on closing frames presented in-loop per drain; frames beyond it
# defer to the normal queue path. A closing set is a handful of frames
# (five for the current helpers), so the bound sits well above one set:
# at exactly one set's size the last frame always deferred, and on a
# slow runner it presented behind rest frames drawn meanwhile.
CLOSING_DRAIN_MAX_FRAMES = 25
CLOSING_DRAIN_MAX_SECONDS = 0.2
# Upper bound on waiting for the closing pictures after an interrupt,
# presenting the last yielded picture paced meanwhile: fifty frame
# periods, the same span after which held sound gives up on a stuck
# helper (HELD_SOUND_MAX_FRAMES). Past this bound the drain ends and
# the frames it held back queue for the normal path, as before, so a
# misbehaving helper still cannot delay the aftermath without limit.
CLOSING_POKE_MAX_SECONDS = 2.0

AUDIO_STREAM_TOPIC: str = "lk.audio_stream"
AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE: str = "sample_rate"
AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE: str = "num_channels"
RPC_CLEAR_BUFFER: str = "lk.clear_buffer"
RPC_PLAYBACK_STARTED: str = "lk.playback_started"
RPC_PLAYBACK_FINISHED: str = "lk.playback_finished"
RPC_SET_STATE: str = "lingospeak.set_state"
RPC_PLAYBACK_SCHEDULED: str = "lingospeak.playback_scheduled"

_SCHEDULE_PAYLOAD_LIMIT = 4096
_SCHEDULE_QUEUE_SIZE = 64
_SCHEDULE_RESPONSE_TIMEOUT = 5.0

AvatarState = Literal["idle", "listening", "thinking"]


class _ArrayLikePcm(Protocol):
    """A numpy-like PCM buffer: a `dtype` naming `int16`, `float32` or
    `float64`, plus `tobytes()`."""

    @property
    def dtype(self) -> object: ...

    def tobytes(self) -> bytes: ...


# Accepted `push_pcm` sample buffers: see `LingospeakVideoGenerator.push_pcm`.
# Bare `array`, not `array[int]`/`array[float]`: `array.array` is not
# subscriptable at runtime on Python 3.11, and this alias is a runtime
# value (the `from __future__ import annotations` above only defers the
# annotation uses, which are all annotation-only here).
PcmSamples: TypeAlias = bytes | bytearray | memoryview | array | _ArrayLikePcm

_AVATAR_STATE_CODES: dict[str, int] = {
    "idle": STATE_IDLE,
    "listening": STATE_LISTENING,
    "thinking": STATE_THINKING,
}


def _avatar_state_code(state: str) -> int:
    """Maps a state name to its helper byte, rejecting unknown states."""
    try:
        return _AVATAR_STATE_CODES[state]
    except (KeyError, TypeError):
        raise ValueError(
            f"unknown avatar state {state!r}: expected one of 'idle', 'listening', 'thinking'"
        ) from None


_VIDEO_DEGRADATION_PREFERENCES = {
    "balanced": rtc.DegradationPreference.BALANCED,
    "maintain-framerate": rtc.DegradationPreference.MAINTAIN_FRAMERATE,
    "maintain-resolution": rtc.DegradationPreference.MAINTAIN_RESOLUTION,
    "maintain-framerate-and-resolution": (
        rtc.DegradationPreference.MAINTAIN_FRAMERATE_AND_RESOLUTION
    ),
}


def _video_encoding_from_env(fps: float) -> rtc.VideoEncoding:
    """Published avatar video encoding, overridable by environment.

    Unset variables keep the standing behaviour (2.5 Mbps cap, the
    configured video fps or 30). A set variable overrides its default outright; a set
    but invalid value raises so a typoed deployment fails loudly instead
    of silently publishing at the defaults.
    """
    max_bitrate = 2_500_000
    raw_bitrate = os.environ.get("LINGOSPEAK_AVATAR_VIDEO_MAX_BITRATE")
    if raw_bitrate is not None and raw_bitrate.strip():
        try:
            max_bitrate = int(raw_bitrate)
        except ValueError:
            raise ValueError(
                f"LINGOSPEAK_AVATAR_VIDEO_MAX_BITRATE {raw_bitrate!r} is not an integer bitrate"
            ) from None
        if not math.isfinite(max_bitrate) or max_bitrate <= 0:
            raise ValueError("LINGOSPEAK_AVATAR_VIDEO_MAX_BITRATE must be positive and finite")
    max_framerate = float(fps or 30)
    raw_framerate = os.environ.get("LINGOSPEAK_AVATAR_VIDEO_MAX_FRAMERATE")
    if raw_framerate is not None and raw_framerate.strip():
        try:
            max_framerate = float(raw_framerate)
        except ValueError:
            raise ValueError(
                f"LINGOSPEAK_AVATAR_VIDEO_MAX_FRAMERATE {raw_framerate!r} is not a number"
            ) from None
        if not math.isfinite(max_framerate) or max_framerate <= 0:
            raise ValueError("LINGOSPEAK_AVATAR_VIDEO_MAX_FRAMERATE must be positive and finite")
    return rtc.VideoEncoding(max_bitrate=max_bitrate, max_framerate=max_framerate)


def _idle_frames_ahead(configured: int | None) -> int:
    """The config's value, else the environment's, else the default."""
    value: object = configured
    if value is None:
        value = os.environ.get(IDLE_FRAMES_AHEAD_ENV_VAR, "").strip() or None
    if value is None:
        return DEFAULT_IDLE_FRAMES_AHEAD
    low, high = IDLE_FRAMES_AHEAD_RANGE
    try:
        frames = int(str(value))
    except ValueError:
        frames = 0
    if not low <= frames <= high:
        raise ValueError(
            f"idle_frames_ahead / {IDLE_FRAMES_AHEAD_ENV_VAR} must be a whole "
            f"number from {low} to {high}, not {value!r}"
        )
    return frames


def _video_degradation_preference_from_env() -> rtc.DegradationPreference:
    """Avatar video degradation preference from the environment.

    Unset keeps the standing behaviour: maintain resolution. Leaving
    the field unset instead let the encoder's own default scale the
    raster down under bandwidth pressure (512 to 384 locally), which
    costs sharpness directly and lowers the spent bitrate with it;
    maintain-resolution keeps the raster and lets adaptation land on
    framerate and quantisation instead. A set value overrides the
    default outright and is validated against the known names.
    """
    raw = (os.environ.get("LINGOSPEAK_AVATAR_VIDEO_DEGRADATION_PREFERENCE") or "").strip().lower()
    if not raw:
        return rtc.DegradationPreference.MAINTAIN_RESOLUTION
    try:
        return _VIDEO_DEGRADATION_PREFERENCES[raw]
    except KeyError:
        raise ValueError(
            "LINGOSPEAK_AVATAR_VIDEO_DEGRADATION_PREFERENCE "
            f"{raw!r} is an unknown degradation preference: expected one of "
            "'balanced', 'maintain-framerate', 'maintain-resolution', "
            "'maintain-framerate-and-resolution'"
        ) from None


@dataclass(frozen=True)
class PlaybackScheduledEvent:
    """One yielded speech frame's customer-playback schedule.

    `play_at_ms` is absolute wall-clock epoch milliseconds: the frame's
    presented-audio time (its yield time plus `PRESENTATION_AUDIO_HOLD_MS`,
    the hold published audio receives in the runner) minus
    `play_at_lead_ms`. A `play_at_ms` already in the past means play that
    chunk immediately.
    """

    play_at_ms: int
    segment_seq: int
    frame_index: int
    sample_rate: int
    samples_per_frame: int


def _log_state_future_error(future) -> None:
    error = future.exception()
    if error is not None:
        log.warning("lingospeak engine set_state failed: %s", error)


def filter_non_tls_ice_servers(
    ice_servers: Iterable[rtc.IceServer],
) -> list[rtc.IceServer]:
    """Returns the given ICE servers with every TLS TURN (`turns:`) URL removed.

    STUN and TURN over UDP or TCP URLs keep their server, credentials and
    order; a server left with no URLs is dropped. The input servers are
    not mutated.
    """
    filtered: list[rtc.IceServer] = []
    for server in ice_servers:
        urls = [url for url in server.urls if not url.strip().lower().startswith("turns:")]
        if urls:
            filtered.append(
                rtc.IceServer(
                    urls=urls,
                    username=server.username,
                    password=server.password,
                )
            )
    return filtered


def non_tls_rtc_config(ice_servers: Iterable[rtc.IceServer]) -> rtc.RtcConfiguration:
    """Builds an RTC configuration whose ICE servers exclude TLS TURN.

    See `filter_non_tls_ice_servers` for the filtering rule. Raises
    `ValueError` when no non-TLS server remains: an empty ICE server
    list falls back to the servers the SFU advertises, TLS TURN
    included, so returning one would silently undo the exclusion.
    """
    filtered = filter_non_tls_ice_servers(ice_servers)
    if not filtered:
        raise ValueError(
            "no non-TLS ICE servers: ice_servers must keep at least one "
            "STUN or TURN (UDP/TCP) server"
        )
    return rtc.RtcConfiguration(ice_servers=filtered)


def _room_connect_options(config: LingospeakAvatarConfig) -> rtc.RoomOptions | None:
    """Room options for the worker connection, or `None` for the default connect.

    The default returns `None`, so the caller connects with no options
    and the server-advertised ICE servers apply unchanged. The opt-in
    (`config.exclude_tls_turn_servers`) requires `config.ice_servers`,
    the server's advertised list as the deployment knows it, and fails
    instead of silently falling back to the advertised TLS TURN server
    when no non-TLS server remains.
    """
    if not config.exclude_tls_turn_servers:
        return None
    if config.ice_servers is None:
        raise ValueError(
            "exclude_tls_turn_servers requires ice_servers on "
            "LingospeakAvatarConfig: pass the server's advertised ICE "
            "server list so its TLS TURN (`turns:`) entries can be excluded"
        )
    filtered = filter_non_tls_ice_servers(config.ice_servers)
    if not filtered:
        raise ValueError(
            "exclude_tls_turn_servers left no non-TLS ICE servers: "
            "ice_servers must keep at least one STUN or TURN (UDP/TCP) server"
        )
    return rtc.RoomOptions(rtc_config=rtc.RtcConfiguration(ice_servers=filtered))


async def _connect_worker_room(
    room: rtc.Room, url: str, token: str, config: LingospeakAvatarConfig
) -> None:
    """Connects the worker room, applying the config's non-TLS ICE opt-in if set."""
    options = _room_connect_options(config)
    if options is None:
        await room.connect(url, token)
    else:
        await room.connect(url, token, options=options)


# Environment name carrying the serving container image digest into
# the worker process. The supervisor/launcher sets it at roll time
# from the deployment contract; it is never derived or invented here,
# and when it is absent the attribute is simply not published.
IMAGE_DIGEST_ENV_VAR = "LINGOSPEAK_IMAGE_DIGEST"

# Seconds the served-by publish waits for the first picture and the
# first sound of the call, and then for a quiet moment (the first
# playback-finished), before it runs anyway. The whole wait is bounded
# well under the shortest gate capture, so the values still land long
# before the gate reads them at capture end.
SERVED_BY_MEDIA_WAIT_S = 5.0
SERVED_BY_QUIET_WAIT_S = 3.0


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _prepared_helper_sha256(helper: Path) -> str | None:
    """Helper digest prepared at image build in `<helper>.sha256`.

    The file sits next to the helper binary, so the digest reaches the
    worker without an environment name. An image build may write it
    (and check it matches the helper); a missing or malformed file
    yields None and the caller hashes the helper instead (long after
    the call start; see the worker publish task).
    """
    try:
        text = Path(str(helper) + ".sha256").read_text(encoding="utf-8")[:256]
    except OSError:
        return None
    parts = text.strip().split()
    if not parts:
        return None
    digest = parts[0].strip().lower()
    if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
        return digest
    return None


def _served_by_attributes(config: LingospeakAvatarConfig) -> dict[str, str]:
    """Participant attributes identifying the build serving this worker.

    The keys are the flat served-by names the quality gate reads back:
    `plugin_version` from this package, `helper_sha256` from the
    `<helper>.sha256` file prepared at image build (hashed from the
    resolved helper binary only when that file is missing or
    malformed), and `image_digest` from the `LINGOSPEAK_IMAGE_DIGEST`
    environment name when the deployment supplied one. A value that
    cannot be known is omitted, never invented, so a reader can refuse
    the call by the missing name.
    """
    attributes: dict[str, str] = {"plugin_version": __version__}
    try:
        helper = config.resolved_helper()
    except ValueError:
        helper = None
    if helper is not None:
        prepared = _prepared_helper_sha256(helper)
        if prepared is not None:
            attributes["helper_sha256"] = prepared
        else:
            try:
                attributes["helper_sha256"] = _sha256_file(helper)
            except OSError:
                log.warning("served-by: helper binary %s could not be hashed", helper)
    image_digest = os.environ.get(IMAGE_DIGEST_ENV_VAR, "").strip()
    if image_digest:
        attributes["image_digest"] = image_digest
    return attributes


async def _publish_served_by_attributes(room, config: LingospeakAvatarConfig) -> None:
    """Publishes the served-by attributes on the worker participant.

    Rooms/participants without an attribute setter (older test fakes)
    keep working unchanged; the attributes simply stay unpublished.
    Any failure is logged and swallowed: reporting what build is
    serving must never reach the call itself.
    """
    try:
        setter = getattr(getattr(room, "local_participant", None), "set_attributes", None)
        if not callable(setter):
            return
        attributes = await asyncio.to_thread(_served_by_attributes, config)
        result = setter(attributes)
        if inspect.isawaitable(result):
            await result
    except asyncio.CancelledError:
        raise
    except Exception:
        log.warning("served-by: attributes could not be published", exc_info=True)


def _start_generator_creation(
    config: LingospeakAvatarConfig,
    *,
    engine: Engine | None,
    on_engine_fatal=None,
    metering: MeteringSession | None = None,
) -> asyncio.Task | None:
    """Starts generator creation off the event loop unless an engine was supplied.

    Only the generator is created in the thread: its construction
    creates the subprocess engine and blocks until the helper reports
    ready (package and encoder load), and that part is thread-safe.
    The thread then runs the first pump batch itself, which loads and
    warms the models: that cold cost used to land at the first
    iteration, after the connect, so starting it here overlaps it with
    the connect instead. Receiver construction, RPC registration, and
    runner assembly touch the room and the event loop, so they stay on
    the caller after the connect (see `_make_runner(..., generator=...)`).
    A supplied engine needs no creation wait, so the caller builds the
    generator itself. Returns the task, or None. On failure the caller
    discards any generator the thread did create before re-raising
    (see `_discard_generator_task`)."""

    def _create_and_warm() -> LingospeakVideoGenerator:
        session: dict[str, Any] = {} if metering is None else {"metering": metering}
        generator = LingospeakVideoGenerator(
            config,
            engine=None,
            on_engine_fatal=on_engine_fatal,
            **session,
        )
        # No audio can arrive before the runner starts (the receiver is
        # assembled after the connect), so this pump only loads and warms
        # the models; frames are not expected, but any drawn are handed
        # to the iteration warm-up instead of dropped, and a failure is
        # replayed through its handling there.
        try:
            frames = generator._engine.pump_frames()
        except EngineError as exc:
            generator._pre_warm_error = exc
        else:
            generator._pre_warm_frames = list(frames)
            # The iteration warm-up also draws one idle frame (see
            # `_warmup`): on a cold, contended host that first idle draw
            # has taken seconds, and it sits between the connect and the
            # first yielded frame, which is what triggers track
            # publication. Draw it here too, while the connect overlaps,
            # and hand it to the warm-up for the same tagging; a failure
            # leaves the warm-up's own attempt in place, exactly as a
            # warm-up idle failure is only logged today.
            try:
                generator._pre_warm_idle = generator._engine.idle_frame(generator._idle_serial())
            except EngineError:
                generator._pre_warm_idle_failed = True
        return generator

    if engine is not None:
        return None
    return asyncio.create_task(asyncio.to_thread(_create_and_warm))


async def _discard_generator_task(task: asyncio.Task | None) -> None:
    """Closes a generator created by a failed start, if the thread finished one.

    A cancellation while waiting is recorded and drained shielded:
    the creation thread still finishes its generator, which is then
    closed (collecting its helper) before the cancellation re-raises.
    """
    if task is None:
        return
    failure: BaseException | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if failure is None:
                failure = exc
        except BaseException:
            break
    if not task.done() or task.cancelled() or task.exception() is not None:
        if failure is not None:
            raise failure
        return
    try:
        await task.result().aclose()
    except Exception:
        log.warning("failed to close generator from a failed start", exc_info=True)
    except BaseException as exc:
        if failure is None:
            failure = exc
    if failure is not None:
        raise failure


@dataclass
class LingospeakAvatarConfig:
    """Everything a LingoSpeak avatar worker needs, with no path or credential baked in.

    `avatar_package` is a `.lsavatar` file or folder. `encoder_resource` defaults to the
    helper's own default location when omitted. `url` and `token` join the worker to its
    room (minted server-side, passed in as config only). The remaining fields mirror the
    engine and the published tracks: 512x512 video at 25 fps (the engine's frame period
    is 40 ms), one 48 kHz audio track, H264 video, and a yield queue capped at 125
    frames by default (five seconds at 25 fps; a larger pumped batch waits pending
    instead of dropping speech frames). `sender_identity` is the one
    participant identity whose audio the avatar accepts: required on a
    standalone worker (claim-bound in hosted mode), and in Agents mode bound
    to the `start()`-calling agent, where a preset value must match it.
    `publish_audio=False` selects customer playback: the avatar publishes
    video only, and the generator emits `playback_scheduled` events whose
    `play_at_ms` (absolute epoch milliseconds) is each frame's
    presented-audio time (yield time plus `PRESENTATION_AUDIO_HOLD_MS`)
    minus `play_at_lead_ms` (default 200).
    `exclude_tls_turn_servers=True` with `ice_servers` set to the server's
    advertised list connects the worker room with an explicit RTC config
    keeping only STUN and TURN over UDP or TCP servers, dropping every
    `turns:` URL. Off by default, so the advertised servers apply unchanged.

    Hosted billing is off unless `hosted_billing` is set, a hosted lease is
    supplied, or `LINGOSPEAK_HOSTED_BILLING` forces it on. The lease and the
    interval reporter are metering inputs only and carry no room credential.
    """

    avatar_package: str | Path = ""
    encoder_resource: str | Path | None = None
    helper_binary: str | Path | None = None
    identity: str = DEFAULT_AVATAR_IDENTITY
    sender_identity: str | None = None
    url: str | None = None
    token: str | None = None
    width: int = 512
    height: int = 512
    fps: float = 25.0
    audio_rate: int = OUTPUT_AUDIO_RATE
    audio_channels: int = 1
    codec: str = "h264"
    max_queued_frames: int = 125
    # Pictures drawn ahead of presentation; None reads
    # LINGOSPEAK_AVATAR_IDLE_FRAMES_AHEAD, then 3. Allowed: 3 to 25.
    idle_frames_ahead: int | None = None
    max_segment_seconds: float = 120.0
    hosted_billing: bool = False
    hosted_lease: HostedLease | None = None
    interval_reporter: IntervalReporter | None = None
    report_key: str = ""
    meter_report_interval_s: float = 5.0
    caller_disconnect_grace_s: float = DEFAULT_CALLER_DISCONNECT_GRACE_S
    caller_gone_end_s: float = DEFAULT_CALLER_GONE_END_S
    meter_run_id: str = ""
    meter_run_digest: str = ""
    meter_scenario_digest: str = ""
    meter_helper_digest: str = ""
    meter_avatar_digest: str = ""
    publish_audio: bool = True
    play_at_lead_ms: int = 200
    ice_servers: Sequence[rtc.IceServer] | None = None
    exclude_tls_turn_servers: bool = False

    def resolved_url(self) -> str | None:
        """The worker room URL from config, or the `LIVEKIT_URL` environment name."""
        return self.url or os.environ.get("LIVEKIT_URL")

    def resolved_token(self) -> str | None:
        """The worker room token from config, or the `LIVEKIT_TOKEN` environment name.

        The value is returned to the caller that will connect with it. It is never
        logged by this package.
        """
        return self.token or os.environ.get("LIVEKIT_TOKEN")

    def resolved_hosted_lease(self) -> HostedLease | None:
        """The configured lease, or the lease JSON in `LINGOSPEAK_HOSTED_LEASE_JSON`.

        An invalid environment lease is a misconfiguration and raises instead of
        silently falling back to unbilled media.
        """
        if self.hosted_lease is not None:
            return self.hosted_lease
        raw = os.environ.get("LINGOSPEAK_HOSTED_LEASE_JSON")
        if not raw:
            return None
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise ValueError("LINGOSPEAK_HOSTED_LEASE_JSON is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("LINGOSPEAK_HOSTED_LEASE_JSON must be a JSON object")
        try:
            return HostedLease.from_dict(payload)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("LINGOSPEAK_HOSTED_LEASE_JSON is not a valid hosted lease") from exc

    def hosted_billing_enabled(self) -> bool:
        """Whether hosted metering applies.

        `LINGOSPEAK_HOSTED_BILLING=off` is a kill switch and `=on` forces
        billing on. Otherwise the config flag or a resolved lease enables it.
        """
        setting = (os.environ.get("LINGOSPEAK_HOSTED_BILLING") or "").strip().lower()
        if setting == "off":
            return False
        if setting == "on":
            return True
        return bool(self.hosted_billing or self.resolved_hosted_lease() is not None)

    def validate_hosted_start(self) -> None:
        """Fails before any media when hosted billing is on without a live lease."""
        _validate_publish_audio(self)
        if not self.hosted_billing_enabled():
            return
        lease = self.resolved_hosted_lease()
        if lease is None:
            raise RuntimeError(
                "hosted billing is enabled but no hosted lease was provided: media will not start"
            )
        expires = getattr(lease, "expires_at_unix_ms", None)
        if expires is not None and expires <= time.time() * 1000:
            raise RuntimeError("hosted lease already expired: media will not start")
        stop_after = getattr(lease, "stop_after_ms", None)
        if stop_after is not None and stop_after <= 0:
            raise RuntimeError("hosted lease already expired: media will not start")
        if not self._reporter_configured():
            raise RuntimeError(_REPORTER_NOT_CONFIGURED)

    def _reporter_configured(self) -> bool:
        """True when an injected reporter or the service env pair is present."""
        if self.interval_reporter is not None:
            return True
        return bool(
            os.environ.get("LINGOSPEAK_BILLING_SERVICE_URL")
            and os.environ.get("LINGOSPEAK_SERVICE_TOKEN")
        )

    def create_metering_session(self) -> MeteringSession | None:
        """Builds the hosted metering session for this config, or `None` when off."""
        if not self.hosted_billing_enabled():
            return None
        lease = self.resolved_hosted_lease()
        reporter = self.interval_reporter
        if reporter is None:
            service_url = os.environ.get("LINGOSPEAK_BILLING_SERVICE_URL")
            service_token = os.environ.get("LINGOSPEAK_SERVICE_TOKEN")
            if service_url and service_token:
                reporter = HttpServiceReporter(
                    service_url, service_token, report_key=self.report_key or None
                )
            else:
                raise RuntimeError(_REPORTER_NOT_CONFIGURED)
        if lease is not None and not getattr(lease, "worker_id", None):
            lease = replace(lease, worker_id=self.identity)

        def _on_stop(*args: object, **kwargs: object) -> None:
            candidate = kwargs.get("reason")
            if candidate is None and args:
                candidate = args[0]
            reason = getattr(candidate, "stop_reason", candidate)
            reason = getattr(reason, "value", reason)
            lease_id = getattr(lease, "lease_id", None) if lease is not None else None
            # The guard fires this once per session (see LeaseGuard.stop
            # and check), so this stays one error per call, never a loop:
            # metering has stopped and the avatar session ends with it.
            log.error(
                "hosted metering stopped: reason=%s lease_id=%s; "
                "the avatar session ends here. Check: %s",
                reason,
                lease_id,
                _METERING_STOP_CHECKS.get(str(reason), _METERING_STOP_CHECKS["stopped"]),
            )

        guard = LeaseGuard(lease, enabled=True)
        return MeteringSession(
            guard,
            reporter,
            report_interval_s=self.meter_report_interval_s,
            caller_disconnect_grace_s=self.caller_disconnect_grace_s,
            caller_gone_end_s=self.caller_gone_end_s,
            on_stop=_on_stop,
            run_id=self.meter_run_id,
            run_digest=self.meter_run_digest,
            scenario_digest=self.meter_scenario_digest,
            helper_digest=self.meter_helper_digest,
            avatar_digest=self.meter_avatar_digest,
        )

    def resolved_helper(self) -> Path:
        """The helper binary path from config, `LINGOSPEAK_HELPER_BIN`, or PATH."""
        candidate = (
            self.helper_binary
            or os.environ.get("LINGOSPEAK_HELPER_BIN")
            or shutil.which("lingospeak-avatar-helper")
        )
        if not candidate:
            raise ValueError(
                "no lingospeak-avatar-helper binary configured: set "
                "LingospeakAvatarConfig.helper_binary, the LINGOSPEAK_HELPER_BIN "
                "environment variable, or put the binary on PATH (download: "
                "https://github.com/LingoSpeak/livekit-plugins-lingospeak/releases)"
            )
        return Path(candidate)

    def create_engine(self) -> Engine:
        """Starts the helper subprocess for this config's package."""
        package = self.avatar_package or os.environ.get("LINGOSPEAK_AVATAR_PACKAGE", "")
        if not package:
            raise ValueError(
                "an avatar package is required: set LingospeakAvatarConfig.avatar_package "
                "or the LINGOSPEAK_AVATAR_PACKAGE environment variable"
            )
        encoder = self.encoder_resource or os.environ.get("LINGOSPEAK_ENCODER_RESOURCE")
        return SubprocessEngine(self.resolved_helper(), package, encoder)

    def avatar_options(self) -> AvatarOptions:
        """The runner options for the published tracks."""
        return AvatarOptions(
            video_width=self.width,
            video_height=self.height,
            video_fps=self.fps,
            audio_sample_rate=self.audio_rate,
            audio_channels=self.audio_channels,
        )


def _memoryview_typecode(samples: memoryview) -> tuple[str, bool]:
    """The item typecode of a memoryview and whether it is byte-swapped here."""
    fmt = samples.format or "B"
    typecode = fmt.lstrip("<>@=")
    swapped = (fmt[0] == ">" and sys.byteorder == "little") or (
        fmt[0] == "<" and sys.byteorder == "big"
    )
    return typecode, swapped


def _sanitize_floats(values: array) -> array:
    """Maps non-finite float samples to silence and clamps to [-1, 1]."""
    return array(
        "f",
        (0.0 if not math.isfinite(value) else max(-1.0, min(1.0, value)) for value in values),
    )


def _pcm_to_interleaved_float(samples: PcmSamples) -> array:
    """Converts a PCM buffer to interleaved mono-rate float samples in [-1, 1].

    Memoryviews dispatch on their item format (`h`, `f`, or `d`) before
    the bytes-like branch, so a float memoryview is never misread as
    int16 bytes. Anything unsupported is a `TypeError`.
    """
    if isinstance(samples, memoryview):
        typecode, swapped = _memoryview_typecode(samples)
        if typecode == "h":
            return int16_to_float(samples.tobytes())
        if typecode in ("f", "d"):
            raw = array(typecode)
            raw.frombytes(samples.tobytes())
            if swapped:
                raw.byteswap()
            return _sanitize_floats(array("f", raw))
        if typecode in ("B", "b"):
            return int16_to_float(samples.tobytes())
        raise TypeError(
            f"push_pcm memoryview must have item format 'h', 'f' or 'd', got {samples.format!r}"
        )
    if isinstance(samples, (bytes, bytearray)):
        return int16_to_float(bytes(samples))
    dtype = str(getattr(samples, "dtype", ""))
    if dtype == "int16":
        return int16_to_float(samples.tobytes())
    if dtype == "float32":
        raw = array("f")
        raw.frombytes(samples.tobytes())
        return _sanitize_floats(raw)
    if dtype == "float64":
        raw = array("d")
        raw.frombytes(samples.tobytes())
        return _sanitize_floats(array("f", raw))
    if isinstance(samples, array) and samples.typecode == "h":
        return int16_to_float(samples.tobytes())
    if isinstance(samples, array) and samples.typecode in ("f", "d"):
        return _sanitize_floats(array("f", samples))
    raise TypeError(
        "push_pcm samples must be int16 or float PCM: bytes, bytearray, "
        "memoryview, array('h'), array('f'), array('d'), or a numpy-like "
        f"int16/float32/float64 buffer, got {type(samples).__name__}"
    )


def _validate_sample_rate(sample_rate: int, name: str = "sample_rate", *, min_rate: int = 1) -> int:
    """Requires a real integer sample rate in a sane range."""
    if type(sample_rate) is not int or not (min_rate <= sample_rate <= 384000):
        raise ValueError(
            f"{name} must be an integer between {min_rate} and 384000, got {sample_rate!r}"
        )
    return sample_rate


def _validate_lead_ms(play_at_lead_ms: int) -> int:
    """Requires a real integer lead in milliseconds between 0 and 5000."""
    if type(play_at_lead_ms) is not int or not (0 <= play_at_lead_ms <= 5000):
        raise ValueError(
            f"play_at_lead_ms must be an integer between 0 and 5000, got {play_at_lead_ms!r}"
        )
    return play_at_lead_ms


def _scheduled_play_at_ms(
    anchor_epoch_ms: int, anchor_mono_s: float, now_mono_s: float, lead_ms: int
) -> int:
    """Epoch milliseconds for one frame: presented-audio time minus lead.

    Presented-audio time is the monotonic yield time plus
    `PRESENTATION_AUDIO_HOLD_MS`, the hold the published runner applies
    to pushed audio, so the customer schedule aligns with the same held
    video as published audio. With a zero lead this is exactly the
    published presented time for the frame.
    """
    return (
        anchor_epoch_ms
        + round((now_mono_s - anchor_mono_s) * 1000)
        + PRESENTATION_AUDIO_HOLD_MS
        - lead_ms
    )


def _validate_publish_audio(
    config: LingospeakAvatarConfig, metering: MeteringSession | None = None
) -> None:
    """Refuses customer playback combined with hosted billing.

    Hosted `speaking_ms` is priced from worker-reported played speech. In
    customer mode the worker cannot observe customer playout, so hosted
    accounting would bill scheduled speech instead of played speech.
    """
    publish_audio = getattr(config, "publish_audio", True)
    if type(publish_audio) is not bool:
        raise ValueError(f"publish_audio must be a bool, got {publish_audio!r}")
    if publish_audio:
        return
    metering_enabled = metering is not None and getattr(metering, "enabled", False)
    if metering_enabled or config.hosted_billing_enabled():
        raise RuntimeError(
            "customer playback (publish_audio=False) cannot be combined with "
            "hosted billing: hosted speaking time is billed from played speech, "
            "which the worker cannot observe in customer playback mode"
        )


def _downmix_to_mono(values: array, num_channels: int) -> array:
    """Averages interleaved multi-channel samples down to mono."""
    if num_channels == 1:
        return values
    mono = array("f")
    for start in range(0, len(values) - num_channels + 1, num_channels):
        frame = values[start : start + num_channels]
        mono.append(sum(frame) / num_channels)
    return mono


def _pcm_to_mono_float(samples: PcmSamples, num_channels: int) -> array:
    """Converts a PCM buffer to mono float samples in [-1, 1].

    Accepts little-endian int16 bytes-like data, memoryviews of `h`, `f`
    or `d` items, `array` buffers of type `h`, `f` or `d`, and numpy-like
    buffers with an int16, float32 or float64 dtype. Multi-channel
    buffers are downmixed by averaging each frame's channels. Anything
    else is a `TypeError`. A trailing partial frame is dropped; the
    generator's `push_pcm` path carries partial frames across calls
    instead (see `LingospeakVideoGenerator.push_pcm`).
    """
    if num_channels < 1:
        raise ValueError("num_channels must be at least 1")
    return _downmix_to_mono(_pcm_to_interleaved_float(samples), num_channels)


@dataclass
class _SegmentState:
    """One reply segment's producer and consumer accounting.

    Segments are pipelined: a producer may push and flush the next
    segment before the iterator has yielded the previous segment's end,
    so every flag and counter lives per segment, never in scalars shared
    across segments.
    """

    seq: int
    flushed: bool = False
    end_pending: bool = False
    end_interrupted: bool = False
    end_after_frame: bool = False
    ends_reply_yielded: bool = False
    idle_after_reply_end: int = 0
    started: bool = False
    # Monotonic time of the first speech yield (the segment head), for
    # the segment-head sound hold; None until started.
    head_started_mono_s: float | None = None
    fed_chunks: int = 0
    start_gate_expired: bool = False
    heard_frames: int = 0
    finished_ms: int | None = None
    implicit: bool = False
    input_samples: int = 0
    schedule_anchor_epoch_ms: int | None = None
    schedule_anchor_mono_s: float | None = None
    last_play_at_ms: int | None = None
    input_done: bool = False
    # Pictures held under this reply's sound: all of them, the run since
    # the last picture shown, and the longest run.
    held_frames: int = 0
    hold_run: int = 0
    longest_hold: int = 0


class LingospeakVideoGenerator(
    VideoGenerator,
    rtc.EventEmitter[Literal["playback_started", "playback_finished", "playback_scheduled"]],
):
    """Avatar frames for one avatar, driven by the Agents audio contract.

    `push_audio` feeds the renderer in 40 ms chunks on one serialized executor thread (the
    helper owns the only other thread that touches it). The async iterator pumps
    that same executor, paces yielded frames at the configured video rate, yields idle
    frames while no reply is open, and ends each segment right after its last frame.
    """

    _debug_frames = False
    _schedule_sender: _PlaybackScheduleSender | None

    def __init__(
        self,
        config: LingospeakAvatarConfig,
        *,
        engine: Engine | None = None,
        metering: MeteringSession | None = None,
        on_engine_fatal: Callable[[], None] | None = None,
        frame_tap_dir: str | Path | None = None,
    ) -> None:
        """Starts the generator for `config`.

        Creates the companion program process unless `engine` is given.
        `metering` overrides the config's hosted metering session; without
        it, a session is built from the config when hosted billing applies
        (`None` otherwise). `on_engine_fatal`, when given, is called with
        no arguments once the engine failure budget is exhausted.
        """
        super().__init__()
        self._config = config
        _validate_lead_ms(config.play_at_lead_ms)
        _validate_publish_audio(config, metering)
        if metering is not None:
            self.metering = metering
        else:
            config.validate_hosted_start()
            self.metering = config.create_metering_session()
        self._idle_frames_ahead = _idle_frames_ahead(config.idle_frames_ahead)
        self._engine = engine if engine is not None else config.create_engine()
        self._poking = False
        self._watch_drawing()
        tap_root = frame_tap_dir if frame_tap_dir is not None else frame_tap_dir_from_env()
        self._tap: FrameTap | None = None
        if tap_root:
            tap = FrameTap(tap_root)
            self._tap = tap if tap.enabled else None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lingospeak-engine")
        self._on_engine_fatal = on_engine_fatal
        self._consecutive_engine_errors = 0
        self._fatal = False
        self._fatal_finished = False
        self._closed = False
        self._queue: deque = deque()
        self._pending: deque = deque()
        self._fed_chunks = 0
        self._credit_yielded = 0
        # Fed audio whose picture has not arrived, one (segment, rate,
        # samples) per engine frame. The first `_sound_ahead` entries have
        # already played under a held picture.
        self._unheard: deque[tuple[_SegmentState, int, array]] = deque()
        self._sound_ahead = 0
        self._held_run = 0
        # The newest picture that arrived after its sound had played,
        # with the slot index of its sound within its segment.
        self._behind: tuple[_SegmentState, Any, int] | None = None
        # The same for a poke still drawing: the picture messages read so
        # far, the epoch it was started in, how many have been counted, and
        # the one shown early.
        self._drawing: list[bytes] = []
        self._drawing_epoch = -1
        self._drawn_seen = 0
        self._previewed: int | None = None
        self._credit_event: asyncio.Event | None = None
        self._start_gate_event: asyncio.Event | None = None
        self._generating = False
        self.stats = {
            "frames_yielded": 0,
            "frames_dropped": 0,
            "idle_frames": 0,
            "segments": 0,
            "interrupts": 0,
            "engine_errors": 0,
            "engine_fatal": 0,
            "audio_frames_yielded": 0,
            "audio_samples_yielded": 0,
            "held_sound_frames": 0,
            "head_sound_holds": 0,
            "longest_held_sound_ms": 0,
            "late_pictures_dropped": 0,
            "scheduled_frames": 0,
            "lease_stops": 0,
            "lease_dropped_audio": 0,
            "last_heard_ms": 0,
        }
        self._inbuf = array("f")
        self._inbuf_rate: int | None = None
        self._segments: deque[_SegmentState] = deque()
        self._producer_segment: _SegmentState | None = None
        self._next_segment_seq = 0
        self._pcm_byte_carry = b""
        self._pcm_sample_carry = array("f")
        self._out_resampler: Resampler | None = None
        self._out_rate: int | None = None
        self._next_due: float | None = None
        self._epoch = 0
        self._closing_drain_pending = False
        # Digests of closing pictures already presented in the current
        # drain episode, so a regenerated closing batch (a second
        # interrupt rewound the engine to the same anchor) never
        # presents the same pictures twice.
        self._presented_closing: set[bytes] = set()
        self._closing_tail: deque = deque()
        # Handed-out frame serials for anchored interrupts: every frame the
        # engine hands this generator takes the next serial (frames dropped
        # on an epoch change included, so the count stays aligned with the
        # helper's), and the last serial actually yielded downstream is what
        # an anchored interrupt names (see `_interrupt_serial`).
        self._next_serial = 0
        self._last_yielded_serial: int | None = None
        # The last serial the runner actually pushed to the synchronizer
        # (see `note_presented_frame`): presentation lags yielding by the
        # runner hold and the synchronizer queue, and a clear drops both,
        # so an anchored interrupt names this serial, and the closing
        # drain repeats this picture, instead of the last yielded one.
        self._last_presented_serial: int | None = None
        self._last_presented_frame: tuple | None = None
        self._last_yielded_epoch = -1
        self._closing_lease_stopped = False
        self._topup_task: asyncio.Task | None = None
        self._closing_poke_task: asyncio.Future | None = None
        self._midsegment_waits = 0
        # The last yielded non-speech picture (BGRA bytes, width, height),
        # repeated paced while a transition poke draws in the background
        # (see the producer branch in `_generate_loop` and
        # `_drain_closing_frames`): capture keeps its cadence instead of
        # waiting out the poke, and the presented picture is the same hold
        # the encoder showed during the wait.
        # The last yielded frame of any kind, repeated during the closing
        # drain while its poke draws: the hold stays on the last presented
        # picture (speech or closing) instead of cutting to an older rest pose.
        self._last_yielded_frame: tuple[bytes, int, int] | None = None
        # Per-segment frame-yield kind counts, summarized in one INFO
        # line per reply (see `_flush_yield_summary`). Keyed by segment
        # seq; None counts yields with no open segment (idle between
        # replies).
        self._yield_counts: dict[int | None, dict[str, int]] = {}
        self._yield_summary_key: int | None = None
        self._yield_summary_pending = False
        self._warmed = False
        # Set by the creation thread when it pre-warmed the engine (see
        # `_start_generator_creation`); None on the synchronous path.
        self._pre_warm_frames: list | None = None
        self._pre_warm_error: EngineError | None = None
        self._pre_warm_idle: EngineFrame | None = None
        self._pre_warm_idle_failed = False
        self._desired_state: AvatarState = "idle"
        self._sent_state: AvatarState = "idle"
        self._debug_frames = log.isEnabledFor(logging.DEBUG)

    @property
    def frame_tap_dir(self) -> Path | None:
        """The dev frame-tap subfolder for this generator, or None when off."""
        return self._tap.dir if self._tap is not None else None

    @property
    def current_state(self) -> AvatarState:
        """The last state queued for the engine (`idle` until one is queued)."""
        return self._sent_state

    def _is_speaking(self) -> bool:
        if self._producer_segment is not None:
            return True
        segment = self._yield_segment()
        return bool(segment is not None and segment.started)

    def _yield_segment(self) -> _SegmentState | None:
        """The oldest unended segment, the one frames are attributed to."""
        return self._segments[0] if self._segments else None

    def _new_segment(self, *, count_stat: bool = True, implicit: bool = False) -> _SegmentState:
        segment = _SegmentState(seq=self._next_segment_seq, implicit=implicit)
        self._next_segment_seq += 1
        self._segments.append(segment)
        if count_stat:
            self.stats["segments"] += 1
        return segment

    def _producer_for_push(self) -> _SegmentState:
        """The segment new samples belong to, opening one when the previous
        segment is flushed or already owes its end."""
        segment = self._producer_segment
        if segment is None or segment.flushed or segment.end_pending:
            oldest = self._yield_segment()
            if segment is None and oldest is not None and oldest.implicit:
                self._segments.popleft()
            segment = self._new_segment()
            self._producer_segment = segment
        return segment

    def set_state(self, state: AvatarState) -> None:
        """Sets the avatar state and sends it to the engine as one u8 byte.

        Unknown states raise `ValueError`. Speech wins over listening: a
        `listening` request made while the avatar is itself speaking is
        remembered and applied when the segment ends, never sent to the
        engine during speech. Like `clear_buffer`, this runs synchronously
        and queues the engine write on the same single-thread executor, so
        state writes stay ordered with feeds and interrupts. A companion
        program without reported state support never receives the byte:
        the state is still recorded here (`current_state`), and one
        warning names the minimum companion program version.
        """
        _avatar_state_code(state)
        self._desired_state = state
        self._submit_pending_state()

    def _submit_pending_state(self) -> None:
        """Queues the desired state on the engine executor when it differs
        from the last state sent and is not listening during speech."""
        if self._closed or self._desired_state == self._sent_state:
            return
        if self._desired_state == "listening" and self._is_speaking():
            return
        code = _AVATAR_STATE_CODES[self._desired_state]
        self._sent_state = self._desired_state
        future = self._executor.submit(self._engine.set_state, code)
        future.add_done_callback(_log_state_future_error)

    def _run_engine(self, fn, *args):
        loop = asyncio.get_running_loop()
        return loop.run_in_executor(self._executor, fn, *args)

    def _note_engine_error(self, exc: EngineError, what: str) -> bool:
        """Counts one engine failure; returns True once the failure is fatal.

        A dead helper fails every call, so consecutive failures are the
        signal: the first two are logged and retried by the caller, the
        third marks the generator fatal. A successful call resets the
        count, so transient failures never stop the avatar.
        """
        self.stats["engine_errors"] += 1
        self._consecutive_engine_errors += 1
        log.warning("lingospeak engine %s failed: %s", what, exc)
        if self._consecutive_engine_errors >= ENGINE_ERROR_BUDGET and not self._fatal:
            self._fatal = True
            self.stats["engine_fatal"] += 1
            return True
        return self._fatal

    def _note_engine_success(self) -> None:
        self._consecutive_engine_errors = 0

    async def _run_engine_counted(self, what: str, fn, *args) -> bool:
        """Runs one engine call from a push path; False when it failed."""
        try:
            await self._run_engine(fn, *args)
        except EngineError as exc:
            self._note_engine_error(exc, what)
            return False
        self._note_engine_success()
        return True

    async def _finish_fatal(self) -> None:
        """Flushes the final metered interval, then notifies the owner once.

        Metering closes first (final flush, watchdog stopped, no renewal
        after this point) so teardown triggered by the callback cannot
        cancel the drain. The callback then disconnects the worker room
        or shuts the job down, ending the session within one loop turn.
        """
        if self._fatal_finished:
            return
        self._fatal_finished = True
        if self.metering is not None:
            try:
                await self.metering.aclose()
            except Exception as exc:
                log.warning("hosted metering close after engine death failed: %s", exc)
        callback = self._on_engine_fatal
        if callback is not None:
            try:
                callback()
            except Exception:
                log.warning("avatar engine fatal callback failed", exc_info=True)

    def _accepting_audio(self) -> bool:
        """False when closed or dropped by a dead hosted lease."""
        if self._closed:
            return False
        if self.metering is not None and self.metering.enabled and not self.metering.guard.check():
            self.stats["lease_dropped_audio"] += 1
            return False
        return True

    async def push_audio(self, frame: rtc.AudioFrame | AudioSegmentEnd) -> None:
        """Feeds one audio frame, or flushes/interrupts the segment on its end marker.

        An audio frame's `sample_rate` must be an integer of at least 1000
        and at most 384000, or `ValueError` is raised. After close, or
        while a hosted lease is dead, audio is dropped silently instead
        of raised."""
        if not self._accepting_audio():
            return
        if isinstance(frame, AudioSegmentEnd):
            if frame.interrupted:
                self._interrupt_local()
                await self._run_engine_counted(
                    "interrupt", self._engine.interrupt, self._interrupt_serial()
                )
            else:
                await self._flush_segment()
            return
        _validate_sample_rate(frame.sample_rate, min_rate=1000)
        data = frame.data.tobytes() if hasattr(frame.data, "tobytes") else bytes(frame.data)
        samples = _pcm_to_mono_float(data, frame.num_channels)
        await self._push_float_samples(samples, frame.sample_rate)

    async def push_pcm(
        self, samples: PcmSamples, sample_rate: int, *, num_channels: int = 1
    ) -> None:
        """Feeds raw PCM audio with no LiveKit frame or `AgentSession` involved.

        `samples` (`PcmSamples`) is an int16 or float buffer (see
        `_pcm_to_mono_float` for the accepted types) at `sample_rate`, in
        any chunking. Samples are
        buffered into 40 ms engine chunks at that rate and the published
        voice is resampled to the configured output rate, exactly as on
        the `push_audio` path. Call `flush_segment()` at the end of a
        reply, and do not mix both paths inside one segment. Chunking
        may split anywhere inside a segment, including mid-sample (odd
        trailing bytes) and mid-frame (partial multi-channel frames):
        remainders carry to the next call, and a trailing partial
        sample or frame at segment end is dropped. Float samples
        outside [-1, 1] are clamped and non-finite samples become
        silence. The sample rate must stay constant within a segment;
        call `flush_segment()` before changing it. A segment longer
        than `LingospeakAvatarConfig.max_segment_seconds` is
        interrupted instead of being fed without bound (a zero or
        negative `max_segment_seconds` disables that limit).
        """
        _validate_sample_rate(sample_rate)
        float_samples = self._push_pcm_to_mono(samples, num_channels)
        if not float_samples:
            return
        if not self._accepting_audio():
            return
        await self._push_float_samples(float_samples, sample_rate)

    def _push_pcm_to_mono(self, samples: PcmSamples, num_channels: int) -> array:
        """Converts one `push_pcm` buffer, carrying split remainders across calls.

        Holds a trailing odd byte for int16 bytes-like input and trailing
        partial multi-channel frames, so any chunking inside a segment
        matches one whole-buffer push. Carries reset at segment flush
        and interrupt.
        """
        if num_channels < 1:
            raise ValueError("num_channels must be at least 1")
        if isinstance(samples, (bytes, bytearray)) or (
            isinstance(samples, memoryview) and _memoryview_typecode(samples)[0] in ("B", "b", "h")
        ):
            data = self._pcm_byte_carry + bytes(samples)
            if len(data) % 2:
                self._pcm_byte_carry = data[-1:]
                data = data[:-1]
            else:
                self._pcm_byte_carry = b""
            values = int16_to_float(data)
        else:
            values = _pcm_to_interleaved_float(samples)
        if num_channels == 1:
            return values
        combined = array("f", self._pcm_sample_carry)
        combined.extend(values)
        usable = len(combined) // num_channels * num_channels
        self._pcm_sample_carry = combined[usable:]
        return _downmix_to_mono(combined[:usable], num_channels)

    async def flush_segment(self) -> None:
        """Ends the current reply segment, matching `AudioSegmentEnd(interrupted=False)`.

        With no segment open, or after the current segment was already
        flushed, this is a no-op: it never emits a spurious segment end
        for a segment that does not exist.
        """
        if not self._accepting_audio():
            return
        segment = self._producer_segment
        if segment is None or segment.flushed or segment.end_pending:
            return
        await self._flush_segment()

    async def _flush_segment(self) -> None:
        """Flushes the engine tail for the framework end-marker path.

        Unlike the public `flush_segment`, an end marker for a stream
        with no audio still owes its segment end here: the Agents runner
        expects one notification per stream segment it opened.
        """
        epoch = self._epoch
        if not await self._flush_input_buffer():
            return
        if self._producer_segment is not None:
            self._producer_segment.input_done = True
        flushed = await self._run_engine_counted("flush", self._engine.flush_tail)
        if epoch != self._epoch:
            # Interrupted while waiting (a late feed failure included):
            # every open segment already owes its interrupted end.
            return
        if not flushed:
            self._interrupt_local()
            if self._yield_segment() is None:
                empty = self._new_segment(count_stat=False)
                empty.end_pending = True
                empty.end_interrupted = True
            return
        if self.metering is not None:
            self.metering.flush(final=False)
        self._pcm_byte_carry = b""
        self._pcm_sample_carry = array("f")
        segment = self._producer_segment
        if segment is not None and not segment.end_pending:
            segment.flushed = True
        elif segment is None:
            empty = self._new_segment(count_stat=False)
            empty.flushed = True
            empty.end_pending = True
        for pending in self._segments:
            if pending.flushed and pending.ends_reply_yielded and not pending.end_pending:
                pending.end_pending = True
                pending.end_interrupted = False
                pending.end_after_frame = True

    async def _push_float_samples(self, samples: array, sample_rate: int) -> None:
        producer = self._producer_segment
        if (
            producer is not None
            and not producer.flushed
            and not producer.end_pending
            and self._inbuf_rate is not None
            and sample_rate != self._inbuf_rate
        ):
            raise ValueError(
                "sample rate must stay constant within a segment: "
                f"segment started at {self._inbuf_rate} Hz, got {sample_rate} Hz; "
                "call flush_segment() before changing the rate"
            )
        segment = self._producer_for_push()
        segment.input_samples += len(samples)
        limit = self._config.max_segment_seconds
        if limit and limit > 0 and segment.input_samples > limit * sample_rate:
            log.warning(
                "lingospeak segment exceeded %.3f s at %s Hz: interrupting it",
                limit,
                sample_rate,
            )
            self._interrupt_local()
            await self._run_engine(self._engine.interrupt, self._interrupt_serial())
            return
        self._inbuf_rate = sample_rate
        self._inbuf.extend(samples)
        chunk = max(1, int(sample_rate * FRAME_SECONDS))
        while len(self._inbuf) >= chunk:
            if self._generating and self._segment_start_gate_blocks(segment):
                await self._wait_segment_start_gate(segment)
                if self._closed or len(self._inbuf) < chunk:
                    return
                continue
            if self._generating and self._fed_ahead() >= FEED_CREDIT_FRAMES:
                await self._wait_feed_credit(chunk)
                if self._closed or len(self._inbuf) < chunk:
                    return
                continue
            piece = self._inbuf[:chunk]
            del self._inbuf[:chunk]
            self._fed_chunks += 1
            segment.fed_chunks += 1
            self._keep_unheard(segment, sample_rate, piece)
            if not await self._feed_engine(piece, sample_rate):
                return

    async def _flush_input_buffer(self) -> bool:
        if self._inbuf and self._inbuf_rate is not None:
            piece = self._inbuf[:]
            rate = self._inbuf_rate
            self._inbuf = array("f")
            # A push waiting for feed credit has nothing left to feed.
            self._release_feed_credit()
            fed = max(1, len(piece) // max(1, int(rate * FRAME_SECONDS)))
            self._fed_chunks += fed
            producer = self._producer_segment
            if producer is not None:
                producer.fed_chunks += fed
                self._keep_unheard(producer, rate, piece)
            if not await self._feed_engine(piece, rate):
                return False
        return True

    def _keep_unheard(self, segment: _SegmentState, rate: int, piece: array) -> None:
        """Keeps fed audio until its picture arrives, split like the engine's frames.

        The helper's frame k carries the fed samples of 40 ms slot k
        unchanged, zero-padded at the end of a reply, when the rate is a
        multiple of 25 Hz in its range. At other rates it resamples, so
        nothing is kept and a late picture is waited out with silence.
        """
        if rate % 25 or not 8000 <= rate <= 384000:
            return
        size = rate // 25
        if len(piece) == size:
            self._unheard.append((segment, rate, piece))
            return
        for start in range(0, len(piece), size):
            part = piece[start : start + size]
            part.frombytes(bytes(part.itemsize * (size - len(part))))
            self._unheard.append((segment, rate, part))

    def _discard_unheard(self, segment: _SegmentState) -> None:
        """Drops what an ended segment's pictures never claimed."""
        while self._unheard and self._unheard[0][0] is segment:
            self._unheard.popleft()
            if self._sound_ahead:
                self._sound_ahead -= 1

    async def _feed_engine(self, piece: array, rate: int) -> bool:
        """Feeds one piece without waiting out a draw; False when it failed."""
        epoch = self._epoch
        future = self._run_engine(self._engine.feed, piece, rate)

        def _landed(done: asyncio.Future) -> bool:
            exc = done.exception()
            if exc is None:
                self._note_engine_success()
                return True
            if not isinstance(exc, EngineError):
                raise exc
            self._note_engine_error(exc, "feed")
            if epoch == self._epoch:
                self._interrupt_local()
            return False

        done, _ = await asyncio.wait([future], timeout=FEED_WAIT_S)
        if done:
            return _landed(future)
        future.add_done_callback(_landed)
        return True

    def _fed_ahead(self) -> int:
        """Fed 40 ms chunks whose frames the iterator has not yielded yet."""
        return max(0, self._fed_chunks - self._credit_yielded)

    def _release_feed_credit(self) -> None:
        event = self._credit_event
        if event is not None:
            event.set()
        self._release_segment_start_gate()

    def _release_segment_start_gate(self) -> None:
        event = self._start_gate_event
        if event is not None:
            event.set()

    def _segment_start_gate_blocks(self, segment: _SegmentState) -> bool:
        """True while `segment` may not feed past the start frontier.

        Applies only to the segment at the head of the yield queue: a
        pipelined producer behind a presenting segment feeds under the
        normal credit bound, exactly as before this gate existed.
        """
        return (
            self._producer_segment is segment
            and segment is self._yield_segment()
            and not segment.started
            and not segment.flushed
            and not segment.end_pending
            and not segment.start_gate_expired
            and segment.fed_chunks >= SEGMENT_START_FEED_FRAMES
        )

    async def _wait_segment_start_gate(self, segment: _SegmentState) -> None:
        """Waits until `segment` starts (its first speech frame yields).

        Released by the first yield, interrupts, fatal ends and close;
        the timeout is a recheck fallback so a missed release can never
        hang a push. If the segment still has not started after
        SEGMENT_START_GATE_MAX_S, the gate expires for this segment
        (sticky) and feeding proceeds ungated: a helper whose real
        lookahead exceeds the frontier draws nothing at the frontier,
        and the producer must be allowed to feed past it.
        """
        if self._start_gate_event is None:
            self._start_gate_event = asyncio.Event()
        event = self._start_gate_event
        deadline = time.monotonic() + SEGMENT_START_GATE_MAX_S
        while not self._closed and self._generating and self._segment_start_gate_blocks(segment):
            event.clear()
            if self._closed or not self._generating or not self._segment_start_gate_blocks(segment):
                break
            try:
                await asyncio.wait_for(event.wait(), timeout=0.05)
            except TimeoutError:
                pass
            if time.monotonic() >= deadline and self._segment_start_gate_blocks(segment):
                segment.start_gate_expired = True
                break

    def _reset_feed_credit(self) -> None:
        self._fed_chunks = 0
        self._credit_yielded = 0
        self._unheard.clear()
        self._sound_ahead = 0
        self._held_run = 0
        self._behind = None
        self._previewed = None
        self._release_feed_credit()

    async def _wait_feed_credit(self, chunk: int) -> None:
        """Waits until fed-ahead audio drops below the credit bound.

        Released by frame yields, interrupts, a flush taking the buffered
        input, the iterator ending and close.
        """
        if self._credit_event is None:
            self._credit_event = asyncio.Event()
        event = self._credit_event
        while (
            not self._closed
            and self._generating
            and len(self._inbuf) >= chunk
            and self._fed_ahead() >= FEED_CREDIT_FRAMES
        ):
            event.clear()
            await event.wait()

    def _interrupt_local(self) -> None:
        """Drops all queued and partial audio locally. The engine interrupt is separate."""
        self._epoch += 1
        self._closing_drain_pending = True
        # A reply flushed before this interrupt has its closing tail
        # already pumped into the queues: rest-drawn non-speech frames
        # ending the reply. Dropping them cuts presented speech straight
        # to the rest picture, and the engine has no closing frames to
        # drain (its reply already ended), so preserve that trailing run
        # for the drain to present after the segment end. An anchored
        # helper (0.2.18+) makes that preservation the jump instead: the
        # kept tail is anchored at the newest pumped picture while
        # presentation lags the queue, so with an anchored interrupt the
        # tail is dropped and the drain presents the engine closing
        # frames anchored at the last yielded picture.
        if not self._helper_anchored():
            queued = [*self._queue, *self._pending]
            tail_start = len(queued)
            while tail_start > 0:
                frame = queued[tail_start - 1]
                if frame.idle or frame.is_speech:
                    break
                tail_start -= 1
            if tail_start < len(queued) and queued[-1].ends_reply:
                self._closing_tail = deque(queued[tail_start:])
        self._queue.clear()
        self._pending.clear()
        self._reset_feed_credit()
        self._pcm_byte_carry = b""
        self._pcm_sample_carry = array("f")
        self._inbuf = array("f")
        self._inbuf_rate = None
        self._out_resampler = None
        self._out_rate = None
        if self._producer_segment is not None or any(
            s.flushed and not s.end_pending for s in self._segments
        ):
            self.stats["interrupts"] += 1
        for segment in self._segments:
            segment.end_pending = True
            segment.end_interrupted = True
            segment.end_after_frame = False
        self._producer_segment = None

    def clear_buffer(self) -> None:
        """Framework interruption hook: drop everything stale, interrupt the engine.

        Runs synchronously on the event-loop thread, so the local drop is atomic with
        respect to the iterator. The engine interrupt itself is queued on the same
        single-thread executor as every feed and pump, so it cannot overtake audio that
        was already handed to the engine before the interruption. Must be
        called on the event-loop thread: it mutates iterator state
        synchronously with no lock, so calling it from another thread
        races the iterator.
        """
        if self._closed:
            return
        self._interrupt_local()
        future = self._executor.submit(self._engine.interrupt, self._interrupt_serial())
        future.add_done_callback(_log_future_error)

    def clear(self) -> int:
        """Interrupts the current segment like `clear_buffer`, returning heard milliseconds.

        Heard time is the speech frames this generator already yielded for
        the interrupted segment (40 ms each), captured before anything is
        dropped. With no segment active this is a no-op returning 0. The
        `playback_finished` event for the segment is emitted when the
        iterator yields its interrupted segment end, with the same heard
        position. Must be called on the event-loop thread, like
        `clear_buffer`: it mutates iterator state synchronously with no
        lock, so calling it from another thread races the iterator.
        """
        segment = self._yield_segment()
        if self._closed or segment is None or segment.end_pending:
            return 0
        heard_ms = int(round(segment.heard_frames * FRAME_SECONDS * 1000))
        segment.finished_ms = heard_ms
        self.clear_buffer()
        return heard_ms

    def _emit_playback_scheduled(self, segment: _SegmentState, frame) -> None:
        """Emits `playback_scheduled` for one yielded speech frame.

        Anchors the segment at its first yielded speech frame. Must be
        called before `heard_frames` is incremented for this frame, so
        `heard_frames` is the 0-based frame index within the segment.
        Play times are clamped non-decreasing within the segment.
        """
        now_mono_s = time.monotonic()
        anchor_epoch_ms = segment.schedule_anchor_epoch_ms
        anchor_mono_s = segment.schedule_anchor_mono_s
        if anchor_epoch_ms is None or anchor_mono_s is None:
            anchor_epoch_ms = int(time.time() * 1000)
            anchor_mono_s = now_mono_s
            segment.schedule_anchor_epoch_ms = anchor_epoch_ms
            segment.schedule_anchor_mono_s = anchor_mono_s
        play_at_ms = _scheduled_play_at_ms(
            anchor_epoch_ms,
            anchor_mono_s,
            now_mono_s,
            self._config.play_at_lead_ms,
        )
        if segment.last_play_at_ms is not None and play_at_ms < segment.last_play_at_ms:
            play_at_ms = segment.last_play_at_ms
        segment.last_play_at_ms = play_at_ms
        self.stats["scheduled_frames"] += 1
        self.emit(
            "playback_scheduled",
            PlaybackScheduledEvent(
                play_at_ms=play_at_ms,
                segment_seq=segment.seq,
                frame_index=segment.heard_frames,
                sample_rate=frame.audio_rate,
                samples_per_frame=len(frame.audio),
            ),
        )

    def _emit_playback_finished(self, segment: _SegmentState | None, interrupted: bool) -> None:
        """Emits `playback_finished` once per started segment."""
        if segment is None or not segment.started:
            return
        position_ms = (
            segment.finished_ms
            if segment.finished_ms is not None
            else int(round(segment.heard_frames * FRAME_SECONDS * 1000))
        )
        self.stats["last_heard_ms"] = position_ms
        self.emit(
            "playback_finished",
            PlaybackFinishedEvent(
                playback_position=round(position_ms / 1000.0, 6), interrupted=bool(interrupted)
            ),
        )
        self._flush_yield_summary(segment.seq)

    async def _lease_stop_pending_end(self) -> _SegmentState | None:
        """Stops locally for a dead lease and returns the segment owed an end."""
        self.stats["lease_stops"] += 1
        segment = self._yield_segment()
        was_segment_open = segment is not None and (
            self._producer_segment is not None or any(s.flushed for s in self._segments)
        )
        self._interrupt_local()
        future = self._executor.submit(self._engine.interrupt, self._interrupt_serial())
        future.add_done_callback(_log_future_error)
        if self.metering is not None:
            self.metering.flush(final=True)
        return segment if was_segment_open else None

    async def aclose(self) -> None:
        """Closes the engine and its executor thread. Safe to call more than once.

        Every step is attempted even when the caller is cancelled
        mid-close (job shutdown cancels its callbacks): a cancellation
        during the metering close or the top-up drain is recorded, the
        engine close still runs shielded to completion on the executor
        so the helper process is collected, and the recorded failure
        is re-raised only after the executor has shut down.
        """
        if self._closed:
            return
        self._closed = True
        self._flush_all_yield_summaries()
        self._closing_tail.clear()
        sender = getattr(self, "_schedule_sender", None)
        if sender is not None:
            sender.close()
        self._queue.clear()
        self._pending.clear()
        self._release_feed_credit()
        if self._tap is not None:
            self._tap.close()
        failure: BaseException | None = None

        def _record(exc: BaseException) -> None:
            nonlocal failure
            if failure is None:
                failure = exc

        try:
            if self.metering is not None:
                try:
                    await self.metering.aclose()
                except Exception as exc:
                    log.warning("hosted metering close failed: %s", exc)
                except BaseException as exc:
                    _record(exc)
            task = self._topup_task
            self._topup_task = None
            if task is not None and not task.done():
                task.cancel()
                try:
                    await asyncio.gather(task, return_exceptions=True)
                except BaseException as exc:
                    _record(exc)
            try:
                close_future = self._run_engine(self._engine.close)
            except RuntimeError:
                # The loop is closing (asyncgen finalizer during
                # shutdown): run the bounded engine collect inline
                # instead of leaving the helper behind.
                self._engine.close()
            else:
                while not close_future.done():
                    try:
                        await asyncio.shield(close_future)
                    except asyncio.CancelledError as exc:
                        _record(exc)
        finally:
            self._executor.shutdown(wait=True)
        if failure is not None:
            raise failure

    def __aiter__(self) -> AsyncIterator[rtc.VideoFrame | rtc.AudioFrame | AudioSegmentEnd]:
        """Iterates published frames and segment ends (see the class docstring)."""
        return self._generate()

    async def _generate(self) -> AsyncIterator[rtc.VideoFrame | rtc.AudioFrame | AudioSegmentEnd]:
        self._generating = True
        try:
            async for item in self._generate_loop():
                yield item
        finally:
            # No top-up cancellation here: this finally also runs when an
            # abandoned iterator is closed (its asyncgen finalizer) while
            # a later iterator is live, and cancelling the shared poke
            # then would discard the batch it is carrying. `aclose`
            # owns cancellation.
            self._generating = False
            self._release_feed_credit()

    async def _warmup(self):
        """Draws the first pump batch and one idle frame, in order.

        Both draws run on the single engine executor, so the cold-cost
        draws (first pump batch, first idle) land before the first
        frame is due instead of inside presentation. Returns
        `(frames, idle_or_None)`; a pump failure propagates as
        EngineError for the loop's warmup handling, an idle failure is
        counted there and the pump frames still warm the loop.

        A creation-thread pre-warm (see `_start_generator_creation`) may
        already have run the pump batch off-loop while the room connected;
        its frames (or failure) are replayed here instead of pumping again.
        The creation thread also pre-draws the idle frame on a successful
        pump, replayed here the same way; a failed pre-draw falls through
        to the attempt below.
        """
        if self._pre_warm_error is not None:
            raise self._pre_warm_error
        if self._pre_warm_frames is not None:
            frames = self._pre_warm_frames
        else:
            frames = await self._run_engine(self._engine.pump_frames)
        idle = None
        if self._pre_warm_idle is not None:
            idle = self._pre_warm_idle
            self._pre_warm_idle = None
            return frames, idle
        try:
            idle = await self._run_engine(self._engine.idle_frame, self._idle_serial())
        except EngineError as exc:
            # Warmth only: a failed warmup idle draw must not count
            # toward the fatal budget or kill a session whose pump
            # path works. A genuinely broken idle path fails again,
            # counted, at its first loop draw.
            log.debug("lingospeak warmup idle draw failed: %s", exc)
        return frames, idle

    async def _generate_loop(
        self,
    ) -> AsyncIterator[rtc.VideoFrame | rtc.AudioFrame | AudioSegmentEnd]:
        if self.metering is not None and self.metering.enabled:
            await self.metering.start()
            if not self.metering.guard.check():
                self.stats["lease_stops"] += 1
                return
        if not self._warmed and not self._closed:
            self._warmed = True
            epoch = self._epoch
            try:
                # Warm before the first frame is due: the first pump
                # batch and idle draw are the slow ones on a cold host
                # (first draws took seconds and the lease ended before
                # presentation recovered). The synchronizer clock starts
                # at the first captured frame, so paying both draws here keeps
                # them off the presentation clock.
                frames, warmed_idle = await self._warmup()
            except EngineError as e:
                if self._note_engine_error(e, "warmup"):
                    await self._finish_fatal()
                    return
            else:
                self._note_engine_success()
                # Tag the warmed idle frame too so handed-out serials
                # stay aligned with the helper, but queue only the pump
                # batch: the idle draw warms the draw path without
                # entering presentation ahead of the pumped frames.
                warmed = list(frames)
                if warmed_idle is not None:
                    warmed.append(warmed_idle)
                self._tag_received(warmed)
                if frames and epoch == self._epoch:
                    self._queue_pumped(frames)
        idle_failures = 0
        closing_pending_since = None
        while not self._closed:
            self._top_up_queue()
            if self._fatal and not self._queue and not self._pending:
                # Nothing drawn is left to present: every reply still open
                # owes an interrupted end before the fatal finish, one
                # opened by a push since the failure included.
                if not self._segments:
                    await self._finish_fatal()
                    return
                for open_segment in self._segments:
                    if not open_segment.end_after_frame:
                        open_segment.end_pending = True
                        open_segment.end_interrupted = True
                self._producer_segment = None
            segment = self._yield_segment()
            if (
                segment is not None
                and segment.end_pending
                and (
                    segment.end_after_frame
                    or segment.end_interrupted
                    or (not self._queue and not self._pending)
                )
            ):
                self._segments.popleft()
                if self._producer_segment is segment:
                    self._producer_segment = None
                self._discard_unheard(segment)
                self._log_held_pictures(segment)
                interrupted = segment.end_interrupted
                self._out_resampler = None
                self._out_rate = None
                self._emit_playback_finished(segment, interrupted)
                self._submit_pending_state()
                yield AudioSegmentEnd(interrupted=interrupted)
                if self._fatal:
                    # No closing frames from a dead engine; the other open
                    # replies end before the fatal finish.
                    if not self._segments:
                        await self._finish_fatal()
                        return
                    continue
                # Drain after the segment end, not before it: the runner
                # drops held video and clears its queues at an interrupted
                # end, so closing frames yielded before the end would be
                # truncated there (the presented closing cut to rest). After
                # the end they present in full before the next idle frame.
                if interrupted and self._closing_drain_pending:
                    async for closing_frame in self._drain_closing_frames():
                        if self._tap is not None:
                            self._tap.video(closing_frame, idle=False, segment_seq=segment.seq)
                        yield closing_frame
                if self._closing_lease_stopped:
                    return
                continue
            if not self._closing_drain_pending:
                closing_pending_since = None
            elif not self._fatal and (
                (seg := self._yield_segment()) is None
                or (not seg.started and not seg.end_pending)
            ):
                # No reply is presenting: the yield segment is absent or
                # an implicit idle-only one (created by the pop path for
                # idle attribution, never started). Gating on plain
                # absence would let that implicit segment disable this
                # hold for the whole idle period after a reply.
                # An interrupt landed after the interrupted segment's
                # end was already processed — its end yielded as a
                # normal end before the clear marked it (the clear
                # callback races the generator loop; under load the
                # loop can finish the segment first), or a second
                # signal aborted an earlier drain. No poke is issued
                # here: the top-up poke queued after the interrupt
                # draws the closing pictures into the queues, and they
                # must present before any idle frame already queued
                # ahead of them. Move queued closing frames ahead of
                # the rest; until they arrive, hold idle yields
                # (paced, bounded by the poke deadline) rather than
                # presenting rest first. With a reply presenting, its
                # own segment-end drain follows in due course.
                queued = [*self._queue, *self._pending]
                closing = [
                    frame for frame in queued if not frame.idle and not frame.is_speech
                ]
                if closing:
                    rest = [
                        frame for frame in queued if frame.idle or frame.is_speech
                    ]
                    ordered = closing + rest
                    cap = max(1, self._config.max_queued_frames)
                    self._queue = deque(ordered[:cap])
                    self._pending = deque(ordered[cap:])
                    self._closing_drain_pending = False
                    closing_pending_since = None
                else:
                    now = time.monotonic()
                    if closing_pending_since is None:
                        closing_pending_since = now
                    if now - closing_pending_since > CLOSING_POKE_MAX_SECONDS:
                        self._closing_drain_pending = False
                        closing_pending_since = None
                    else:
                        # No top-up poke runs on this path (no reply is
                        # presenting): start one so the closing batch
                        # is drawn into the queues.
                        self._start_topup_poke()
                        await self._pace()
                        continue
            if (
                self._queue
                and len(self._queue) + len(self._pending) < self._topup_target()
                and (self._producer_segment is not None or self._segments)
            ):
                # Top up in the background and yield a queued frame now:
                # awaiting the poke inline starved presentation for the
                # whole batch draw (the presented picture repeated the
                # last frame while the engine drew).
                self._start_topup_poke()
            if self._queue:
                frame = self._queue.popleft()
                late = False
                if not frame.idle:
                    # Only the segment being presented: the closing-tail
                    # pictures past its audio take nothing, least of all
                    # the next reply's. Closing pictures carry no sound,
                    # so the late drop (a speech-sync mechanism) never
                    # applies to them: they present in queue order.
                    if self._unheard and self._unheard[0][0] is self._yield_segment():
                        self._unheard.popleft()
                        late = self._sound_ahead > 0 and frame.is_speech
                if late:
                    # Its sound has played: take no frame slot, so the
                    # mouth gets back in step. It is shown only if a slot
                    # comes due before a newer picture arrives.
                    self._sound_ahead -= 1
                    self.stats["late_pictures_dropped"] += 1
                    # Nothing older than a picture already shown early may
                    # follow it.
                    serial = getattr(frame, "_lingospeak_serial", 0)
                    stale = self._previewed is not None and serial <= self._previewed
                    if self._previewed is not None and serial >= self._previewed:
                        self._previewed = None
                    segment = self._yield_segment()
                    if segment is not None:
                        if not stale:
                            # This picture's sound slot: the oldest
                            # played sound still awaiting its picture
                            # (`_sound_ahead` was decremented above, so
                            # it is heard minus ahead minus one). The
                            # repeat-slot bound in `_take_behind` uses
                            # it to leave out pictures that fell too
                            # far behind their sound.
                            slot = segment.heard_frames - self._sound_ahead - 1
                            self._behind = (segment, frame, slot)
                        segment.idle_after_reply_end = 0
                        if frame.ends_reply:
                            tail = self._finish_resampler()
                            if tail is not None:
                                if self._tap is not None:
                                    self._tap.audio(tail, segment_seq=segment.seq)
                                yield tail
                            self._note_ends_reply(segment)
                    continue
                # A held-back picture requeued behind newer frames
                # (closing pictures queued ahead of the interrupted
                # segment's rest) must not yield after them: its serial
                # already passed, and showing it now sends the film
                # backwards. Frames requeued before ever yielding carry
                # newer serials and pass.
                frame_serial = getattr(frame, "_lingospeak_serial", None)
                if (
                    frame_serial is not None
                    and self._last_yielded_serial is not None
                    and frame_serial <= self._last_yielded_serial
                ):
                    continue
                # The closing-digest drops below belong to the drain
                # after an interrupt, when no started segment is
                # presenting. Mid-reply at a frozen anchor a starved
                # engine hands out the same rest bytes on every poke,
                # rest-drawn and idle alike; dropping each repeat
                # there loops with no yield and no feed credit and
                # starves the reply it belongs to, so presenting
                # frames present paced instead.
                presenting_segment = self._yield_segment()
                presenting = (
                    presenting_segment is not None
                    and presenting_segment.started
                    and not presenting_segment.end_pending
                )
                if not frame.idle and not frame.is_speech:
                    if not presenting:
                        # A closing picture already presented in this drain
                        # episode (a second interrupt regenerated the same
                        # closing batch from the same anchor): showing it
                        # again would send the film backwards.
                        digest = hashlib.blake2b(frame.bgra, digest_size=16).digest()
                        if digest in self._presented_closing:
                            continue
                        self._presented_closing.add(digest)
                elif frame.idle and self._presented_closing:
                    if presenting:
                        self._presented_closing.clear()
                    else:
                        # A rest frame drawn after a second stop rewound
                        # the helper to the same anchor repeats a closing
                        # picture already presented in this episode (the
                        # same bytes): presenting it sends the film
                        # backwards and would end the episode for the
                        # regenerated closing batch behind it. Drop it and
                        # keep the episode; a rest frame drawn past the
                        # presented set has a new digest and presents,
                        # ending the episode as before.
                        digest = hashlib.blake2b(frame.bgra, digest_size=16).digest()
                        if digest in self._presented_closing:
                            continue
                        self._presented_closing.clear()
                elif self._presented_closing:
                    # Speech presented again: the closing episode is
                    # over, so a later interrupt's closing pictures
                    # may present afresh.
                    self._presented_closing.clear()
                if not frame.idle:
                    self._behind = self._previewed = None
                    if (shown := self._yield_segment()) is not None:
                        shown.hold_run = 0
                if frame.idle and self._held_sound_segment() is not None:
                    # An idle stand-in queued ahead of a speech picture
                    # that is already here is no picture at all: the poke
                    # that drew it ran before the next feed landed, so
                    # the engine had nothing drawable and handed out its
                    # rest stand-in between two speech pictures. Dropping
                    # it without taking a presentation slot presents the
                    # queued speech picture in this slot, in step with
                    # its sound; holding the last picture and playing
                    # held sound instead would run the sound ahead and
                    # drop that speech picture as late.
                    if any(not queued.idle for queued in self._queue) or any(
                        not queued.idle for queued in self._pending
                    ):
                        continue
                    # An idle stand-in while the reply's sound is waiting
                    # for its picture: hold the last picture instead.
                    stop, item = await self._repeat_frame_paced(
                        "repeat-idle-fallback",
                        pair_silence=True,
                    )
                    if item is not None:
                        for _paired in item if isinstance(item, tuple) else (item,):
                            if self._tap is not None and isinstance(_paired, rtc.VideoFrame):
                                self._tap.video(_paired, idle=True, segment_seq=None)
                            if self._tap is not None and isinstance(_paired, rtc.AudioFrame):
                                self._tap.audio(_paired, segment_seq=None)
                            yield _paired
                    if stop:
                        return
                    continue
                epoch = self._epoch
                await self._pace()
                if epoch != self._epoch:
                    # A stop landed during the pace wait: this picture is
                    # ahead of the one the closing restarts from.
                    continue
                self.stats["frames_yielded"] += 1
                if not frame.idle:
                    self._credit_yielded += 1
                    if self._fed_ahead() < FEED_CREDIT_FRAMES:
                        self._release_feed_credit()
                ok = True
                if self.metering is not None:
                    ok = self.metering.record_frame(
                        speech=bool(getattr(frame, "is_speech", False)),
                        idle=bool(getattr(frame, "idle", False)),
                    )
                if not ok:
                    lease_segment = await self._lease_stop_pending_end()
                    if lease_segment is not None:
                        self._emit_playback_finished(lease_segment, True)
                        yield AudioSegmentEnd(interrupted=True)
                    return
                segment = self._yield_segment()
                if segment is None:
                    segment = self._new_segment(count_stat=False, implicit=True)
                if not frame.idle:
                    if not segment.started:
                        segment.started = True
                        segment.head_started_mono_s = time.monotonic()
                        self._release_segment_start_gate()
                        self.emit(
                            "playback_started",
                            PlaybackStartedEvent(created_at=time.time()),
                        )
                    if not self._config.publish_audio:
                        self._emit_playback_scheduled(segment, frame)
                    segment.heard_frames += 1
                    segment.idle_after_reply_end = 0
                if self._debug_frames:
                    log.debug(
                        "lingospeak frame yield t=%.3f kind=%s queue=%d idle_after=%d",
                        time.monotonic(),
                        "idle" if frame.idle else ("ends_reply" if frame.ends_reply else "speech"),
                        len(self._queue),
                        segment.idle_after_reply_end,
                    )
                self._last_yielded_frame = (frame.bgra, frame.width, frame.height)
                # A late picture still waiting is older than this one.
                self._behind = None
                self._note_yielded(frame)
                self._log_frame_yield(self._yield_kind(frame), frame)
                audio = self._to_audio_frame(frame)
                # An idle picture ahead of a real segment's first speech
                # frame is sent like any other: the engine's film has moved
                # on to it, and a repeat in its place stands still and then
                # jumps. It takes paired silence below, so video does not
                # run ahead of the segment's first audio.
                leading_idle = frame.idle and not segment.implicit and not segment.started
                if audio is not None:
                    self.stats["audio_frames_yielded"] += 1
                    self.stats["audio_samples_yielded"] += audio.samples_per_channel
                    if self._tap is not None:
                        self._tap.audio(audio, segment_seq=segment.seq)
                    yield audio
                elif leading_idle or (segment.started and not segment.end_pending):
                    # An idle-fallback frame yielded mid-segment carries
                    # no audio; without a paired silence frame it
                    # advances only the video track's cumulative time
                    # and shifts every later paired mouth shape late
                    # by one frame period (see `_repeat_frame_paced`).
                    silence = self._silence_frame()
                    self.stats["audio_frames_yielded"] += 1
                    self.stats["audio_samples_yielded"] += silence.samples_per_channel
                    if self._tap is not None:
                        self._tap.audio(silence, segment_seq=segment.seq)
                    yield silence
                video_frame = self._to_video_frame(frame)
                if self._tap is not None:
                    self._tap.video(video_frame, idle=bool(frame.idle), segment_seq=segment.seq)
                yield video_frame
                if frame.ends_reply:
                    self._note_ends_reply(segment)
                continue
            if self._producer_segment is not None:
                segment = self._yield_segment()
                if (
                    segment is not None
                    and segment is self._producer_segment
                    and not segment.end_pending
                    and not self._queue
                    and not self._pending
                    and self._last_yielded_frame is not None
                ):
                    # The first speech frames draw behind the playout
                    # buffer inside one poke; awaiting that poke inline
                    # would starve capture for its whole duration.
                    # Draw in the background like the steady-state top-up
                    # and keep presenting the last yielded picture paced
                    # until the poke queues real frames. Each repeat is
                    # paired with a silence frame (see
                    # `_repeat_frame_paced`): repeat-only yields would
                    # advance the video track's cumulative capture time
                    # while the audio track's pauses and shift every
                    # later paired mouth shape late by the wait. No
                    # playback event or heard count is charged to the
                    # repeats themselves.
                    # This cover applies mid-segment too, not only before
                    # the first frame: awaiting the poke inline there
                    # queued a second pump behind the already-running
                    # top-up poke on the single engine executor, which
                    # stalled capture for the poke's whole draw (measured
                    # 300-850 ms behind schedule on a loaded host).
                    # A poke that lands empty still falls through to the
                    # segment-end checks and idle path below.
                    self._start_topup_poke()
                    task = self._topup_task
                    if task is not None and await self._wait_poke_lands(task):
                        if self._queue or self._pending:
                            continue
                    elif task is not None:
                        stop, item = await self._repeat_frame_paced(
                            f"repeat-speech-start seg={segment.seq}",
                            pair_silence=True,
                        )
                        if item is not None:
                            for _paired in item if isinstance(item, tuple) else (item,):
                                if self._tap is not None and isinstance(_paired, rtc.VideoFrame):
                                    self._tap.video(_paired, idle=True, segment_seq=None)
                                if self._tap is not None and isinstance(_paired, rtc.AudioFrame):
                                    self._tap.audio(_paired, segment_seq=None)
                                yield _paired
                        if stop:
                            return
                        continue
                if self._last_yielded_frame is not None:
                    # Background the poke like the cover above: an inline
                    # await here stalls capture for the whole draw when
                    # the host is slow (300-850 ms lines, and worse
                    # under concurrent leases). Repeats keep the cadence
                    # until the poke lands; an empty landing still falls
                    # through to the segment-end checks below.
                    pump_task = asyncio.ensure_future(self._pump_pending(reset_idle=True))
                    while not pump_task.done() and not self._queue:
                        if await self._wait_poke_lands(pump_task):
                            break
                        stop, item = await self._repeat_frame_paced(
                            "repeat-pump-wait",
                            pair_silence=True,
                        )
                        if item is not None:
                            for _paired in item if isinstance(item, tuple) else (item,):
                                if self._tap is not None and isinstance(_paired, rtc.VideoFrame):
                                    self._tap.video(_paired, idle=True, segment_seq=None)
                                if self._tap is not None and isinstance(_paired, rtc.AudioFrame):
                                    self._tap.audio(_paired, segment_seq=None)
                                yield _paired
                        if stop:
                            return
                    if not pump_task.done():
                        # Another poke delivered pictures meanwhile: present
                        # them now and leave this one running.
                        self._topup_task = pump_task
                        continue
                    pumped = await pump_task
                else:
                    pumped = await self._pump_pending(reset_idle=True)
                if pumped is not False:
                    continue
                segment = self._yield_segment()
                if segment is not None and not segment.end_pending:
                    if segment.flushed and segment.ends_reply_yielded:
                        segment.end_pending = True
                        segment.end_interrupted = False
                        segment.end_after_frame = True
                        continue
                    if (
                        segment.flushed or segment.ends_reply_yielded
                    ) and segment.idle_after_reply_end >= SEGMENT_END_IDLE_GRACE_FRAMES:
                        segment.end_pending = True
                        segment.end_interrupted = False
                        segment.end_after_frame = True
                        continue
                    # Idle draws keep failing without ever turning fatal
                    # (successful empty pumps reset the error budget), so
                    # the grace counter above never accrues. The segment
                    # is flushed and drained: end it anyway instead of
                    # presenting repeats forever with no segment end.
                    if segment.flushed and idle_failures >= 3:
                        segment.end_pending = True
                        segment.end_interrupted = False
                        segment.end_after_frame = True
                        continue
                # Never idle mid-segment while audio is merely in flight:
                # fed-ahead at or past the engine lookahead means frames
                # are drawable modulo draw latency, so wait one pace
                # interval and retry the pump, bounded well under the
                # frozen floor, instead of drawing a direct idle.
                if (
                    self._producer_segment is not None
                    and not self._producer_segment.flushed
                    and self._fed_ahead() >= ENGINE_LOOKAHEAD_FRAMES
                    and self._midsegment_waits < MIDSEGMENT_PUMP_WAIT_MAX_FRAMES
                ):
                    self._midsegment_waits += 1
                    if self._held_sound_segment() is None:
                        await self._pace()
                        continue
                    stop, item = await self._repeat_frame_paced(
                        "repeat-midsegment-wait",
                        pair_silence=True,
                    )
                    if item is not None:
                        for _paired in item if isinstance(item, tuple) else (item,):
                            if self._tap is not None and isinstance(_paired, rtc.VideoFrame):
                                self._tap.video(_paired, idle=True, segment_seq=None)
                            if self._tap is not None and isinstance(_paired, rtc.AudioFrame):
                                self._tap.audio(_paired, segment_seq=None)
                            yield _paired
                    if stop:
                        return
                    continue
                segment = self._yield_segment()
                if segment is not None and segment.end_pending and segment.end_interrupted:
                    # A stop landed during the pump wait: end the segment and
                    # present its closing frames before drawing anything newer.
                    # The loop head always pops such a segment.
                    continue
                epoch = self._epoch
                try:
                    if self._last_yielded_frame is not None:
                        # Background the idle draw like the poke above: an
                        # inline await stalls capture for the whole draw
                        # on a slow or contended host, with nothing
                        # yielded in between (the first idle draws after
                        # worker start took seconds and the lease ended
                        # before the 10 s helper IO timeout could fire).
                        idle_task = asyncio.ensure_future(
                            self._run_engine(self._engine.idle_frame, self._idle_serial())
                        )
                        while not idle_task.done():
                            if await self._wait_poke_lands(idle_task):
                                break
                            stop, item = await self._repeat_frame_paced(
                                "repeat-idle-draw",
                                pair_silence=True,
                            )
                            if item is not None:
                                for _paired in item if isinstance(item, tuple) else (item,):
                                    if self._tap is not None and isinstance(
                                        _paired, rtc.VideoFrame
                                    ):
                                        self._tap.video(_paired, idle=True, segment_seq=None)
                                    if self._tap is not None and isinstance(
                                        _paired, rtc.AudioFrame
                                    ):
                                        self._tap.audio(_paired, segment_seq=None)
                                    yield _paired
                            if stop:
                                return
                        idle = await idle_task
                    else:
                        idle = await self._run_engine(self._engine.idle_frame, self._idle_serial())
                except EngineError as e:
                    idle_failures += 1
                    fatal = self._note_engine_error(e, "idle")
                    if getattr(self._engine, "broken", False) and not fatal:
                        self._fatal = True
                        self.stats["engine_fatal"] += 1
                        fatal = True
                    if fatal:
                        self._queue.clear()
                        self._pending.clear()
                        self._reset_feed_credit()
                        for pending in self._segments:
                            pending.end_pending = True
                            pending.end_interrupted = True
                            pending.end_after_frame = False
                        self._producer_segment = None
                        continue
                    await asyncio.sleep(min(0.05 * 2 ** min(idle_failures - 1, 5), 1.0))
                    continue
                idle_failures = 0
                self._note_engine_success()
                # Tag before the epoch check, as in `_pump_pending`: a
                # batch a racing interrupt discards still consumed serials.
                self._tag_received([idle])
                if epoch != self._epoch:
                    continue
                idle._lingospeak_direct_idle = True
                self.stats["idle_frames"] += 1
                self._midsegment_waits = 0
                segment = self._yield_segment()
                if segment is not None and (segment.flushed or segment.ends_reply_yielded):
                    segment.idle_after_reply_end += 1
                # Funnel through the queue, never yield directly: a racing
                # top-up poke may have queued speech during the draw, and
                # a direct yield would overtake it, desynchronising yield
                # order from handout (serial) order. The queue path paces,
                # meters and attributes the frame on the next iteration.
                self._queue_pumped([idle])
                continue
            # No producer: reply tail frames can still sit in the engine
            # queue, so pump before drawing idle. A head segment that stays
            # pending past the idle grace expires instead of blocking, and
            # paced idle frames are yielded either way: presentation must
            # never starve behind a pending segment.
            if self._segments:
                if self._last_yielded_frame is not None:
                    # Background this pump too (see the producer branch):
                    # with a pending segment present this await ran every
                    # iteration, so a slow host draw stalled presentation
                    # for its whole duration even before any reply.
                    pump_task = asyncio.ensure_future(self._pump_pending())
                    while not pump_task.done() and not self._queue:
                        if await self._wait_poke_lands(pump_task):
                            break
                        # A presenting or head-pending tail segment still
                        # owes its frames and their paired audio: repeats
                        # covering this pump pair silence like the
                        # producer-branch repeats, or every later mouth
                        # shape shifts by the accumulated wait, and a
                        # repeat landing between the segment's first
                        # audio and its first speech pair shifts the
                        # whole segment's presented base by one frame.
                        tail_segment = self._yield_segment()
                        if (
                            tail_segment is not None
                            and (tail_segment.started or not tail_segment.implicit)
                            and not tail_segment.end_pending
                        ):
                            stop, item = await self._repeat_frame_paced(
                                "repeat-pump-wait",
                                pair_silence=True,
                            )
                        else:
                            stop, item = await self._repeat_frame_paced("repeat-pump-wait")
                        if item is not None:
                            for _paired in item if isinstance(item, tuple) else (item,):
                                if self._tap is not None and isinstance(_paired, rtc.VideoFrame):
                                    self._tap.video(_paired, idle=True, segment_seq=None)
                                if self._tap is not None and isinstance(_paired, rtc.AudioFrame):
                                    self._tap.audio(_paired, segment_seq=None)
                                yield _paired
                        if stop:
                            return
                    if not pump_task.done():
                        # Another poke delivered pictures meanwhile: present
                        # them now and leave this one running.
                        self._topup_task = pump_task
                        continue
                    pumped = await pump_task
                else:
                    pumped = await self._pump_pending()
                if pumped is not False:
                    continue
                segment = self._yield_segment()
                if (
                    segment is not None
                    and not segment.end_pending
                    and segment.idle_after_reply_end >= SEGMENT_END_IDLE_GRACE_FRAMES
                ):
                    segment.end_pending = True
                    segment.end_interrupted = False
                    segment.end_after_frame = True
                    continue
                if (
                    segment is not None
                    and not segment.end_pending
                    and segment.flushed
                    and idle_failures >= 3
                ):
                    segment.end_pending = True
                    segment.end_interrupted = False
                    segment.end_after_frame = True
                    continue
            if (
                not self._segments
                and self._last_yielded_frame is not None
                and self._background_poke_running()
            ):
                # A background poke (a top-up draw, the closing drain) holds
                # the single engine executor: awaiting an idle draw behind
                # it would stall capture for the poke's whole duration.
                # Present the last yielded picture paced until the poke
                # queues real frames; no segment is open, so nothing is
                # owed. The poke gets one pace interval to land first, so
                # an ordinary fast poke never turns into a repeat.
                task = self._running_poke_task()
                if task is not None and await self._wait_poke_lands(task):
                    if self._queue or self._pending:
                        continue
                elif task is not None:
                    stop, item = await self._repeat_frame_paced("repeat-idle")
                    if item is not None:
                        if self._tap is not None and isinstance(item, rtc.VideoFrame):
                            self._tap.video(item, idle=True, segment_seq=None)
                        yield item
                    if stop:
                        return
                    continue
            segment = self._yield_segment()
            if segment is not None and segment.end_pending and segment.end_interrupted:
                # A stop landed during the pump wait: end the segment and
                # present its closing frames before drawing anything newer.
                # The loop head always pops such a segment.
                continue
            epoch = self._epoch
            try:
                if self._last_yielded_frame is not None:
                    # Background the idle draw and present paced repeats
                    # while it runs, for the same reason as the producer
                    # branch above: an inline await stalls capture for
                    # the draw's whole duration on a slow host, which at
                    # job start is every frame the caller ever sees.
                    idle_task = asyncio.ensure_future(
                        self._run_engine(self._engine.idle_frame, self._idle_serial())
                    )
                    while not idle_task.done():
                        if await self._wait_poke_lands(idle_task):
                            break
                        # Same pairing rule as the tail pump above: while
                        # a real segment is presenting or waiting at its
                        # head, idle-draw cover repeats pair silence so
                        # the video track does not advance ahead of its
                        # paired audio.
                        tail_segment = self._yield_segment()
                        if (
                            tail_segment is not None
                            and (tail_segment.started or not tail_segment.implicit)
                            and not tail_segment.end_pending
                        ):
                            stop, item = await self._repeat_frame_paced(
                                "repeat-idle-draw",
                                pair_silence=True,
                            )
                        else:
                            stop, item = await self._repeat_frame_paced("repeat-idle-draw")
                        if item is not None:
                            for _paired in item if isinstance(item, tuple) else (item,):
                                if self._tap is not None and isinstance(_paired, rtc.VideoFrame):
                                    self._tap.video(_paired, idle=True, segment_seq=None)
                                if self._tap is not None and isinstance(_paired, rtc.AudioFrame):
                                    self._tap.audio(_paired, segment_seq=None)
                                yield _paired
                        if stop:
                            return
                    idle = await idle_task
                else:
                    idle = await self._run_engine(self._engine.idle_frame, self._idle_serial())
            except EngineError as e:
                idle_failures += 1
                fatal = self._note_engine_error(e, "idle")
                if getattr(self._engine, "broken", False) and not fatal:
                    self._fatal = True
                    self.stats["engine_fatal"] += 1
                if self._fatal:
                    # The loop top ends every open reply, then finishes.
                    self._queue.clear()
                    self._pending.clear()
                    continue
                await asyncio.sleep(min(0.05 * 2 ** min(idle_failures - 1, 5), 1.0))
                continue
            idle_failures = 0
            self._note_engine_success()
            # Tag before the epoch check, as in `_pump_pending`.
            self._tag_received([idle])
            if epoch != self._epoch:
                continue
            idle._lingospeak_direct_idle = True
            self.stats["idle_frames"] += 1
            segment = self._yield_segment()
            if segment is not None and not segment.end_pending:
                segment.idle_after_reply_end += 1
            # Funnel through the queue, never yield directly, so yield
            # order always equals handout (serial) order; the queue path
            # paces, meters and attributes the frame next iteration.
            self._queue_pumped([idle])
            continue

    def _tag_received(self, frames) -> None:
        """Numbers every frame the engine just handed out, in handout order.

        Frames already tagged keep their serial (re-queued remainders pass
        through here again), and frames a racing interrupt discards still
        consume theirs, so serials stay aligned with the helper's count of
        handed-out frames.
        """
        for frame in frames:
            if getattr(frame, "_lingospeak_serial", None) is None:
                frame._lingospeak_serial = self._next_serial
                self._next_serial += 1

    def _note_yielded(self, frame) -> None:
        """Records `frame`'s serial as the last one yielded downstream."""
        serial = getattr(frame, "_lingospeak_serial", None)
        if serial is not None:
            self._last_yielded_serial = serial
        self._last_yielded_epoch = self._epoch

    def _repeat_source(self):
        """The picture a paced repeat holds.

        A frame yielded before the latest interrupt sits in queues the
        clear drops, so the viewer never sees it: repeats before the
        first post-interrupt yield hold the last presented picture
        instead, and the closing frames then continue from it. Frames
        yielded in the current epoch repeat as before (they present in
        order after the repeat-freeze), as does everything when no
        runner has presented a frame yet.
        """
        if self._last_presented_frame is not None and self._last_yielded_epoch != self._epoch:
            return self._last_presented_frame
        return self._last_yielded_frame

    def note_presented_frame(self, video_frame) -> None:
        """Records a video frame the runner pushed to the synchronizer.

        The runner calls this on every synchronizer push, so what is kept
        here lags the last yielded frame by exactly the runner hold and
        synchronizer queue that a clear drops: what the viewer last saw.
        The picture, repeats included, is what a paced repeat holds after
        an interrupt. The serial is what an anchored interrupt closes
        from; repeat frames carry none and leave it unchanged.
        """
        serial = getattr(video_frame, "_lingospeak_serial", None)
        if (
            serial is not None
            and self._last_presented_serial is not None
            and serial < self._last_presented_serial
        ):
            # A late (behind) picture the runner pushes after newer
            # frames must not regress presented tracking: repeats and
            # the anchored interrupt both read it as the last picture
            # the viewer saw, and a regressed value sends the film
            # backwards from there. Presented tracking only advances.
            return
        self._last_presented_frame = (
            video_frame.data,
            video_frame.width,
            video_frame.height,
        )
        if serial is not None:
            self._last_presented_serial = serial

    def _yield_kind(self, frame) -> str:
        if getattr(frame, "_lingospeak_direct_idle", False):
            return "direct-idle"
        if frame.idle:
            return "idle-fallback"
        if frame.is_speech:
            return "speech"
        return "tail"

    def _log_frame_yield(self, kind: str, frame) -> None:
        """Counts one yield by kind for the per-reply INFO summary.

        Yields are attributed to the oldest unended segment (or to no
        segment between replies). `_flush_yield_summary` emits one line
        per reply at the segment end, so a presented-order locus still
        reads from the host log (kind counts per reply) without one INFO
        line per picture flooding the journal.
        """
        segment = self._yield_segment()
        key = segment.seq if segment is not None else None
        if self._yield_summary_pending and key != self._yield_summary_key:
            self._flush_yield_summary(self._yield_summary_key)
        counts = self._yield_counts.setdefault(key, {})
        counts[kind] = counts.get(kind, 0) + 1
        self._yield_summary_key = key
        self._yield_summary_pending = True

    def _flush_yield_summary(self, key: int | None) -> None:
        """Emits the counted yield kinds for one segment in one INFO line."""
        counts = self._yield_counts.pop(key, None)
        if self._yield_summary_key == key:
            self._yield_summary_pending = False
        if not counts:
            return
        kinds = ",".join(f"{kind}={counts[kind]}" for kind in sorted(counts))
        log.info(
            "lingospeak frame yield summary segment=%s kinds=%s total=%d",
            key,
            kinds,
            sum(counts.values()),
        )

    def _flush_all_yield_summaries(self) -> None:
        """Flushes every pending yield summary, no-segment bucket first."""
        for key in sorted(self._yield_counts, key=lambda k: (k is not None, k)):
            self._flush_yield_summary(key)

    def _helper_anchored(self, min_version: tuple[int, int, int] = (0, 2, 18)) -> bool:
        """Whether the connected helper supports anchoring at `min_version`."""
        version = _parse_version_tuple(getattr(self._engine, "helper_version", None) or "")
        return version is not None and version >= min_version

    def _interrupt_serial(self) -> int | None:
        """The serial an interrupt sends, or None when unanchored.

        Anchored helpers close from the cut point: the last speech
        picture this generator yielded, whose sound was already handed
        over. The runner flushes its held speech pictures at the
        interrupted end, so by the time closing pictures present, the
        viewer has seen exactly up to this serial and the closing
        pictures continue from it — sound and pictures end together.
        Anchoring at the last presented instead let the flushed held
        pictures step past the closing base and back. Older helpers
        get the legacy empty payload and keep the preserved-tail
        behaviour.
        """
        if not self._helper_anchored():
            return None
        if self._last_yielded_serial is not None:
            return self._last_yielded_serial
        return self._last_presented_serial

    def _idle_serial(self) -> int | None:
        """The presented serial an idle draw sends, or None when unanchored.

        Helpers from 0.2.19 anchor a direct idle draw at the last picture
        presented (see `_interrupt_serial`), instead of the newest handed
        out, which presentation lags by the whole queue depth. Pokes
        send the empty payload instead: a poke's idle-fallback frame
        queues behind any speech still buffered, so it must follow
        the newest handed-out picture, not the last yielded one
        (diag54). Older helpers, 0.2.18 included, get the legacy empty
        payload on both commands.
        """
        if not self._helper_anchored((0, 2, 19)):
            return None
        if self._last_presented_serial is not None:
            return self._last_presented_serial
        return self._last_yielded_serial

    def _queue_pumped(self, frames: list) -> None:
        """Holds pumped frames pending and tops the yield queue up to its cap.

        A pumped batch can exceed the queue cap after a downstream
        suspension; the excess waits in `_pending` and meters into
        `_queue` as it drains, so no speech frame is dropped to make
        room.
        """
        self._tag_received(frames)
        if any(not frame.idle for frame in frames):
            self._held_run = 0
        self._pending.extend(frames)
        self._top_up_queue()

    def _top_up_queue(self) -> None:
        """Moves pending frames into the yield queue up to its cap."""
        cap = max(1, self._config.max_queued_frames)
        while self._pending and len(self._queue) < cap:
            self._queue.append(self._pending.popleft())

    def _topup_target(self) -> int:
        """How many pictures to hold, going by the newest one held. While
        the newest is a reply picture, the full cover against slow draws;
        while it is idle, only what the next reply should wait behind."""
        newest = self._pending[-1] if self._pending else self._queue[-1]
        if not newest.idle:
            return POKE_TOPUP_FRAMES
        return self._idle_frames_ahead

    def _start_topup_poke(self) -> None:
        """Starts a background top-up poke when none is running.

        The poke queues its batch through `_pump_pending` (epoch-checked,
        so an interrupt during the poke discards it) while the iterator
        keeps yielding already-queued frames. `_pump_pending` handles
        `EngineError` itself; any unexpected exception from a background
        poke is logged with its traceback and counted through
        `_note_engine_error`, so repeated failures reach the fatal
        budget and end the session with an error like inline failures.
        """
        task = self._topup_task
        if task is not None and not task.done():
            return
        epoch = self._epoch

        async def _topup() -> None:
            # An interrupt since this poke was created supersedes it: do
            # not pump at all, or this poke would consume the closing
            # batch the drain is about to pump (and discard it as stale).
            if epoch != self._epoch:
                return
            try:
                await self._pump_pending(clear_on_error=False)
            except Exception as exc:  # noqa: BLE001 - unexpected errors surface
                log.warning("lingospeak top-up poke failed", exc_info=exc)
                self._note_engine_error(exc, "top-up poke")  # type: ignore[arg-type]

        self._topup_task = asyncio.ensure_future(_topup())

    async def _drain_closing_frames(
        self, *, suppress_repeats: bool = False
    ) -> AsyncIterator[rtc.VideoFrame]:
        """Yields the engine's post-interrupt closing frames as video-only frames.

        The helper answers an interrupt with closing frames: the model's
        closing pictures over a few frames, carrying silence. They sit in
        the engine queue until pumped, and nothing pumps after an interrupt until the next
        reply, so without this drain they are stranded and the first
        idle frame cuts straight from the last presented speech frame
        to the pure rest picture in one pair — a jump several times
        the normal per-frame change. The closing frames are yielded
        here, paced like idle frames and with no audio (their silence
        is no segment audio), after the interrupted segment end (the
        runner clears its queues at that end, which would truncate a
        closing yielded before it). The drain presents at most
        `CLOSING_DRAIN_MAX_FRAMES` closing frames within
        `CLOSING_DRAIN_MAX_SECONDS` of the closing pictures landing.
        Waiting for those pictures is bounded separately by
        `CLOSING_POKE_MAX_SECONDS`: while it waits, the drain presents
        the last yielded picture paced, and rest frames a poke hands
        out before the closing pictures are held back, so a slow helper
        can delay the closing pictures but never cut straight to rest.
        Past that bound the drain ends and the held frames queue for
        the normal yield path, as before; anything else in a pumped
        batch (a reply fed during the drain) queues back too.
        """
        deadline = time.monotonic() + CLOSING_DRAIN_MAX_SECONDS
        poke_deadline = time.monotonic() + CLOSING_POKE_MAX_SECONDS
        yielded = 0

        def _drain_repeat():
            # Repeats while the poke draws hold the last presented
            # picture (the anchored closing continues the film from
            # just after it). While presented tracking lags the last
            # yielded serial, repeating that older picture would send
            # the film backwards once the newer yielded frames
            # present, and repeating the last yielded picture would
            # jump the film ahead of the anchored closing. Yield
            # nothing then: the synchronizer holds the last presented
            # frame on screen through the wait either way.
            if suppress_repeats:
                return None
            if (
                self._last_presented_frame is not None
                and self._last_yielded_serial != self._last_presented_serial
            ):
                return None
            return self._repeat_frame(self._repeat_source())

        def _superseded() -> bool:
            # A newer segment reached its interrupted end: its end (and
            # the drain after it) supersedes this batch, as before. An
            # epoch bump with no such segment is the same interruption
            # signalled twice -- the hosted path delivers both the
            # clear_buffer RPC and the interrupted datastream segment
            # end -- and the helper keeps the one close across the
            # second stop, so this drain adopts the new epoch while
            # its poke is still in flight instead of aborting to rest
            # (dev barge captures, 2026-12-29).
            seg = self._yield_segment()
            return (
                seg is not None
                and seg.started
                and seg.end_pending
                and seg.end_interrupted
            )

        while self._closing_drain_pending and time.monotonic() < poke_deadline:
            segment = self._yield_segment()
            if (
                segment is not None
                and segment.started
                and segment.end_pending
                and segment.end_interrupted
            ):
                # A newer stop: its segment end goes first, as that end drops
                # the video the runner holds. The loop head drains after it.
                # An implicit idle-only segment (never started) does not
                # supersede: the same interrupt signalled twice marks it
                # too, and returning here would strand the closing batch
                # mid-set on slow runners.
                return
            # The pending flag stays set across poke batches: the drain
            # keeps poking until a batch completes the closing set
            # (its last picture ends the reply) or a bound below gives
            # up. Stopping after the first batch let idle frames pumped
            # meanwhile pop between this batch's closing pictures and
            # the next batch's, presenting rest mid-descent.
            epoch = self._epoch
            held_rest: list = []

            def _hold_rest(frames_to_hold) -> None:
                # Keep only the last idle-ahead number of held rest
                # pictures: a helper answering every poke with rest
                # frames must not flood the queue when the bound ends
                # the drain. The held pictures are interchangeable rest
                # pictures; the newest ones are the ones that queue.
                held_rest.extend(frames_to_hold)
                del held_rest[: -self._idle_frames_ahead]

            tail_batch = bool(self._closing_tail)
            if self._closing_tail:
                # Closing-tail frames pumped before the interrupt (see
                # _interrupt_local): present them first, in order, ahead
                # of anything the engine still hands out.
                frames = list(self._closing_tail)
                self._closing_tail.clear()
            elif queued_frames := [
                frame
                for frame in (*self._queue, *self._pending)
                if not frame.idle and not frame.is_speech
            ]:
                # Closing pictures a top-up poke already queued while
                # this drain was presenting: earlier pictures than
                # anything the next poke hands out, so present them
                # first in queue order instead of poking past them and
                # stranding them behind later closing frames (where
                # the passed-serial guard would drop them).
                queued_ids = {id(frame) for frame in queued_frames}
                self._queue = deque(
                    frame for frame in self._queue if id(frame) not in queued_ids
                )
                self._pending = deque(
                    frame for frame in self._pending if id(frame) not in queued_ids
                )
                frames = queued_frames
            else:
                # Awaited inline, this poke would starve capture behind
                # every executor item already queued ahead of it (the
                # anchored interrupt, an in-flight top-up draw) plus its
                # own pulls. Run it as a task and present the last yielded
                # picture paced while it draws, bounded by
                # CLOSING_POKE_MAX_SECONDS rather than the presenting
                # deadline: giving up at the presenting deadline queues
                # the poke's frames when they land, behind whatever rest
                # picture the normal path draws meanwhile, and the mouth
                # cuts straight from the last speech picture to rest. A
                # poke can also land with rest frames only, while the
                # closing pictures are still being drawn inside the
                # helper: those rest frames are held back and the drain
                # pokes again, so rest is never presented before the
                # closing pictures. Past the poke bound the held frames
                # queue for the normal path and the drain ends, as before.
                frames = None
                while frames is None:
                    if self._closed or time.monotonic() >= poke_deadline:
                        if held_rest:
                            self._queue_pumped(held_rest)
                        self._closing_drain_pending = False
                        return
                    if epoch != self._epoch:
                        if _superseded():
                            frames = []
                            break
                        epoch = self._epoch
                    poke = asyncio.ensure_future(
                        self._run_engine(self._engine.pump_frames)
                    )
                    self._closing_poke_task = poke

                    def _queue_late_poke(
                        done, _epoch=epoch, _held=tuple(held_rest)
                    ) -> None:
                        if self._closing_poke_task is done:
                            self._closing_poke_task = None
                        if done.cancelled():
                            return
                        try:
                            late = done.result()
                        except EngineError as exc:
                            self._note_engine_error(exc, "closing pump")
                            return
                        self._note_engine_success()
                        self._tag_received(late)
                        if self._closed or (
                            _epoch != self._epoch and _superseded()
                        ):
                            return
                        for late_frame in late:
                            if not late_frame.is_speech:
                                late_frame.idle = True
                        self._queue_pumped([*_held, *late])

                    poke_landed = poke.done() or (
                        self._last_yielded_frame is not None
                        and await self._wait_poke_lands(poke)
                    )
                    while (
                        not poke_landed
                        and not poke.done()
                        and self._last_yielded_frame is not None
                    ):
                        if (
                            self._closed
                            or time.monotonic() >= poke_deadline
                        ):
                            break
                        if epoch != self._epoch:
                            if _superseded():
                                break
                            epoch = self._epoch
                        await self._pace()
                        repeat = _drain_repeat()
                        if repeat is None:
                            continue
                        self.stats["idle_frames"] += 1
                        if self.metering is not None:
                            ok = self.metering.record_frame(speech=False, idle=True)
                            if not ok:
                                self._closing_lease_stopped = True
                                self.stats["lease_stops"] += 1
                                poke.add_done_callback(_queue_late_poke)
                                self._closing_drain_pending = False
                                return
                        if self._debug_frames:
                            log.debug(
                                "lingospeak frame yield t=%.3f kind=repeat-closing",
                                time.monotonic(),
                            )
                        yield repeat
                    if not poke.done() and self._last_yielded_frame is not None:
                        poke.add_done_callback(_queue_late_poke)
                        self._closing_drain_pending = False
                        return
                    try:
                        batch = await poke
                    except EngineError as exc:
                        self._note_engine_error(exc, "closing pump")
                        if held_rest:
                            self._queue_pumped(held_rest)
                        self._closing_drain_pending = False
                        return
                    self._note_engine_success()
                    self._tag_received(batch)
                    if epoch != self._epoch:
                        if _superseded():
                            frames = []
                            break
                        epoch = self._epoch
                    if not batch:
                        # The helper handed out nothing: no closing
                        # pictures are coming from it right now, so the
                        # drain ends here as it did before rest frames
                        # were held back. Any rest frames already held
                        # queue below, ahead of the batch remainder.
                        frames = []
                        break
                    first_closing = next(
                        (
                            index
                            for index, frame in enumerate(batch)
                            if not frame.is_speech and not frame.idle
                        ),
                        None,
                    )
                    first_speech = next(
                        (index for index, frame in enumerate(batch) if frame.is_speech),
                        None,
                    )
                    if first_closing is not None and (
                        first_speech is None or first_closing < first_speech
                    ):
                        _hold_rest(batch[:first_closing])
                        frames = batch[first_closing:]
                        break
                    if first_speech is not None:
                        # A new reply's frames reached the drain before
                        # any closing pictures: keep the previous
                        # behaviour and queue the batch for the normal
                        # yield path (behind the rest frames held back so
                        # far, in handout order) instead of holding
                        # speech back.
                        _hold_rest(batch[:first_speech])
                        frames = batch[first_speech:]
                        break
                    # Rest frames only: the closing pictures may still
                    # be drawing inside the helper. Hold the rest frames
                    # back and poke again, presenting the last yielded
                    # picture paced meanwhile, one repeat per re-poke,
                    # so capture keeps its cadence and the re-poke rate
                    # stays at the frame rate.
                    _hold_rest(batch)
                    if time.monotonic() >= poke_deadline:
                        self._queue_pumped(held_rest)
                        self._closing_drain_pending = False
                        return
                    await self._pace()
                    if self._last_yielded_frame is None:
                        continue
                    repeat = _drain_repeat()
                    if repeat is None:
                        continue
                    self.stats["idle_frames"] += 1
                    if self.metering is not None:
                        ok = self.metering.record_frame(speech=False, idle=True)
                        if not ok:
                            self._closing_lease_stopped = True
                            self.stats["lease_stops"] += 1
                            self._queue_pumped(held_rest)
                            self._closing_drain_pending = False
                            return
                    if self._debug_frames:
                        log.debug(
                            "lingospeak frame yield t=%.3f kind=repeat-closing",
                            time.monotonic(),
                        )
                    yield repeat
                deadline = max(
                    deadline, time.monotonic() + CLOSING_DRAIN_MAX_SECONDS
                )
            if epoch != self._epoch:
                if _superseded():
                    continue
                # The same interrupt signalled twice while the poke was
                # in flight (no newer segment supersedes): adopt the
                # new epoch and present this batch instead of dropping
                # it on the floor.
                epoch = self._epoch
            closing = []
            remainder = []
            for index, frame in enumerate(frames):
                if frame.is_speech or frame.idle:
                    remainder = frames[index:]
                    break
                closing.append(frame)
                if frame.ends_reply:
                    remainder = frames[index + 1 :]
                    break
            deferred: list = []
            for index, frame in enumerate(closing):
                if self._closed or epoch != self._epoch:
                    deferred.extend(closing[index:])
                    break
                if yielded >= CLOSING_DRAIN_MAX_FRAMES or time.monotonic() >= deadline:
                    deferred.append(frame)
                    continue
                await self._pace()
                if self._closed or epoch != self._epoch:
                    deferred.extend(closing[index:])
                    break
                self.stats["idle_frames"] += 1
                yielded += 1
                if self.metering is not None:
                    ok = self.metering.record_frame(speech=False, idle=True)
                    if not ok:
                        self._closing_lease_stopped = True
                        self.stats["lease_stops"] += 1
                        self._closing_drain_pending = False
                        return
                if self._debug_frames:
                    log.debug(
                        "lingospeak frame yield t=%.3f kind=closing queue=%d",
                        time.monotonic(),
                        len(self._queue),
                    )
                digest = hashlib.blake2b(frame.bgra, digest_size=16).digest()
                if digest in self._presented_closing:
                    continue
                self._presented_closing.add(digest)
                self._last_yielded_frame = (frame.bgra, frame.width, frame.height)
                self._note_yielded(frame)
                self._log_frame_yield("closing", frame)
                yield self._to_video_frame(frame)
            if epoch != self._epoch:
                # A newer stop supersedes this batch, as it does the queue:
                # its own closing frames come from the engine next. The
                # dropped frames keep their serials. When no newer segment
                # superseded, the pending flag stays set on purpose: the
                # loop head drains again at once and pokes the regenerated
                # closing batch (anchored at the last yielded picture, so
                # it continues this batch's run) before any rest frame
                # presents. Clearing it here would strand that batch to
                # the normal queue path, behind pumped rest frames.
                continue
            if closing:
                # Progress: the next closing batch gets the same poke
                # bound from now, like the presenting deadline. Without
                # this, a slow runner spends the whole bound on the
                # first batches and the drain gives up mid-set,
                # presenting rest before the last closing pictures.
                poke_deadline = max(
                    poke_deadline, time.monotonic() + CLOSING_POKE_MAX_SECONDS
                )
            if closing and closing[-1].ends_reply and not tail_batch:
                # Batch complete: the closing set is fully presented,
                # so the normal path (and its loop-top reorder) may
                # resume with what queues behind it. A pre-pumped
                # closing-tail batch does not complete the set: its
                # last picture ends the reply by construction, and the
                # engine closing pictures still follow.
                self._closing_drain_pending = False
            if held_rest or deferred or remainder:
                # Deferred closing frames belong to the closed segment:
                # mark them idle so the normal yield path presents them
                # video-only, with no playback start and no heard count
                # charged to whatever segment yields them next. They
                # queue ahead of the rest frames held back while
                # waiting for the closing pictures, so the closing run
                # completes before rest presents; the batch remainder
                # (a new reply fed during the drain) follows both.
                for frame in deferred:
                    frame.idle = True
                self._queue_pumped(deferred + held_rest + remainder)
            if not closing:
                # No closing pictures in this batch (a new reply's
                # frames reached the drain first): the drain is done
                # for this interrupt and the queued frames present via
                # the normal path, so the pending flag clears here too —
                # leaving it set would hold those queued speech frames
                # at the loop top until the poke bound expires.
                self._closing_drain_pending = False
                return

    async def _pump_pending(
        self, *, reset_idle: bool = False, clear_on_error: bool = True
    ) -> bool | None:
        """Pokes the engine once and queues whatever it drew.

        Returns True when frames arrived, False when the engine had
        none drawn, and None when an epoch change or an engine error
        discarded the batch: the caller then re-loops instead of
        treating the poke as empty. With `clear_on_error` false (the
        early top-up poke while frames are still buffered), an error
        only counts toward the fatal budget and leaves the buffered
        frames and segments for the queue-empty poke to handle.
        """
        epoch = self._epoch

        def _poke():
            self._drawing, self._drawing_epoch = [], epoch
            self._poking = True
            try:
                return self._engine.pump_frames()
            finally:
                self._poking = False
                self._drawing = []

        try:
            frames = await self._run_engine(_poke)
        except EngineError as exc:
            self._note_engine_error(exc, "pump")
            if clear_on_error:
                self._queue.clear()
                self._pending.clear()
                self._reset_feed_credit()
                for pending in self._segments:
                    pending.end_pending = True
                    pending.end_interrupted = True
                    pending.end_after_frame = False
                self._producer_segment = None
            return None
        self._note_engine_success()
        # Tag before the epoch check: a batch a racing interrupt discards
        # still consumed handed-out serials on the helper side.
        self._tag_received(frames)
        if epoch != self._epoch:
            return None
        if not frames:
            return False
        if reset_idle:
            segment = self._yield_segment()
            if segment is not None:
                segment.idle_after_reply_end = 0
        self._midsegment_waits = 0
        self._queue_pumped(frames)
        return True

    async def _pace(self) -> None:
        interval = 1.0 / self._config.fps if self._config.fps > 0 else FRAME_SECONDS
        now = time.monotonic()
        if self._next_due is None or self._next_due < now - 0.25:
            self._next_due = now
        delay = self._next_due - now
        if delay > 0:
            await asyncio.sleep(delay)
            self._next_due += interval
        else:
            self._next_due = max(self._next_due, time.monotonic()) + interval

    def _running_poke_task(self) -> asyncio.Future | None:
        """The background poke currently holding the engine executor, if any."""
        for task in (self._closing_poke_task, self._topup_task):
            if task is not None and not task.done():
                return task
        return None

    def _background_poke_running(self) -> bool:
        """True while a top-up or closing poke holds the engine executor."""
        return self._running_poke_task() is not None

    async def _wait_poke_lands(self, task: asyncio.Future) -> bool:
        """Waits one pace interval for a background poke; True when it landed.

        The grace interval keeps an ordinary fast poke on the normal path:
        repeats present only while a poke outlasts a whole frame period, by
        which point capture would otherwise miss the frame anyway. A failed
        poke counts as landed; its error is noted by whoever owns it, and
        the caller falls through to the inline handling.
        """
        # The floor keeps an executor round-trip from counting as a stall
        # at high frame rates: the grace is wall-clock cover, one frame
        # period at presentation rates.
        interval = max(
            1.0 / self._config.fps if self._config.fps > 0 else FRAME_SECONDS,
            0.04,
        )
        if self._sound_ahead and self._next_due is not None:
            # Sound is ahead of the pictures: the next 40 ms is due on time
            # however long the catching up takes.
            interval = max(0.0, self._next_due - time.monotonic())
        # `asyncio.wait`, not `wait_for(shield(task), ...)`: on Python
        # 3.11, cancelling a task that is suspended in
        # `wait_for(shield(...))` inside an async generator (the
        # iterator being closed through the runner's forward task)
        # can swallow the cancellation and leave the generator
        # looping forever, so runner close never completes. `wait`
        # leaves the poke task untouched either way, and every caller
        # still retrieves the poke's result or exception itself (the
        # inline await after this returns True, `_topup`'s own
        # handler, or the closing poke's done callback), so a landed
        # poke counts here whether it succeeded or failed, exactly as
        # the shielded wait reported it.
        done, _pending = await asyncio.wait({task}, timeout=interval)
        return task in done

    def _silence_frame(self) -> rtc.AudioFrame:
        """One frame period of silence at the published audio rate."""
        rate = self._config.audio_rate
        channels = self._config.audio_channels or 1
        fps = self._config.fps
        spc = max(1, round(rate / fps)) if fps and fps > 0 else int(rate * FRAME_SECONDS)
        frame = rtc.AudioFrame(bytes(2 * channels * spc), rate, channels, spc)
        setattr(frame, "_lingospeak_silence", True)
        return frame

    @overload
    async def _repeat_frame_paced(
        self, kind: str, *, pair_silence: Literal[True]
    ) -> tuple[
        bool, rtc.VideoFrame | tuple[rtc.AudioFrame, rtc.VideoFrame] | AudioSegmentEnd | None
    ]: ...

    @overload
    async def _repeat_frame_paced(
        self, kind: str, *, pair_silence: Literal[False] = ...
    ) -> tuple[bool, rtc.VideoFrame | AudioSegmentEnd | None]: ...

    async def _repeat_frame_paced(
        self, kind: str, *, pair_silence: bool = False
    ) -> tuple[
        bool, rtc.VideoFrame | tuple[rtc.AudioFrame, rtc.VideoFrame] | AudioSegmentEnd | None
    ]:
        """Paces one repeat of `_repeat_source()` while an engine draw runs.

        Mid-segment, a late picture not yet shown goes out in place of
        that repeat, one from a poke still drawing included.

        Returns `(lease_stopped, item)`: item is the repeat VideoFrame,
        a `(silence, repeat)` tuple when `pair_silence` is set, or the
        interrupted AudioSegmentEnd (or None) when the hosted lease
        stopped the generator mid-repeat, in which case the caller
        yields the item if present and returns. Repeats carry no
        speech audio and charge no playback or heard counts; metering
        records them as idle frames, like every other repeat site.
        Callers guard on a picture existing to repeat.

        `pair_silence` is set while a segment is presenting or a
        real segment waits at its head: repeat-only yields advance
        the video track's cumulative capture time while the audio
        track's pauses, so every repeat mid-segment permanently
        shifts the segment's presented mouth from its paired audio
        by one frame period, and a repeat at the head shifts the
        whole segment's presented base when it lands before the
        first speech pair. Pairing one silence frame per repeat
        keeps both tracks' cumulative times advancing together
        through the draw wait.
        """
        await self._pace()
        drawn = self._newest_drawn() if pair_silence else None
        segment = self._held_sound_segment() if pair_silence else None
        behind = self._take_behind() if pair_silence else None
        serial = None
        if drawn is not None:
            behind, serial = drawn
        if behind is not None:
            # A late picture older than the last yielded frame must
            # not show now: it would present after those newer frames
            # and send the film backwards. Only a behind picture at
            # or ahead of the last yielded serial (the newest drawn,
            # or the last yielded itself held back as late) may show.
            # Anything older is treated as no behind picture and the
            # repeat decision below handles the slot.
            behind_serial = serial
            if behind_serial is None:
                behind_serial = getattr(behind, "_lingospeak_serial", None)
            if (
                behind_serial is not None
                and self._last_yielded_serial is not None
                and behind_serial < self._last_yielded_serial
            ):
                behind = None
                serial = None
        if (
            behind is None
            and self._last_presented_frame is not None
            and self._last_yielded_epoch != self._epoch
            and self._last_presented_serial is not None
            and self._last_yielded_serial is not None
            and self._last_presented_serial < self._last_yielded_serial
            and self._last_yielded_frame is not None
        ):
            if segment is not None:
                # A reply is presenting: yield nothing this slot (the
                # caller moves on; the synchronizer holds the last
                # presented frame meanwhile). Holding the last yielded
                # picture here would repeat its sound pairing out of
                # step with the presenting segment.
                return False, None
            # No presenting segment: the repeat source would be the
            # stale presented picture while newer yielded frames are
            # still to present: sending it now goes backwards once
            # those present, and yielding nothing leaves a presented
            # gap for the whole wait. Hold the last yielded picture
            # instead: forward, filled, and the next real frame
            # continues from it. The closing pictures anchor at that
            # same last yielded picture (the cut point), so the film
            # continues forward into them.
            repeat = self._repeat_frame(self._last_yielded_frame)
            if pair_silence:
                silence = self._silence_frame()
                self.stats["audio_frames_yielded"] += 1
                self.stats["audio_samples_yielded"] += silence.samples_per_channel
                return False, (silence, repeat)
            return False, repeat
        # Segment-head hold: no newer picture drawn yet and no held
        # sound played yet, within the cap from the segment's start.
        # The slot pairs silence with the repeat below instead of
        # playing the next sound under the repeated picture.
        head_holding = (
            segment is not None
            and behind is None
            and segment.heard_frames <= 1
            and segment.head_started_mono_s is not None
            and time.monotonic() - segment.head_started_mono_s < SEGMENT_HEAD_SOUND_HOLD_MAX_S
        )
        self.stats["idle_frames"] += 1
        if self.metering is not None:
            ok = self.metering.record_frame(
                speech=segment is not None and not head_holding,
                idle=segment is None or head_holding,
            )
            if not ok:
                lease_segment = await self._lease_stop_pending_end()
                if lease_segment is None:
                    return True, None
                self._emit_playback_finished(lease_segment, True)
                return True, AudioSegmentEnd(interrupted=True)
        if self._debug_frames:
            log.debug(
                "lingospeak frame yield t=%.3f kind=%s",
                time.monotonic(),
                kind,
            )
        # Chosen after the pace wait: a stop during it changes the source.
        if behind is None:
            repeat = self._repeat_frame(self._repeat_source())
        else:
            repeat = self._show_behind(behind, serial)
        if segment is not None and not head_holding:
            return False, (self._take_held_sound(segment, repeated=behind is None), repeat)
        if pair_silence:
            if head_holding:
                self.stats["head_sound_holds"] += 1
            silence = self._silence_frame()
            self.stats["audio_frames_yielded"] += 1
            self.stats["audio_samples_yielded"] += silence.samples_per_channel
            return False, (silence, repeat)
        return False, repeat

    def _take_behind(self) -> Any:
        """The newest late picture of the presenting segment, once.

        A picture whose sound played more than
        `LATE_PICTURE_MAX_LAG_SLOTS` slots before the next sound to
        play is left out (it stays counted as dropped): the last
        picture holds this slot instead, and the first picture drawn
        for sound not yet played presents in step when it arrives.
        """
        behind, self._behind = self._behind, None
        if behind is None or behind[0] is not self._yield_segment() or behind[0].end_pending:
            return None
        if behind[0].heard_frames - behind[2] > LATE_PICTURE_MAX_LAG_SLOTS:
            return None
        return behind[1]

    def _watch_drawing(self) -> None:
        """Collects each picture of a poke as the engine reads it.

        `pump_frames` returns a batch only once all of it is drawn, which a
        slow helper reaches long after the first picture. An engine without
        a message reader is left alone.
        """
        read = getattr(self._engine, "_read_message", None)
        if read is None:
            return

        def _read(*args):
            message = read(*args)
            if message[0] == MSG_FRAME and self._poking:
                self._drawing.append(message[1])
            return message

        setattr(self._engine, "_read_message", _read)

    def _newest_drawn(self) -> tuple[Any, int] | None:
        """The newest late picture a running poke has delivered, with its serial.

        Also restarts the stuck count whenever that poke has drawn more.
        """
        drawing = self._drawing
        count = len(drawing)
        if count != self._drawn_seen:
            self._drawn_seen = count
            if count:
                self._held_run = 0
        # Only pictures whose sound has played: never ahead of the voice.
        index = min(count, self._sound_ahead) - 1
        if index < 0 or self._drawing_epoch != self._epoch or self._queue or self._pending:
            return None
        # The picture at `index` pairs with the sound at that index of
        # the played-but-unpictured run, which is `_sound_ahead - index`
        # slots behind the next sound to play. Past the lag bound it is
        # left out like an old behind picture (see `_take_behind`); it
        # is counted when its batch pops it as late.
        if self._sound_ahead - index > LATE_PICTURE_MAX_LAG_SLOTS:
            return None
        # Tagged only when the poke returns, in this order.
        serial = self._next_serial + index
        if self._previewed is not None and serial <= self._previewed:
            return None
        frame = _parse_frame(drawing[index])
        if frame.idle:
            return None
        self._previewed = serial
        return frame, serial

    def _show_behind(self, frame, serial: int | None = None) -> rtc.VideoFrame:
        """Presents a late picture: newer than the one on screen."""
        picture = (frame.bgra, frame.width, frame.height)
        self._last_yielded_frame = picture
        self._note_yielded(frame)
        self.stats["late_pictures_dropped"] -= 1
        if (segment := self._yield_segment()) is not None:
            segment.hold_run = 0
        video = self._to_video_frame(frame)
        if serial is not None:
            setattr(video, "_lingospeak_serial", serial)
            self._last_yielded_serial = serial
            self._last_yielded_epoch = self._epoch
        return video

    def _held_sound_segment(self) -> _SegmentState | None:
        """The segment whose next 40 ms may play under a held picture, or None.

        That takes a started segment with fed audio still unplayed, whose
        picture is late rather than undrawable: the engine draws a frame
        only with its look-ahead audio, unless the reply's input is done.
        """
        segment = self._yield_segment()
        index = self._sound_ahead
        if (
            segment is None
            or not segment.started
            or segment.end_pending
            or self._held_run >= HELD_SOUND_MAX_FRAMES
            or index >= len(self._unheard)
            or self._unheard[index][0] is not segment
        ):
            return None
        if not segment.input_done:
            last = index + ENGINE_LOOKAHEAD_FRAMES - 1
            if last >= len(self._unheard):
                return None
        return segment

    def _take_held_sound(self, segment: _SegmentState, *, repeated: bool) -> rtc.AudioFrame:
        """Plays the next unplayed 40 ms of `segment` and counts it as heard.

        `repeated` says the picture beside it is the one already on screen.
        """
        _, rate, samples = self._unheard[self._sound_ahead]
        self._sound_ahead += 1
        self._held_run += 1
        self._credit_yielded += 1
        if self._fed_ahead() < FEED_CREDIT_FRAMES:
            self._release_feed_credit()
        audio = self._resample(samples, rate)
        if not self._config.publish_audio:
            self._emit_playback_scheduled(segment, SimpleNamespace(audio_rate=rate, audio=samples))
        segment.heard_frames += 1
        if repeated:
            self.stats["held_sound_frames"] += 1
            segment.held_frames += 1
            segment.hold_run += 1
            segment.longest_hold = max(segment.longest_hold, segment.hold_run)
            self.stats["longest_held_sound_ms"] = max(
                self.stats["longest_held_sound_ms"], segment.longest_hold * 40
            )
        self.stats["audio_frames_yielded"] += 1
        self.stats["audio_samples_yielded"] += audio.samples_per_channel
        return audio

    def _log_held_pictures(self, segment: _SegmentState) -> None:
        """One line for a reply that held any picture, at its segment end."""
        if not segment.held_frames:
            return
        log.info(
            "held pictures: reply=%d reply_longest_ms=%d call=%d call_longest_ms=%d",
            segment.held_frames,
            segment.longest_hold * 40,
            self.stats["held_sound_frames"],
            self.stats["longest_held_sound_ms"],
        )

    def _note_ends_reply(self, segment: _SegmentState) -> None:
        segment.ends_reply_yielded = True
        if segment.flushed:
            segment.end_pending = True
            segment.end_interrupted = False
            segment.end_after_frame = True

    def _repeat_frame(self, cached: tuple[bytes, int, int] | None) -> rtc.VideoFrame:
        """A fresh video frame repeating a cached picture.

        Callers guard on a picture existing and use this only while no speech audio is owed
        presentation (before a segment's first frame, during the closing
        drain, or while an idle draw waits behind a poke), so the repeat
        carries no audio, no serial and no playback accounting.
        """
        assert cached is not None
        bgra, width, height = cached
        return rtc.VideoFrame(width, height, rtc.VideoBufferType.BGRA, bgra)

    def _to_video_frame(self, frame) -> rtc.VideoFrame:
        video = rtc.VideoFrame(frame.width, frame.height, rtc.VideoBufferType.BGRA, frame.bgra)
        if frame.idle:
            # Tagging idle yields lets the runner drop held rest frames
            # at an interrupted end instead of flushing them ahead of
            # the closing pictures (see `_flush_held_video`).
            setattr(video, "_lingospeak_idle", True)
        if not frame.idle and not frame.is_speech:
            # A rest-drawn reply frame: a closing tail frame past the
            # last audible chunk, or a closing frame. Tagging it lets the
            # runner tell these apart from stale speech when a clear
            # lands after this generator already yielded them.
            setattr(video, "_lingospeak_closing_tail", True)
        serial = getattr(frame, "_lingospeak_serial", None)
        if serial is not None:
            setattr(video, "_lingospeak_serial", serial)
        _seg = self._yield_segment()
        if _seg is not None and not frame.idle:
            setattr(video, "_lingospeak_slot", _seg.heard_frames - 1)
        return video

    def _to_audio_frame(self, frame) -> rtc.AudioFrame | None:
        if frame.idle:
            return None
        return self._resample(frame.audio, frame.audio_rate, finish=frame.ends_reply)

    def _resample(self, source: array, rate: int, *, finish: bool = False) -> rtc.AudioFrame:
        if self._out_resampler is None or rate != self._out_rate:
            self._out_resampler = Resampler(rate, self._config.audio_rate)
            self._out_rate = rate
        samples = self._out_resampler.process(source)
        if finish:
            samples.extend(self._out_resampler.finish())
        return self._published_audio(samples)

    def _finish_resampler(self) -> rtc.AudioFrame | None:
        """The resampler's held tail, for a reply whose last picture was dropped."""
        if self._out_resampler is None:
            return None
        samples = self._out_resampler.finish()
        if not samples:
            return None
        audio = self._published_audio(samples)
        self.stats["audio_frames_yielded"] += 1
        self.stats["audio_samples_yielded"] += audio.samples_per_channel
        return audio

    def _published_audio(self, samples: array) -> rtc.AudioFrame:
        return rtc.AudioFrame(
            float_to_int16_bytes(samples),
            self._config.audio_rate,
            self._config.audio_channels,
            len(samples),
        )


def _log_future_error(future) -> None:
    error = future.exception()
    if error is not None:
        log.warning("lingospeak engine interrupt failed: %s", error)


def _log_play_at_future_error(future) -> None:
    if future.cancelled():
        return
    error = future.exception()
    if error is not None:
        log.debug("lingospeak playback_scheduled rpc failed: %s", error)


class _CodecAvatarRunner(AvatarRunner):
    """The framework runner, publishing video with an explicit codec and bitrate.

    `AvatarRunner._publish_track` in livekit-agents 1.9.2 sets no `video_codec`, so this
    subclass repeats its publish step with the codec and encoding the hosted-render
    measurement chose (H264, 2.5 Mbit/s cap). `_forward_video` is overridden
    for the same reason: it holds video frames back
    `PRESENTATION_VIDEO_DELAY_FRAMES` behind their paired audio, because the
    presented mouth otherwise leads the presented voice (see the constant),
    and in customer playback (`publish_audio=False`) audio frames are
    counted for playback position and dropped instead of pushed, and the
    segment-end notify forwards the frame's interrupted flag. The exact
    version pin in `pyproject.toml` is what makes overriding these private
    steps safe. A pin bump re-audits both overrides in the same commit.
    """

    _debug_frames = False
    # Class default so runners built without __init__ forward in
    # publishing mode; __init__ overrides it from the config value.
    _publish_audio = True

    def __init__(self, *args, codec: str = "h264", publish_audio: bool = True, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._codec_name = codec.lower()
        self._publish_audio = publish_audio
        # livekit-agents 1.9.2's AvatarRunner sets `_read_audio_task` in
        # __init__ but start()/aclose() use `_read_audio_atask`, so aclose()
        # before start() raises AttributeError and masks cancellation.
        self._read_audio_atask = None
        self._publish_task: asyncio.Task | None = None
        self._held_video_frames: deque = deque()
        self._held_audio = bytearray()
        # Last ~100 ms of pushed (non-synthesized) audio samples, kept
        # so an interrupt cut can end the sound with a short faded
        # tail instead of a hard step (see `_cut_audio_queue`).
        self._recent_audio: deque = deque()
        self._recent_audio_samples = 0
        self._held_audio_rate = 0
        self._held_audio_channels = 0
        self._debug_frames = log.isEnabledFor(logging.DEBUG)
        self._debug_forward_counts: dict[str, int] = {
            "video_received": 0,
            "video_pushed": 0,
            "video_flushed": 0,
        }
        # Set once the first picture / first sound of the call has been
        # pushed to the synchronizer. The worker's served-by publish
        # waits on these so it never touches the helper before the
        # call is visibly and audibly underway.
        self._first_video_pushed = asyncio.Event()
        self._first_audio_pushed = asyncio.Event()

    async def _forward_video(self) -> None:
        """The framework forwarding loop, with video held behind its audio.

        Audio frames go straight to the synchronizer as in 1.9.2. Video
        frames wait in a small hold queue and are pushed to the
        synchronizer only once more than the delay count is buffered, so
        each frame is presented that many frame periods after the audio
        it was paired with by the generator. Both segment ends flush
        the held frames before the playback-finished notification: at
        an interrupt they belong to sound already handed over, so they
        present ahead of the closing pictures at the same cut point,
        and the synchronizer queues are not cleared out from under
        that sound. In customer playback (`publish_audio=False`)
        audio frames are counted for playback position but never pushed
        to the synchronizer, and the segment-end notify forwards
        `frame.interrupted` instead of the hard-coded `False`; held
        video still flushes or drops as above. In customer mode the
        counted position is the full yielded duration, whereas published
        mode counts only presented samples (its held tail drops on an
        interrupted end), so the modes differ by at most the held tail on
        an interrupt. A counted audio frame
        also marks playback as playing, because the read loop may have
        consumed the whole pipelined segment and had its playing state
        reset by the previous segment end before this segment ends, so
        the finished notify (segment end and clear paths) cannot rely
        on receive-time state alone in customer mode.
        """
        async for frame in self._video_gen:
            if isinstance(frame, AudioSegmentEnd):
                if getattr(self, "_first_sound_logged", False):
                    # No slot-0 picture was pushed for this answer (left
                    # out past the lag bound, or the segment ended
                    # first): still emit its first-picture line, marked
                    # slot=-1, and re-arm the first-sound line for the
                    # next answer.
                    log.info(
                        "firstpicturepushed seg=%d t=%.3f slot=-1 delta_after_firstsound_ms=-2",
                        getattr(self, "_first_sound_seg", -1),
                        time.monotonic(),
                    )
                    self._first_sound_logged = False
                if frame.interrupted:
                    # One cut point: speech pictures already held were
                    # drawn for sound already handed to the synchronizer,
                    # so they present (flushed, in order) before the
                    # closing pictures that follow; the synchronizer
                    # queues are not cleared out from under the sound
                    # still playing. Sound and pictures behind the cut
                    # were already dropped at the generator.
                    await self._flush_held_video(drop_idle=True)
                    self._drop_held_audio()
                    # Cut the sound at the same frontier (softly: a
                    # faded tail replaces the hard step).
                    self._cut_audio_queue()
                else:
                    await self._flush_held_audio()
                    await self._flush_held_video()
                if self._debug_frames:
                    log.debug(
                        "lingospeak forward segment end t=%.3f interrupted=%s counts=%s",
                        time.monotonic(),
                        frame.interrupted,
                        getattr(self, "_debug_forward_counts", {}),
                    )
                # notify the agent that the audio has finished playing
                if self._audio_playing:
                    notify_task = self._audio_recv.notify_playback_finished(
                        playback_position=self._playback_position,
                        interrupted=frame.interrupted if not self._publish_audio else False,
                    )
                    self._audio_playing = False
                    self._playback_position = 0.0
                    if asyncio.iscoroutine(notify_task):
                        task = asyncio.create_task(notify_task)
                        self._tasks.add(task)
                        task.add_done_callback(self._tasks.discard)
                continue

            if not self._video_publication:
                await self._publish_track()

            if isinstance(frame, rtc.VideoFrame):
                self._held_video_frames.append(frame)
                self._debug_count("video_received")
                while len(self._held_video_frames) > PRESENTATION_VIDEO_DELAY_FRAMES:
                    await self._push_video_frame(self._held_video_frames.popleft())
                    self._debug_count("video_pushed")
                continue

            if isinstance(frame, rtc.AudioFrame):
                if self._publish_audio:
                    await self._forward_audio(frame)
                else:
                    # Synthesized silence paired with a repeat is not
                    # audio the sender pushed, so it never counts toward
                    # the playback position reported back.
                    synthesized = bool(getattr(frame, "_lingospeak_silence", False))
                    if (
                        not synthesized
                        and self._playback_position == 0.0
                        and frame.duration > 0.0
                    ):
                        notify_task = self._audio_recv.notify_playback_started()
                        if asyncio.iscoroutine(notify_task):
                            task = asyncio.create_task(notify_task)
                            self._tasks.add(task)
                            task.add_done_callback(self._tasks.discard)
                    if not synthesized:
                        self._playback_position += frame.duration
                    self._audio_playing = True
                    _audio_ev = getattr(self, "_first_audio_pushed", None)
                    if _audio_ev is not None:
                        _audio_ev.set()
                continue

            await self._av_sync.push(frame)

    async def _forward_audio(self, frame: rtc.AudioFrame) -> None:
        """Pushes one audio frame, holding `PRESENTATION_AUDIO_HOLD_MS` back.

        With the hold at zero the frame pushes unchanged, as before. With
        a positive hold, incoming samples queue in a byte buffer and only
        the samples beyond the hold are pushed, so presented audio shifts
        that far later against its video; the held tail flushes at a
        normal segment end and drops at an interrupted end or a clear,
        like the held video frames.
        """
        hold_ms = PRESENTATION_AUDIO_HOLD_MS
        if hold_ms <= 0 or frame.sample_rate <= 0:
            await self._push_audio_frame(frame)
            return
        channels = frame.num_channels or 1
        buffer = self._held_audio_buffer()
        if buffer and (
            self._held_audio_rate != frame.sample_rate or self._held_audio_channels != channels
        ):
            await self._flush_held_audio()
            buffer = self._held_audio_buffer()
        self._held_audio_rate = frame.sample_rate
        self._held_audio_channels = channels
        buffer.extend(bytes(frame.data))
        frame_bytes = 2 * channels
        hold_frames = int(frame.sample_rate * hold_ms / 1000)
        emit_frames = len(buffer) // frame_bytes - hold_frames
        if emit_frames <= 0:
            return
        emit_bytes = emit_frames * frame_bytes
        chunk = bytes(buffer[:emit_bytes])
        del buffer[:emit_bytes]
        await self._push_audio_frame(
            rtc.AudioFrame(chunk, frame.sample_rate, channels, emit_frames)
        )

    async def _push_audio_frame(self, frame: rtc.AudioFrame) -> None:
        """Pushes one audio frame and accounts its playback position."""
        if not getattr(frame, "_lingospeak_silence", False) and not getattr(
            self, "_first_sound_logged", False
        ):
            # One ordinary line per answer: when the first sound was
            # handed to the synchronizer, the played-sound reference
            # the first-picture line below is measured against.
            self._first_sound_logged = True
            self._first_sound_t = time.monotonic()
            self._first_sound_seg = getattr(self, "_first_sound_seg", -1) + 1
            log.info(
                "firstsoundplayed seg=%d t=%.3f",
                self._first_sound_seg,
                self._first_sound_t,
            )
        await self._av_sync.push(frame)
        _audio_ev = getattr(self, "_first_audio_pushed", None)
        if _audio_ev is not None:
            _audio_ev.set()
        # Synthesized silence paired with a repeat is presented on the
        # track but was never pushed by the sender, so it does not count
        # toward the playback position reported back. (With a positive
        # presentation hold, the chunk merge in `_forward_audio` presents
        # silence inside merged chunks; the hold is zero in supported
        # configurations, where frames reach here as yielded.)
        synthesized = bool(getattr(frame, "_lingospeak_silence", False))
        if not synthesized:
            # Keep the last ~100 ms of real pushed samples for the
            # faded tail at an interrupt cut (see `_cut_audio_queue`).
            _ch = frame.num_channels or 1
            _data = bytes(frame.data)
            _n = len(_data) // (2 * _ch)
            if _n > 0 and frame.sample_rate > 0:
                ring = getattr(self, "_recent_audio", None)
                if ring is None:
                    ring = deque()
                    self._recent_audio = ring
                    self._recent_audio_samples = 0
                ring.append((_data, frame.sample_rate, _ch, _n))
                self._recent_audio_samples = (
                    getattr(self, "_recent_audio_samples", 0) + _n
                )
                _keep = frame.sample_rate // 10
                while self._recent_audio_samples > _keep and len(ring) > 1:
                    _old = ring.popleft()
                    self._recent_audio_samples -= _old[3]
        if not synthesized and self._playback_position == 0.0 and frame.duration > 0.0:
            notify_task = self._audio_recv.notify_playback_started()
            if asyncio.iscoroutine(notify_task):
                task = asyncio.create_task(notify_task)
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        if not synthesized:
            self._playback_position += frame.duration
        if not self._publish_audio:
            self._audio_playing = True

    def _held_audio_buffer(self) -> bytearray:
        buffer = getattr(self, "_held_audio", None)
        if buffer is None:
            buffer = bytearray()
            self._held_audio = buffer
            self._held_audio_rate = 0
            self._held_audio_channels = 0
        return buffer

    async def _flush_held_audio(self) -> None:
        """Pushes every held audio sample to the synchronizer, in order."""
        buffer = getattr(self, "_held_audio", None)
        if not buffer:
            return
        rate = getattr(self, "_held_audio_rate", 0)
        channels = getattr(self, "_held_audio_channels", 0) or 1
        frame_bytes = 2 * channels
        frames = len(buffer) // frame_bytes
        chunk = bytes(buffer[: frames * frame_bytes])
        buffer.clear()
        self._held_audio_rate = 0
        self._held_audio_channels = 0
        if frames and rate > 0:
            await self._push_audio_frame(rtc.AudioFrame(chunk, rate, channels, frames))

    @staticmethod
    def _queued_seconds(src) -> float | None:
        """Queued playback seconds from the source, or None if unknown.

        `queued_duration` is a property (float seconds) in the pinned
        binding, not a method; tolerate either shape across versions.
        """
        qd = getattr(src, "queued_duration", None)
        if qd is None:
            return None
        try:
            value: Any = qd() if callable(qd) else qd
        except Exception:
            return None
        try:
            return float(value.total_seconds())  # timedelta-shaped
        except Exception:
            pass
        try:
            return float(value)
        except Exception:
            return None

    def _cut_audio_queue(self) -> None:
        """Cuts queued sound at the handed-over frontier, softly.

        Clearing the source queue alone ends the heard stream at a
        hard sample step (mid-word amplitude to silence). Instead,
        after clearing, capture a short faded tail from the ring of
        recently pushed samples, aligned to the played position
        (frontier minus what was queued): the last ~50 ms of sound
        ramps to silence. Logs the cut measure for the proof.
        """
        src = getattr(self, "_audio_source", None)
        clear = getattr(src, "clear_queue", None)
        if not callable(clear):
            return
        queued = self._queued_seconds(src) or 0.0
        clear()
        tail_len = 0
        try:
            ring = getattr(self, "_recent_audio", None)
            if ring:
                _data, rate, channels, _n = ring[-1]
                total = getattr(self, "_recent_audio_samples", 0)
                start = total - int(queued * rate)
                fade = min(int(rate * 0.05), total - max(0, start))
                if fade > 0 and start >= 0:
                    flat = array("h")
                    for chunk_data, _r, _c, _cn in ring:
                        flat.frombytes(chunk_data)
                    seg = flat[start * channels : (start + fade) * channels]
                    if len(seg) == fade * channels:
                        import math

                        for i in range(fade):
                            gain = 0.5 * (
                                1.0 + math.cos(math.pi * i / max(1, fade - 1))
                            )
                            for c in range(channels):
                                idx = i * channels + c
                                seg[idx] = int(seg[idx] * gain)
                        capture = getattr(src, "capture_frame", None)
                        if callable(capture):
                            capture(
                                rtc.AudioFrame(
                                    seg.tobytes(), rate, channels, fade
                                )
                            )
                            tail_len = fade
        except Exception:
            tail_len = 0
        log.info(
            "audiocut t=%.3f frontier=%.3f queued_before=%s tail_samples=%d",
            time.monotonic(),
            self._playback_position,
            queued,
            tail_len,
        )

    def _drop_held_audio(self) -> None:
        """Drops held audio samples so stale speech never presents late."""
        buffer = getattr(self, "_held_audio", None)
        if buffer is not None:
            buffer.clear()
        self._held_audio_rate = 0
        self._held_audio_channels = 0

    async def _push_video_frame(self, frame) -> None:
        """Pushes one video frame to the synchronizer and notes it presented.

        The note is what an anchored interrupt names and what the closing
        drain repeats: the last frame the viewer could have seen, lagging
        the last yielded frame by the runner hold and synchronizer queue
        that a clear drops.
        """
        await self._av_sync.push(frame)
        if getattr(frame, "_lingospeak_slot", None) == 0:
            _t = time.monotonic()
            _delta = (_t - self._first_sound_t) * 1000 if hasattr(self, "_first_sound_t") else -1
            log.info(
                "firstpicturepushed seg=%d t=%.3f slot=0 delta_after_firstsound_ms=%.0f",
                getattr(self, "_first_sound_seg", -1),
                _t,
                _delta,
            )
            self._first_sound_logged = False
        _video_ev = getattr(self, "_first_video_pushed", None)
        if _video_ev is not None:
            _video_ev.set()
        note = getattr(self._video_gen, "note_presented_frame", None)
        if callable(note):
            note(frame)

    async def _flush_held_video(self, *, drop_idle: bool = False) -> None:
        """Pushes every held video frame to the synchronizer, in order.

        With `drop_idle`, held rest frames are dropped instead of
        pushed: at an interrupted end the closing pictures supersede
        rest, and a held idle frame flushed ahead of them would
        present rest first — the mouth snapping shut before the
        close. Held speech pictures still flush: they belong to sound
        already handed over.
        """
        while self._held_video_frames:
            frame = self._held_video_frames.popleft()
            if drop_idle and getattr(frame, "_lingospeak_idle", False):
                continue
            await self._push_video_frame(frame)
            self._debug_count("video_flushed")

    def _debug_count(self, key: str, delta: int = 1) -> None:
        """Counts forwarded frames for debug diagnostics; no-op when off."""
        if not self._debug_frames:
            return
        counts = getattr(self, "_debug_forward_counts", None)
        if counts is None:
            counts = self._debug_forward_counts = {
                "video_received": 0,
                "video_pushed": 0,
                "video_flushed": 0,
            }
        counts[key] = counts.get(key, 0) + delta

    def _on_clear_buffer(self) -> None:
        """Marks the generator interrupted inline; held pictures stay.

        The framework step is inlined here with the generator clear
        synchronous, instead of delegating to
        `AvatarRunner._on_clear_buffer`, which defers the generator
        clear to a task. Deferral races the generator loop: on a
        loaded host the loop can process the segment's queued normal
        end before the deferred task marks the segment interrupted,
        so the reply ends as a normal end (no closing drain), an idle
        rest frame presents, and only then do the closing pictures
        drawn after the engine interrupt present — the mouth snaps
        shut through rest instead of closing. Marking synchronously
        at callback entry makes the interruption atomic with respect
        to the generator loop, as the generator's own clear requires.
        The notify step replicates the pinned framework's
        `_handle_clear_buffer` (see the class docstring pin note): it
        runs synchronously here except for awaiting coroutine results,
        which are tracked as tasks like elsewhere in this runner.
        """
        # Held speech pictures are kept: they were drawn for sound
        # already handed over, and the first signal must not throw
        # them away ahead of that sound. They flush at the interrupted
        # segment end, before the closing pictures. The synchronizer
        # queues likewise stay: clearing them would cut the pictures
        # while their sound plays on.
        _src = getattr(self, "_audio_source", None)
        _queued = self._queued_seconds(_src)
        log.info(
            "audiocut-signal t=%.3f frontier=%.3f queued=%s",
            time.monotonic(),
            self._playback_position,
            _queued,
        )
        self._drop_held_audio()
        audio_playing = self._audio_playing
        self._audio_playing = False
        try:
            clear_result = self._video_gen.clear_buffer()
            if asyncio.iscoroutine(clear_result):
                task = asyncio.create_task(clear_result)
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            if audio_playing:
                notify_result = self._audio_recv.notify_playback_finished(
                    playback_position=self._playback_position,
                    interrupted=True,
                )
                self._playback_position = 0.0
                if asyncio.iscoroutine(notify_result):
                    task = asyncio.create_task(notify_result)
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
        except Exception:
            log.exception("clear_buffer handling failed")

    async def start(self) -> None:
        """Framework start, with track publication begun eagerly.

        This repeats the pinned framework `start` (livekit-agents 1.9.6,
        see the class docstring) with one change: `_publish_track` runs
        as a background task from the start instead of being awaited at
        the first yielded frame (`_lazy_publish`) or serially before the
        read/forward tasks (`_lazy_publish=False`). Publication overlaps
        the generator warm-up, so the sender's wait for the remote video
        track unblocks as early as the room allows; the forward loop's
        lazy publish call stays as the retry/fallback and is a no-op
        once the eager publish lands (`_publish_track` rechecks under
        the lock).
        """
        await self._audio_recv.start()
        self._audio_recv.on("clear_buffer", self._on_clear_buffer)
        self._room.on("connection_state_changed", self._on_connection_state_changed)
        if self._room.isconnected():
            self._room_connected_fut.set_result(None)
        if self._video_publication is None and getattr(self, "_publish_task", None) is None:
            publish_task = asyncio.ensure_future(self._publish_track())
            self._publish_task = publish_task
            self._tasks.add(publish_task)
            publish_task.add_done_callback(self._publish_task_done)
        self._read_audio_atask = asyncio.create_task(self._read_audio())
        self._forward_video_atask = asyncio.create_task(self._forward_video())

    def _publish_task_done(self, task: asyncio.Task) -> None:
        """Clears the eager publish task, logging (not raising) failure.

        The forward loop's lazy publish retries a failed eager publish,
        so the task only reports here; retrieving the exception also
        keeps the loop from warning about an unretrieved failure.
        """
        if getattr(self, "_publish_task", None) is task:
            self._publish_task = None
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.warning("lingospeak eager track publish failed: %s", task.exception())

    async def _publish_track(self) -> None:
        async with self._lock:
            if self._video_publication is not None:
                return
            await self._room_connected_fut
            if self._publish_audio:
                audio_track = rtc.LocalAudioTrack.create_audio_track(
                    "avatar_audio", self._audio_source
                )
                audio_options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
                self._audio_publication = await self._room.local_participant.publish_track(
                    audio_track, audio_options
                )
                await self._audio_publication.wait_for_subscription()

            video_track = rtc.LocalVideoTrack.create_video_track("avatar_video", self._video_source)
            codec = rtc.VideoCodec.H264 if self._codec_name == "h264" else rtc.VideoCodec.VP8
            encoding = _video_encoding_from_env(self._options.video_fps)
            degradation_preference = _video_degradation_preference_from_env()
            video_options = rtc.TrackPublishOptions(
                source=rtc.TrackSource.SOURCE_CAMERA,
                simulcast=False,
                video_codec=codec,
                video_encoding=encoding,
                degradation_preference=cast(
                    "_DegradationPreference.ValueType", degradation_preference
                ),
            )
            log.info(
                "avatar video encoding max_bitrate=%s max_framerate=%s degradation_preference=%s",
                encoding.max_bitrate,
                encoding.max_framerate,
                degradation_preference.name,
            )
            self._video_publication = await self._room.local_participant.publish_track(
                video_track, video_options
            )


def _require_bound_sender(config: LingospeakAvatarConfig) -> None:
    """Fails when no sender identity is bound. The receiver must never fall
    back to whichever agent participant happens to join first."""
    if not config.sender_identity:
        raise ValueError(
            "sender_identity is not bound: refusing to start with an unbound "
            "sender filter. Set LingospeakAvatarConfig.sender_identity to the "
            "one participant identity whose audio the avatar accepts (the "
            "claim-bound sender in hosted mode, the agent identity standalone)"
        )


def _bind_agents_sender(
    config: LingospeakAvatarConfig, calling_identity: str
) -> LingospeakAvatarConfig:
    """Binds Agents-mode audio to the `start()`-calling agent identity."""
    if config.sender_identity:
        if config.sender_identity != calling_identity:
            raise ValueError(
                "sender_identity does not match the start()-calling agent "
                f"identity ({calling_identity!r}): in Agents mode the avatar "
                "accepts audio only from the calling agent"
            )
        return config
    return replace(config, sender_identity=calling_identity)


def _forward_playback_events(generator: LingospeakVideoGenerator, target) -> None:
    """Re-emits generator playback events on a session or worker emitter."""
    generator.on("playback_started", lambda ev: target.emit("playback_started", ev))
    generator.on("playback_finished", lambda ev: target.emit("playback_finished", ev))
    generator.on("playback_scheduled", lambda ev: target.emit("playback_scheduled", ev))


def _is_caller_participant(
    participant, *, local_identity: str | None, sender_identity: str | None
) -> bool:
    """Whether a room participant is a caller, not the agent or this worker.

    The participant kind decides when present (a caller joins as a
    standard participant; the agent and any egress join with other
    kinds). Without a kind, identity decides: anyone who is neither
    the local worker nor the bound sender (the agent) is a caller.
    """
    identity = getattr(participant, "identity", None)
    if not identity or identity == local_identity:
        return False
    kind = getattr(participant, "kind", None)
    standard = getattr(rtc.ParticipantKind, "PARTICIPANT_KIND_STANDARD", None)
    if kind is not None and standard is not None:
        return kind == standard
    return identity != sender_identity


def _wire_caller_presence(
    room: rtc.Room, config: LingospeakAvatarConfig, metering: MeteringSession | None
) -> list:
    """Tracks caller presence on `room` into hosted metering.

    Seeds presence from the room's current remote participants, then
    follows participant connect/disconnect events: speech counting
    continues while any caller participant remains, and the metering
    grace/gone clocks run from the last caller leaving. Agent and
    worker participants never count as callers. A no-op returning no
    handlers when metering is off. Returns `(room, event, callback)`
    triples for `_unwire_caller_presence`.
    """
    if metering is None or not metering.enabled:
        return []
    local_identity = getattr(getattr(room, "local_participant", None), "identity", None)
    caller_identities: set[str] = set()

    def _note(participant, *, joining: bool) -> None:
        identity = getattr(participant, "identity", None)
        if not identity:
            return
        if joining:
            caller_identities.add(identity)
            metering.set_caller_connected(True)
        else:
            caller_identities.discard(identity)
            if not caller_identities:
                metering.set_caller_connected(False)

    def _on_participant_connected(participant) -> None:
        if _is_caller_participant(
            participant,
            local_identity=local_identity,
            sender_identity=config.sender_identity,
        ):
            _note(participant, joining=True)

    def _on_participant_disconnected(participant) -> None:
        if _is_caller_participant(
            participant,
            local_identity=local_identity,
            sender_identity=config.sender_identity,
        ):
            _note(participant, joining=False)

    remote_participants = getattr(room, "remote_participants", None)
    remotes = list(remote_participants.values()) if isinstance(remote_participants, Mapping) else []
    for participant in remotes:
        if _is_caller_participant(
            participant,
            local_identity=local_identity,
            sender_identity=config.sender_identity,
        ):
            caller_identities.add(participant.identity)
    if remotes:
        metering.set_caller_connected(bool(caller_identities))
    room.on("participant_connected", _on_participant_connected)
    room.on("participant_disconnected", _on_participant_disconnected)
    return [
        (room, "participant_connected", _on_participant_connected),
        (room, "participant_disconnected", _on_participant_disconnected),
    ]


def _unwire_caller_presence(handlers: list) -> None:
    """Removes handlers registered by `_wire_caller_presence`."""
    for room, event, callback in handlers:
        off = getattr(room, "off", None)
        if not callable(off):
            continue
        try:
            off(event, callback)
        except Exception:
            pass


def _register_set_state_rpc(
    room: rtc.Room, config: LingospeakAvatarConfig, generator: LingospeakVideoGenerator
) -> None:
    """Registers `lingospeak.set_state` for the bound sender only.

    The payload is the plain state name. Non-bound callers and payloads
    that are not one of `idle`, `listening`, `thinking` are rejected.
    """

    def _handler(data) -> str:
        if getattr(data, "caller_identity", None) != config.sender_identity:
            return "reject"
        if generator._closed:
            return "reject"
        state = (getattr(data, "payload", "") or "").strip()
        if state not in _AVATAR_STATE_CODES:
            return "reject"
        generator.set_state(state)  # type: ignore[arg-type]
        return "ok"

    room.local_participant.register_rpc_method(RPC_SET_STATE, _handler)


def _exact_playback_position(value: float) -> float:
    """The exact wire value for a playback position, in seconds.

    Sender-side float sums of per-frame durations carry summation error
    in the last digits; rounding to microseconds (far below one audio
    frame, far above the summation error) sends the exact total the
    receiver compares against its own pushed duration. Non-finite or
    negative values clamp to 0.0 so the wire value is always usable.
    """
    try:
        position = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(position) or position < 0.0:
        return 0.0
    return round(position, 6)


class _PlaybackScheduleSender:
    """Sends generator `playback_scheduled` events to the bound sender.

    One drain task sends queued items in enqueue order, addressed only
    to `config.sender_identity`: one `lingospeak.playback_scheduled`
    RPC per queued speech frame and each `lk.playback_finished`
    notification routed here by the receiver. Sends therefore stay in
    generator order, so a segment's finished notification can neither
    overtake its queued schedules nor seal a following segment whose
    schedules were queued after it. The schedule queue within the
    drain is bounded: when 64 schedule frames are queued, the oldest
    queued schedule frame is dropped with a debug log so a stalled RPC
    cannot grow memory without bound; finished notifications are never
    dropped to make room. Each send carries an explicit
    `response_timeout`. A failed or rejected schedule RPC is logged at
    debug naming the dropped frame and never raised into the generator
    iterator. A failed finished RPC retries up to three attempts, as
    the framework receiver send task does, then drops with a debug log.
    There is no schedule retry: the next frame's absolute `play_at_ms`
    re-syncs the customer's sink. `close()` unregisters the generator
    listener and cancels the drain task; the generator's `aclose`
    calls it, which covers runner and session teardown.
    """

    def __init__(
        self,
        room: rtc.Room,
        config: LingospeakAvatarConfig,
        generator: LingospeakVideoGenerator,
    ) -> None:
        self._room = room
        self._config = config
        self._queue: deque = deque()
        self._queued_schedules = 0
        self._queue_event: asyncio.Event | None = None
        self._task: asyncio.Task | None = None
        self._closed = False
        self._generator = generator
        generator.on("playback_scheduled", self._enqueue)

    def _ensure_task(self) -> asyncio.Event | None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        queue_event = self._queue_event
        if queue_event is None:
            queue_event = self._queue_event = asyncio.Event()
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._drain())
            self._task.add_done_callback(_log_play_at_future_error)
        return queue_event

    def _enqueue(self, event: PlaybackScheduledEvent) -> None:
        if self._closed:
            return
        queue_event = self._ensure_task()
        if queue_event is None:
            log.debug(
                "lingospeak playback_scheduled segment_seq=%s frame_index=%s "
                "dropped: no running loop",
                event.segment_seq,
                event.frame_index,
            )
            return
        if self._queued_schedules >= _SCHEDULE_QUEUE_SIZE:
            dropped = self._drop_oldest_schedule()
            if dropped is None:
                log.debug(
                    "lingospeak playback_scheduled segment_seq=%s "
                    "frame_index=%s dropped: queue full",
                    event.segment_seq,
                    event.frame_index,
                )
                return
            log.debug(
                "lingospeak playback_scheduled queue full: dropped segment_seq=%s frame_index=%s",
                dropped.segment_seq,
                dropped.frame_index,
            )
        self._queue.append(event)
        self._queued_schedules += 1
        queue_event.set()

    def _drop_oldest_schedule(self) -> PlaybackScheduledEvent | None:
        for index, item in enumerate(self._queue):
            if isinstance(item, PlaybackScheduledEvent):
                del self._queue[index]
                self._queued_schedules -= 1
                return item
        return None

    def enqueue_playback_finished(self, playback_position: float, interrupted: bool) -> bool:
        """Queues a finished notification behind every earlier item."""
        if self._closed:
            return False
        queue_event = self._ensure_task()
        if queue_event is None:
            return False
        self._queue.append((playback_position, interrupted))
        queue_event.set()
        return True

    async def _drain(self) -> None:
        queue_event = self._queue_event
        assert queue_event is not None
        while True:
            while not self._queue:
                queue_event.clear()
                if not self._queue:
                    await queue_event.wait()
            item = self._queue.popleft()
            if isinstance(item, PlaybackScheduledEvent):
                self._queued_schedules -= 1
                await self._send_schedule(item)
            else:
                playback_position, interrupted = item
                await self._send_finished(playback_position, interrupted)

    async def _send_schedule(self, event: PlaybackScheduledEvent) -> None:
        payload = json.dumps(
            {
                "segment_seq": event.segment_seq,
                "frame_index": event.frame_index,
                "play_at_ms": event.play_at_ms,
                "sample_rate": event.sample_rate,
                "samples_per_frame": event.samples_per_frame,
            }
        )
        try:
            destination_identity = self._config.sender_identity
            assert destination_identity is not None
            result = await self._room.local_participant.perform_rpc(
                destination_identity=destination_identity,
                method=RPC_PLAYBACK_SCHEDULED,
                payload=payload,
                response_timeout=_SCHEDULE_RESPONSE_TIMEOUT,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug(
                "lingospeak playback_scheduled segment_seq=%s frame_index=%s to %s dropped: %s",
                event.segment_seq,
                event.frame_index,
                self._config.sender_identity,
                exc,
            )
            return
        if result != "ok":
            log.debug(
                "lingospeak playback_scheduled segment_seq=%s frame_index=%s to %s rejected",
                event.segment_seq,
                event.frame_index,
                self._config.sender_identity,
            )

    async def _send_finished(self, playback_position: float, interrupted: bool) -> None:
        payload = json.dumps(
            {
                "playback_position": _exact_playback_position(playback_position),
                "interrupted": bool(interrupted),
            }
        )
        for attempt in range(3):
            try:
                destination_identity = self._config.sender_identity
                assert destination_identity is not None
                result = await self._room.local_participant.perform_rpc(
                    destination_identity=destination_identity,
                    method=RPC_PLAYBACK_FINISHED,
                    payload=payload,
                    response_timeout=_SCHEDULE_RESPONSE_TIMEOUT,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if attempt == 2:
                    log.debug(
                        "lingospeak playback_finished to %s dropped: %s",
                        self._config.sender_identity,
                        exc,
                    )
                    return
                log.debug(
                    "lingospeak playback_finished to %s retrying after attempt %s failed: %s",
                    self._config.sender_identity,
                    attempt + 1,
                    exc,
                )
                await asyncio.sleep(0.1)
                continue
            if result != "ok":
                log.debug(
                    "lingospeak playback_finished to %s rejected",
                    self._config.sender_identity,
                )
            return

    def close(self) -> None:
        self._closed = True
        generator, self._generator = self._generator, None
        if generator is not None:
            try:
                generator.off("playback_scheduled", self._enqueue)
            except Exception:
                pass
        self._queue.clear()
        self._queued_schedules = 0
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()


def _register_playback_schedule_rpc(
    room: rtc.Room,
    config: LingospeakAvatarConfig,
    generator: LingospeakVideoGenerator,
    receiver=None,
) -> None:
    """Registers the bounded schedule drain for the bound sender only.

    The sender is stashed on the generator so its `aclose` unregisters
    the listener and cancels the drain task on teardown. It is also
    wired onto the receiver so finished notifications join the same
    ordered drain instead of the framework send channel.
    """
    sender = _PlaybackScheduleSender(room, config, generator)
    generator._schedule_sender = sender
    if receiver is not None:
        receiver._playback_schedule_sender = sender


def _valid_stream_attributes(reader) -> tuple[int, int] | None:
    """Parses and bounds a wire stream's sample_rate/num_channels attributes.

    Returns None for a stream that must be dropped: missing or
    unparseable attributes, a rate outside 1000..384000 Hz, or a channel
    count outside 1..2.
    """
    attrs = getattr(getattr(reader, "info", None), "attributes", None) or {}
    try:
        sample_rate = int(attrs["sample_rate"])
        num_channels = int(attrs["num_channels"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (1000 <= sample_rate <= 384000 and 1 <= num_channels <= 2):
        return None
    return sample_rate, num_channels


class _BoundedDataStreamAudioReceiver(DataStreamAudioReceiver):
    """The framework receiver with bounded stream-attribute handling.

    Mirrors the pinned livekit-agents 1.9.2 `_recv_task`, except that a
    stream with missing or out-of-range attributes is dropped with an
    interrupted segment end instead of raising, which would permanently
    kill the receiver. Only the bound sender's streams reach attribute
    parsing (the handler filters by participant first upstream). A
    stream that neither closes nor is superseded by a newer stream ends
    after `DATASTREAM_IDLE_TIMEOUT_SECONDS` without a chunk, so a reply
    that ends without a close still ends its segment in bounded time.

    When a playback schedule sender is wired onto this receiver, a
    finished notification joins that sender's ordered drain behind
    every schedule queued before it; otherwise the framework send
    channel carries it as in 1.9.2.
    """

    _playback_schedule_sender = None

    def notify_playback_finished(self, playback_position: float, interrupted: bool) -> None:
        # Exact wire values on both send paths (the ordered schedule
        # drain and the framework fallback channel).
        playback_position = _exact_playback_position(playback_position)
        interrupted = bool(interrupted)
        sender = self._playback_schedule_sender
        if sender is not None and sender.enqueue_playback_finished(playback_position, interrupted):
            return
        super().notify_playback_finished(
            playback_position=playback_position, interrupted=interrupted
        )

    @utils.log_exceptions(logger=log)
    async def _recv_task(self) -> None:
        while not self._data_ch.closed:
            await self._stream_reader_changed.wait()

            while self._stream_readers:
                self._current_reader = self._stream_readers.pop(0)
                self._current_reader_superseded.clear()

                parsed = _valid_stream_attributes(self._current_reader)
                if parsed is None:
                    log.warning(
                        "lingospeak dropping byte stream with invalid attributes: %s",
                        getattr(
                            getattr(self._current_reader, "info", None),
                            "attributes",
                            None,
                        ),
                    )
                    self._current_reader = None
                    self._current_reader_cleared = False
                    self._data_ch.send_nowait(AudioSegmentEnd(interrupted=True))
                    continue

                sample_rate, num_channels = parsed
                bstream = utils.audio.AudioByteStream(
                    sample_rate=sample_rate,
                    num_channels=num_channels,
                    samples_per_channel=int(math.ceil(sample_rate * self._frame_size_ms / 1000)),
                )

                try:
                    async for data in self._iter_reader(self._current_reader):
                        if self._current_reader_cleared:
                            while not self._data_ch.empty():
                                self._data_ch.recv_nowait()
                            bstream.clear()
                            break

                        for frame in bstream.push(data):
                            self._data_ch.send_nowait(frame)

                    if not self._current_reader_cleared:
                        for frame in bstream.flush():
                            self._data_ch.send_nowait(frame)

                    interrupted = self._current_reader_cleared
                    self._current_reader = None
                    self._current_reader_cleared = False
                    self._data_ch.send_nowait(AudioSegmentEnd(interrupted=interrupted))

                except utils.aio.ChanClosed:
                    if self._closing:
                        return
                    raise

            self._stream_reader_changed.clear()

    async def _iter_reader(self, reader) -> AsyncIterator[bytes]:
        superseded = asyncio.ensure_future(self._current_reader_superseded.wait())
        try:
            while True:
                next_chunk = asyncio.ensure_future(reader.__anext__())
                try:
                    done, _ = await asyncio.wait(
                        {next_chunk, superseded},
                        timeout=DATASTREAM_IDLE_TIMEOUT_SECONDS,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                except asyncio.CancelledError:
                    next_chunk.cancel()
                    raise

                if next_chunk in done:
                    try:
                        yield next_chunk.result()
                    except StopAsyncIteration:
                        return
                    continue

                next_chunk.cancel()
                if self._current_reader_cleared:
                    return
                reason = (
                    "superseded by a newer stream"
                    if superseded in done
                    else f"idle for {DATASTREAM_IDLE_TIMEOUT_SECONDS:g}s"
                )
                log.warning(
                    "lingospeak audio stream ended before its trailer arrived: %s (%s)",
                    getattr(getattr(reader, "info", None), "stream_id", None),
                    reason,
                )
                return
        finally:
            superseded.cancel()


def _make_runner(
    room: rtc.Room,
    config: LingospeakAvatarConfig,
    *,
    engine: Engine | None = None,
    generator: LingospeakVideoGenerator | None = None,
    on_engine_fatal=None,
    schedule_rpc: bool = True,
    metering: MeteringSession | None = None,
) -> tuple[AvatarRunner, DataStreamAudioReceiver, LingospeakVideoGenerator]:
    """Assembles the receiver, generator, RPC registrations, and runner.

    A pre-created `generator` (built off-loop while the room connected)
    is used as-is and `engine` is ignored; otherwise the generator is
    created here from `engine`, with `metering` when given."""
    _validate_lead_ms(config.play_at_lead_ms)
    _validate_publish_audio(config)
    _require_bound_sender(config)
    # 40 ms receiver frames feed the engine's 40 ms chunks directly;
    # the framework default (100 ms) holds the first audio back by the
    # remainder of its first chunk. The generator re-buffers to the
    # same 40 ms engine chunks either way, so the engine sees an
    # identical sample sequence; only first-audio availability moves.
    receiver = _BoundedDataStreamAudioReceiver(
        room, sender_identity=config.sender_identity, frame_size_ms=40
    )
    if generator is None:
        session: dict[str, Any] = {} if metering is None else {"metering": metering}
        generator = LingospeakVideoGenerator(
            config, engine=engine, on_engine_fatal=on_engine_fatal, **session
        )
    _register_set_state_rpc(room, config, generator)
    if (
        schedule_rpc
        and not config.publish_audio
        and config.sender_identity != getattr(room.local_participant, "identity", None)
    ):
        _register_playback_schedule_rpc(room, config, generator, receiver)
    runner = _CodecAvatarRunner(
        room,
        audio_recv=receiver,
        video_gen=generator,
        options=config.avatar_options(),
        codec=config.codec,
        publish_audio=config.publish_audio,
    )
    return runner, receiver, generator


class _ValidatedDataStreamAudioOutput(DataStreamAudioOutput):
    """The framework sender output with repaired playback RPC payloads.

    The avatar identity is checked upstream; this subclass also checks
    the caller. A finished signal from the bound avatar always finishes
    the segment: rejecting it for a bad payload (a position beyond the
    pushed duration, a non-finite or negative position, a non-boolean
    flag, malformed JSON) would strand the segment pending forever and
    wedge the agent, so payload damage is repaired instead (position
    clamped to the pushed duration, defaults on unusable values) and
    logged. Only a caller that is not the bound avatar is rejected.

    It also receives `lingospeak.playback_scheduled` schedule RPCs in
    customer playback mode. Registration is keyed by (room,
    destination identity) with one dispatcher RPC method per room, so
    one output per room and destination identity receives schedules
    and the latest registration for that pair wins; two rooms sharing
    an avatar identity route independently. Within one room, a second
    output for the same avatar identity replaces the first. Entries
    are pruned when the last handler for a room goes away (session
    clear) and on room disconnect, so the registries do not hold room
    objects for the process lifetime. Accepted
    schedules advance ordering state before `on_play_at` runs, so a
    raising callback is logged at warning and the stream is not
    wedged. An interrupted `playback_finished` seals its segment: a
    schedule for that segment arriving afterwards (a frame yielded
    across the interrupt) is rejected, so nothing from it plays after
    the stop. On the worker, finished notifications join the same
    ordered drain as schedules, so schedules emitted before a segment
    end arrive before its finished notification and cannot be sealed
    out by it, and schedules emitted after it are never sealed by it.
    """

    _playback_scheduled_handlers: dict[
        tuple[rtc.Room, str], Callable[[rtc.RpcInvocationData], str]
    ] = {}
    _playback_scheduled_dispatchers: dict[rtc.Room, Callable[[rtc.RpcInvocationData], str]] = {}
    _schedule_room_disconnect_handler: Callable[[rtc.ConnectionState], None] | None

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.on_play_at: Callable[[PlaybackScheduledEvent], None] | None = None
        self._last_schedule_segment_seq: int | None = None
        self._last_schedule_frame_index: int | None = None
        self._last_schedule_play_at_ms: int | None = None
        self._sealed_schedule_segment_seq: int | None = None
        self._schedule_cleared = False

        def _on_room_connected(fut) -> None:
            if self._schedule_cleared:
                return
            if fut.cancelled() or fut.exception() is not None:
                return
            type(self)._register_playback_scheduled_rpc(
                self._room,
                caller_identity=self._destination_identity,
                handler=self._handle_playback_scheduled,
            )

        if self._room_connected_fut.done():
            _on_room_connected(self._room_connected_fut)
        else:
            self._room_connected_fut.add_done_callback(_on_room_connected)

        def _on_connection_state_changed(state) -> None:
            if state != rtc.ConnectionState.CONN_DISCONNECTED:
                return
            type(self)._prune_playback_scheduled_room(
                self._room,
                caller_identity=self._destination_identity,
                handler=self._handle_playback_scheduled,
                unregister=True,
            )
            self._schedule_room_disconnect_handler = None
            off = getattr(self._room, "off", None)
            if callable(off):
                off("connection_state_changed", _on_connection_state_changed)

        self._schedule_room_disconnect_handler = _on_connection_state_changed
        self._room.on("connection_state_changed", _on_connection_state_changed)

    def _handle_playback_finished(self, data) -> str:
        if data.caller_identity != self._destination_identity:
            log.warning(
                "playback finished event received from unexpected participant: %s",
                getattr(data, "caller_identity", None),
            )
            return "reject"
        position = self._pushed_duration
        interrupted = True
        repaired = False
        try:
            payload = json.loads(data.payload)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            raw_position = payload.get("playback_position")
            if (
                isinstance(raw_position, (int, float))
                and not isinstance(raw_position, bool)
                and math.isfinite(raw_position)
            ):
                position = min(max(float(raw_position), 0.0), self._pushed_duration)
                # A position within summation tolerance of the pushed
                # bound is the exact total both sides computed (see
                # _PLAYBACK_POSITION_TOLERANCE_S), so clamping it is not
                # a repair. Larger deviations still are.
                if (
                    position != float(raw_position)
                    and abs(float(raw_position) - position) > _PLAYBACK_POSITION_TOLERANCE_S
                ):
                    repaired = True
            else:
                repaired = True
            raw_interrupted = payload.get("interrupted")
            if type(raw_interrupted) is bool:
                interrupted = raw_interrupted
            else:
                repaired = True
                if raw_interrupted is not None:
                    interrupted = bool(raw_interrupted)
        else:
            repaired = True
        if repaired:
            log.warning(
                "playback finished payload repaired for bound avatar: "
                "position=%s interrupted=%s pushed_duration=%s",
                position,
                interrupted,
                self._pushed_duration,
            )
        if interrupted and self._last_schedule_segment_seq is not None:
            self._sealed_schedule_segment_seq = self._last_schedule_segment_seq
        self.on_playback_finished(
            playback_position=position,
            interrupted=interrupted,
        )
        return "ok"

    def _handle_playback_started(self, data) -> str:
        if data.caller_identity != self._destination_identity:
            log.warning(
                "playback started event received from unexpected participant: %s",
                getattr(data, "caller_identity", None),
            )
            return "reject"
        self.on_playback_started(created_at=time.time())
        return "ok"

    def _handle_playback_scheduled(self, data) -> str:
        if self._schedule_cleared:
            return "reject"
        if getattr(data, "caller_identity", None) != self._destination_identity:
            log.warning(
                "playback scheduled event received from unexpected participant: %s",
                getattr(data, "caller_identity", None),
            )
            return "reject"
        payload = getattr(data, "payload", None)
        if isinstance(payload, str):
            if len(payload) > _SCHEDULE_PAYLOAD_LIMIT:
                return "reject"
            try:
                size = len(payload.encode("utf-8"))
            except UnicodeEncodeError:
                return "reject"
        elif isinstance(payload, bytes):
            size = len(payload)
        else:
            return "reject"
        if size > _SCHEDULE_PAYLOAD_LIMIT:
            return "reject"
        try:
            decoded = json.loads(payload)
        except (TypeError, ValueError):
            return "reject"
        if not isinstance(decoded, dict):
            return "reject"
        if set(decoded) != {
            "segment_seq",
            "frame_index",
            "play_at_ms",
            "sample_rate",
            "samples_per_frame",
        }:
            return "reject"
        fields = {}
        for name in (
            "segment_seq",
            "frame_index",
            "play_at_ms",
            "sample_rate",
            "samples_per_frame",
        ):
            value = decoded.get(name)
            if type(value) is not int:
                return "reject"
            fields[name] = value
        segment_seq = fields["segment_seq"]
        frame_index = fields["frame_index"]
        play_at_ms = fields["play_at_ms"]
        sample_rate = fields["sample_rate"]
        samples_per_frame = fields["samples_per_frame"]
        if (
            segment_seq < 0
            or segment_seq >= 2**63
            or frame_index < 0
            or frame_index >= 2**63
            or play_at_ms < 0
            or play_at_ms >= 2**53
            or not 1000 <= sample_rate <= 384000
            or not 1 <= samples_per_frame <= sample_rate
        ):
            return "reject"
        if (
            self._sealed_schedule_segment_seq is not None
            and segment_seq <= self._sealed_schedule_segment_seq
        ):
            return "reject"
        last_segment_seq = self._last_schedule_segment_seq
        if last_segment_seq is not None:
            if segment_seq < last_segment_seq:
                return "reject"
            if (
                segment_seq == last_segment_seq
                and self._last_schedule_frame_index is not None
                and frame_index <= self._last_schedule_frame_index
            ):
                return "reject"
            if (
                self._last_schedule_play_at_ms is not None
                and play_at_ms < self._last_schedule_play_at_ms
            ):
                return "reject"
        self._last_schedule_segment_seq = segment_seq
        self._last_schedule_frame_index = frame_index
        self._last_schedule_play_at_ms = play_at_ms
        self._sealed_schedule_segment_seq = None
        event = PlaybackScheduledEvent(
            play_at_ms=play_at_ms,
            segment_seq=segment_seq,
            frame_index=frame_index,
            sample_rate=sample_rate,
            samples_per_frame=samples_per_frame,
        )
        if self.on_play_at is not None:
            try:
                self.on_play_at(event)
            except asyncio.CancelledError as exc:
                log.warning(
                    "playback scheduled callback cancelled for segment_seq=%s frame_index=%s: %s",
                    segment_seq,
                    frame_index,
                    exc,
                )
            except Exception as exc:
                log.warning(
                    "playback scheduled callback failed for segment_seq=%s frame_index=%s: %s",
                    segment_seq,
                    frame_index,
                    exc,
                )
        return "ok"

    @classmethod
    def _prune_playback_scheduled_room(
        cls,
        room,
        *,
        caller_identity=None,
        handler=None,
        unregister=False,
    ) -> None:
        if caller_identity is not None:
            key = (room, caller_identity)
            if handler is None or cls._playback_scheduled_handlers.get(key) == handler:
                cls._playback_scheduled_handlers.pop(key, None)
        if any(registered is room for registered, _identity in cls._playback_scheduled_handlers):
            return
        if cls._playback_scheduled_dispatchers.pop(room, None) is None:
            return
        if not unregister:
            return
        unregister_rpc = getattr(room.local_participant, "unregister_rpc_method", None)
        if callable(unregister_rpc):
            try:
                unregister_rpc(RPC_PLAYBACK_SCHEDULED)
            except Exception:
                pass

    @classmethod
    def _register_playback_scheduled_rpc(
        cls,
        room: rtc.Room,
        *,
        caller_identity: str,
        handler: Callable[[rtc.RpcInvocationData], str],
    ) -> None:
        cls._playback_scheduled_handlers[(room, caller_identity)] = handler

        rpc_handlers = getattr(room.local_participant, "_rpc_handlers", None)
        if rpc_handlers is None:
            rpc_handlers = getattr(room.local_participant, "rpc_handlers", {})
        dispatcher = cls._playback_scheduled_dispatchers.get(room)
        if dispatcher is not None and rpc_handlers.get(RPC_PLAYBACK_SCHEDULED) is dispatcher:
            return
        if dispatcher is None:

            def _new_dispatcher(data, _room=room):
                if routed := cls._playback_scheduled_handlers.get((_room, data.caller_identity)):
                    return routed(data)
                log.warning(
                    "playback scheduled event received from unexpected participant: %s",
                    getattr(data, "caller_identity", None),
                )
                return "reject"

            dispatcher = _new_dispatcher
            cls._playback_scheduled_dispatchers[room] = dispatcher
        room.local_participant.register_rpc_method(RPC_PLAYBACK_SCHEDULED, dispatcher)


class LingospeakAvatarSession(_BaseAvatarSession):
    """An in-process avatar session: the worker joining the agent's room as its own participant.

    Set this session as the `AgentSession` audio output with
    `create_audio_output(room)`, connect the agent's room, then
    `await start(agent_session, room=room)` and `await wait_for_join()`.
    Starting opens a second room connection for the
    avatar worker with the config's url/token (never minted here), receives the agent's
    TTS segments over the data stream on that connection, and publishes the avatar tracks
    from it. Call `aclose` (registered as a job shutdown callback when inside a job) to
    release the runner, the generator, the engine helper and the worker connection.
    """

    def __init__(self, config: LingospeakAvatarConfig | None = None, **config_kwargs: Any) -> None:
        """Takes a ready `LingospeakAvatarConfig`, or builds one from
        keyword arguments when `config` is omitted. Keyword arguments are
        ignored when `config` is given."""
        super().__init__()
        self._config = config if config is not None else LingospeakAvatarConfig(**config_kwargs)
        self._worker_room: rtc.Room | None = None
        self._runner: AvatarRunner | None = None
        self._generator: LingospeakVideoGenerator | None = None
        self._receiver: DataStreamAudioReceiver | None = None
        self._started = False
        self._user_state: str = "listening"
        self._agent_state: str = "initializing"
        self._agent_wired_handlers: list = []
        self._wired_agent_session = None
        self._sender_room: rtc.Room | None = None
        self._sender_desired_state: AvatarState = "idle"
        self._sender_sent_state: AvatarState = "idle"
        self._sender_task: asyncio.Task | None = None
        self._sender_outputs: set[_ValidatedDataStreamAudioOutput] = set()
        self._caller_presence_handlers: list = []

    @property
    def config(self) -> LingospeakAvatarConfig:
        """The session's current config (replaced with the sender-bound
        copy by `start`)."""
        return self._config

    @property
    def avatar_identity(self) -> str:
        """The identity senders address to this avatar (`config.identity`)."""
        return self._config.identity

    def set_state(self, state: AvatarState) -> None:
        """Sets the avatar state. See `LingospeakVideoGenerator.set_state`.

        In avatar-session mode this sets the started generator. In
        datastream sender mode (`attach_to_agent_session` called) it sends
        the state to the standalone worker by the `lingospeak.set_state`
        RPC, deduplicated against the last acknowledged state; a failed
        send is logged at debug and retried on the next change. Unknown
        states raise `ValueError` once started or attached; before either,
        `RuntimeError` is raised first.
        """
        if self._generator is not None:
            self._generator.set_state(state)
            return
        if self._sender_room is None:
            raise RuntimeError(
                "LingospeakAvatarSession is not started: call start() before "
                "set_state, or attach_to_agent_session() in datastream sender mode"
            )
        _avatar_state_code(state)
        self._sender_desired_state = state
        self._ensure_sender_task()

    def attach_to_agent_session(self, agent_session: AgentSession[Any], room: rtc.Room) -> None:
        """Wires this datastream sender to an AgentSession's state events.

        For deployments where the standalone `AvatarWorker` runs apart from
        the agent: create the audio output with `create_audio_output(room)`
        for the same room, then call this. User and agent state events map
        exactly as in avatar-session mode (user speaking means listening,
        agent thinking means thinking, otherwise idle) and are sent to the
        worker by `lingospeak.set_state` RPC addressed to
        `avatar_identity`, only on change. Keep this session alive for the
        conversation and call `aclose()` to unwire. A session that
        was `start()`ed already has its wiring; attaching again raises.
        """
        if self._generator is not None or self._started:
            raise RuntimeError(
                "LingospeakAvatarSession was already started: its agent state "
                "events are wired, attach_to_agent_session is for datastream "
                "sender mode only"
            )
        if self._sender_room is not None:
            raise RuntimeError(
                "LingospeakAvatarSession is already attached to an agent "
                "session in datastream sender mode"
            )
        self._sender_room = room
        self._wire_agent_state_events(agent_session)

    def detach_from_agent_session(self) -> None:
        """Unwires the datastream sender state events and drops the room.

        Also clears every sender output's schedule callback and pops
        its class-level handler entry, so schedules addressed to this
        session after detach are rejected instead of re-emitted.
        """
        self._unwire_agent_state_events()
        self._sender_room = None
        self._clear_sender_output()

    def _clear_sender_output(self) -> None:
        outputs = self._sender_outputs
        self._sender_outputs = set()
        handlers = _ValidatedDataStreamAudioOutput._playback_scheduled_handlers
        rooms = []
        for output in outputs:
            output.on_play_at = None
            output._schedule_cleared = True
            destination = output._destination_identity
            room = getattr(output, "_room", None)
            if room is not None:
                key = (room, destination)
                if handlers.get(key) == output._handle_playback_scheduled:
                    handlers.pop(key, None)
            if room is not None and not any(room is seen for seen in rooms):
                rooms.append(room)
            disconnect_handler = getattr(output, "_schedule_room_disconnect_handler", None)
            output._schedule_room_disconnect_handler = None
            off = getattr(room, "off", None)
            if callable(off) and disconnect_handler is not None:
                off("connection_state_changed", disconnect_handler)
        for room in rooms:
            _ValidatedDataStreamAudioOutput._prune_playback_scheduled_room(room)

    def _forward_sender_playback_scheduled(self, event: PlaybackScheduledEvent) -> None:
        self.emit("playback_scheduled", event)

    def _ensure_sender_task(self) -> None:
        """Starts the single RPC drain task when a state is unsent.

        Never raises into the session: with no running loop the desired
        state is kept and the next change retries the send.
        """
        if self._sender_task is not None and not self._sender_task.done():
            return
        if self._sender_room is None or self._sender_desired_state == self._sender_sent_state:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            log.debug(
                "lingospeak datastream set_state %s deferred: no running loop; "
                "retries on the next state change",
                self._sender_desired_state,
            )
            return
        self._sender_task = loop.create_task(self._drain_sender_state())

    async def _drain_sender_state(self) -> None:
        """Sends the desired state by RPC until acknowledged or failed.

        One task at a time keeps RPCs ordered. A failure (exception or a
        `reject` response) is logged at debug and ends the drain with the
        state still unsent, so the next state change retries it.
        """
        try:
            while (
                self._sender_room is not None
                and self._sender_desired_state != self._sender_sent_state
            ):
                state = self._sender_desired_state
                room = self._sender_room
                try:
                    result = await room.local_participant.perform_rpc(
                        destination_identity=self.avatar_identity,
                        method=RPC_SET_STATE,
                        payload=state,
                        response_timeout=5.0,
                    )
                except Exception as exc:
                    log.debug(
                        "lingospeak datastream set_state %s to %s failed: %s; "
                        "retries on the next state change",
                        state,
                        self.avatar_identity,
                        exc,
                    )
                    break
                if result != "ok":
                    log.debug(
                        "lingospeak datastream set_state %s to %s rejected; "
                        "retries on the next state change",
                        state,
                        self.avatar_identity,
                    )
                    break
                self._sender_sent_state = state
        finally:
            self._sender_task = None

    def _queue_sender_state(self, state: AvatarState) -> None:
        self._sender_desired_state = state
        self._ensure_sender_task()

    def _desired_wired_state(self) -> AvatarState:
        if self._user_state == "speaking":
            return "listening"
        if self._agent_state == "thinking":
            return "thinking"
        return "idle"

    def _apply_wired_state(self) -> None:
        if self._generator is not None:
            self._generator.set_state(self._desired_wired_state())
        elif self._sender_room is not None:
            self._queue_sender_state(self._desired_wired_state())

    def _wire_agent_state_events(self, agent_session) -> None:
        """Wires AgentSession user/agent state events to the avatar state.

        The user speaking means listening, the agent thinking means
        thinking, otherwise idle. Speech still wins inside the generator:
        a listening state is never sent while the avatar is speaking.
        """
        self._user_state = getattr(agent_session, "user_state", "listening") or "listening"
        self._agent_state = getattr(agent_session, "agent_state", "initializing") or "initializing"

        def _on_user_state_changed(ev) -> None:
            self._user_state = ev.new_state
            self._apply_wired_state()

        def _on_agent_state_changed(ev) -> None:
            self._agent_state = ev.new_state
            self._apply_wired_state()

        self._wired_agent_session = agent_session
        for event, callback in (
            ("user_state_changed", _on_user_state_changed),
            ("agent_state_changed", _on_agent_state_changed),
        ):
            agent_session.on(event, callback)
            self._agent_wired_handlers.append((event, callback))
        self._apply_wired_state()

    def _unwire_agent_state_events(self) -> None:
        wired_session, self._wired_agent_session = self._wired_agent_session, None
        handlers, self._agent_wired_handlers = self._agent_wired_handlers, []
        off = getattr(wired_session, "off", None)
        if not callable(off):
            return
        for event, callback in handlers:
            try:
                off(event, callback)
            except Exception:
                pass

    @property
    def provider(self) -> str:
        """Framework provider name: always `"lingospeak"`."""
        return "lingospeak"

    def create_audio_output(
        self, room: rtc.Room, *, sample_rate: int | None = None
    ) -> DataStreamAudioOutput:
        """The agent-side audio output that streams this session's TTS to the worker.

        Buffering until the worker's video track is published is deliberate: no speech
        segment is sent to an avatar that is not on screen yet. `sample_rate`,
        when given, must be an integer between 1 and 384000 or `ValueError` is
        raised. The output validates the worker's playback-finished RPC
        payloads and forwards accepted `playback_scheduled` schedules as
        this session's `playback_scheduled` event.
        """
        if sample_rate is not None:
            _validate_sample_rate(sample_rate)
        output = _ValidatedDataStreamAudioOutput(
            room,
            destination_identity=self.avatar_identity,
            sample_rate=sample_rate,
            wait_remote_track=rtc.TrackKind.KIND_VIDEO,
            clear_buffer_timeout=None,
            wait_playback_start=True,
        )
        self._clear_sender_output()
        output.on_play_at = self._forward_sender_playback_scheduled
        self._sender_outputs.add(output)
        return output

    async def push_pcm(
        self, samples: PcmSamples, sample_rate: int, *, num_channels: int = 1
    ) -> None:
        """Feeds raw PCM to the started avatar. See `LingospeakVideoGenerator.push_pcm`.

        Raises `RuntimeError` before `start()`."""
        if self._generator is None:
            raise RuntimeError(
                "LingospeakAvatarSession is not started: call start() before push_pcm"
            )
        await self._generator.push_pcm(samples, sample_rate, num_channels=num_channels)

    async def flush_segment(self) -> None:
        """Ends the current PCM reply segment. See `LingospeakVideoGenerator.flush_segment`.

        Raises `RuntimeError` before `start()`."""
        if self._generator is None:
            raise RuntimeError(
                "LingospeakAvatarSession is not started: call start() before flush_segment"
            )
        await self._generator.flush_segment()

    def clear(self) -> int:
        """Interrupts the current segment, returning heard milliseconds. See `LingospeakVideoGenerator.clear`.

        Raises `RuntimeError` before `start()`."""
        if self._generator is None:
            raise RuntimeError("LingospeakAvatarSession is not started: call start() before clear")
        return self._generator.clear()

    async def start(
        self,
        agent_session: AgentSession[Any],
        room: rtc.Room,
        *,
        engine: Engine | None = None,
    ) -> None:
        """Joins the avatar worker to the room and starts publishing frames.

        Binds audio to `room`'s local participant (a preset
        `config.sender_identity` must match it), connects a second room
        connection with the config's url/token, forwards generator
        playback events onto this session, and wires agent/user state to
        the avatar state. Raises `RuntimeError` on a second call and
        `ValueError` when no url/token resolves. A supplied `engine`
        (already created, e.g. by a pre-spawned worker) is used as-is;
        otherwise helper creation overlaps the room connect instead of
        blocking the event loop after it.
        """
        if self._started:
            raise RuntimeError("LingospeakAvatarSession.start() may only be called once")
        await super().start(agent_session, room)
        url = self._config.resolved_url()
        token = self._config.resolved_token()
        if not url or not token:
            raise ValueError(
                "worker room url/token must be set on LingospeakAvatarConfig or the "
                "LIVEKIT_URL / LIVEKIT_TOKEN environment names; tokens are minted "
                "server-side and are never created by this plugin"
            )
        self._config.validate_hosted_start()
        _validate_lead_ms(self._config.play_at_lead_ms)
        self._config = _bind_agents_sender(self._config, room.local_participant.identity)
        worker_room = rtc.Room()
        self._worker_room = worker_room
        generator_task = _start_generator_creation(
            self._config,
            engine=engine,
            on_engine_fatal=self._handle_generator_fatal,
        )
        try:
            await _connect_worker_room(worker_room, url, token, self._config)
            if generator_task is not None:
                created_generator = await generator_task
                self._runner, self._receiver, self._generator = _make_runner(
                    worker_room,
                    self._config,
                    generator=created_generator,
                    on_engine_fatal=self._handle_generator_fatal,
                    schedule_rpc=False,
                )
            else:
                self._runner, self._receiver, self._generator = _make_runner(
                    worker_room,
                    self._config,
                    engine=engine,
                    on_engine_fatal=self._handle_generator_fatal,
                    schedule_rpc=False,
                )
            _forward_playback_events(self._generator, self)
            self._caller_presence_handlers = _wire_caller_presence(
                worker_room, self._config, self._generator.metering
            )
            await self._runner.start()
            self._wire_agent_state_events(agent_session)
            self._started = True
        except BaseException:
            if self._generator is None:
                await _discard_generator_task(generator_task)
            await self._teardown_worker()
            raise

    def _handle_generator_fatal(self) -> None:
        """Schedules job shutdown so the agent session ends with the avatar."""
        log.error("lingospeak avatar engine died; shutting the job down")

        async def _teardown() -> None:
            ctx = None
            try:
                from livekit.agents.job import get_job_context

                ctx = get_job_context(required=False)
            except Exception:
                ctx = None
            shutdown = getattr(ctx, "shutdown", None) if ctx is not None else None
            if callable(shutdown):
                try:
                    shutdown("avatar engine failed")
                    return
                except Exception:
                    log.warning("avatar job shutdown after engine death failed", exc_info=True)
            await self.aclose()

        asyncio.get_running_loop().create_task(_teardown())

    async def aclose(self) -> None:
        """Releases the worker connection, runner, generator and companion
        program, then closes the base session. Safe before `start()`,
        after a failed `start()`, and more than once."""
        try:
            await self._teardown_worker()
        finally:
            await super().aclose()

    async def _teardown_worker(self) -> None:
        _unwire_caller_presence(self._caller_presence_handlers)
        self._caller_presence_handlers = []
        self._unwire_agent_state_events()
        self._sender_room = None
        self._clear_sender_output()
        runner, self._runner = self._runner, None
        generator, self._generator = self._generator, None
        self._receiver = None
        worker_room, self._worker_room = self._worker_room, None
        self._started = False
        # BaseException, not Exception: a cancellation landing in the
        # runner close (job shutdown cancels its callbacks) must not
        # skip the generator close that collects the helper process.
        failure: BaseException | None = None
        if runner is not None:
            try:
                await runner.aclose()
            except BaseException as exc:
                if failure is None:
                    failure = exc
        if generator is not None:
            try:
                await generator.aclose()
            except BaseException as exc:
                if failure is None:
                    failure = exc
        if worker_room is not None and worker_room.isconnected():
            try:
                await worker_room.disconnect()
            except BaseException as exc:
                if failure is None:
                    failure = exc
        if failure is not None:
            raise failure


class AvatarWorker(
    rtc.EventEmitter[Literal["playback_started", "playback_finished", "playback_scheduled"]]
):
    """A standalone avatar worker participant for one room, no AgentSession required.

    For deployments that run the avatar apart from the agent (its own process or job):
    `start()` joins the room with the config's url/token, receives the bound sender's
    streamed segments, and publishes the avatar tracks. `sender_identity` must be set
    on the config (the claim-bound identity in hosted mode, the agent participant
    identity standalone); `start()` refuses an unbound sender before joining.
    `wait_closed()` returns when the room disconnects. `aclose()` releases the runner,
    generator, engine helper and connection deterministically, and is safe to call
    more than once.
    """

    def __init__(self, config: LingospeakAvatarConfig | None = None, **config_kwargs: Any) -> None:
        """Takes a ready `LingospeakAvatarConfig`, or builds one from
        keyword arguments when `config` is omitted. Keyword arguments are
        ignored when `config` is given."""
        super().__init__()
        self._config = config if config is not None else LingospeakAvatarConfig(**config_kwargs)
        self._room: rtc.Room | None = None
        self._runner: AvatarRunner | None = None
        self._generator: LingospeakVideoGenerator | None = None
        self._receiver: DataStreamAudioReceiver | None = None
        self._metering: MeteringSession | None = None
        self._disconnected: asyncio.Event | None = None
        self._started = False
        self._caller_presence_handlers: list = []
        self._served_by_task: asyncio.Task | None = None
        self._playback_finished_seen = asyncio.Event()

    @property
    def config(self) -> LingospeakAvatarConfig:
        """The worker's config."""
        return self._config

    async def start(
        self,
        *,
        url: str | None = None,
        token: str | None = None,
        engine: Engine | None = None,
    ) -> None:
        """Joins the room and starts accepting the bound sender's segments,
        publishing the avatar tracks.

        `url`/`token` arguments win over the config and the `LIVEKIT_URL` /
        `LIVEKIT_TOKEN` environment names. Raises `RuntimeError` on a
        second call and `ValueError` when `sender_identity` is unset or no
        url/token resolves. A supplied `engine` (already created, e.g. by
        a pre-spawned worker) is used as-is; otherwise helper creation
        overlaps the room connect instead of blocking the event loop
        after it.
        """
        if self._started:
            raise RuntimeError("AvatarWorker.start() may only be called once")
        resolved_url = url or self._config.resolved_url()
        resolved_token = token or self._config.resolved_token()
        if not resolved_url or not resolved_token:
            raise ValueError(
                "worker room url/token must be passed to start(), set on "
                "LingospeakAvatarConfig, or set as LIVEKIT_URL / LIVEKIT_TOKEN; "
                "tokens are minted server-side and are never created by this plugin"
            )
        self._config.validate_hosted_start()
        _validate_lead_ms(self._config.play_at_lead_ms)
        _require_bound_sender(self._config)
        room = rtc.Room()
        self._room = room
        self._disconnected = asyncio.Event()

        def _on_connection_state_changed(state: rtc.ConnectionState.ValueType) -> None:
            if state == rtc.ConnectionState.CONN_DISCONNECTED and self._disconnected is not None:
                self._disconnected.set()

        room.on("connection_state_changed", _on_connection_state_changed)

        def _replace_room() -> rtc.Room:
            room.off("connection_state_changed", _on_connection_state_changed)
            fresh = rtc.Room()
            fresh.on("connection_state_changed", _on_connection_state_changed)
            self._room = fresh
            return fresh

        generator_task = None
        try:
            # Renewal must not wait for the join: the claim lease is short.
            metering = self._metering = self._config.create_metering_session()
            metering_kwargs: dict[str, Any] = {}
            if metering is not None:
                await metering.start()
                metering_kwargs["metering"] = metering
            generator_task = _start_generator_creation(
                self._config,
                engine=engine,
                on_engine_fatal=self._handle_generator_fatal,
                **metering_kwargs,
            )
            room = await join_room(
                room,
                lambda target: _connect_worker_room(
                    target, resolved_url, resolved_token, self._config
                ),
                _replace_room,
            )
            if generator_task is not None:
                created_generator = await generator_task
                self._runner, self._receiver, self._generator = _make_runner(
                    room,
                    self._config,
                    generator=created_generator,
                    on_engine_fatal=self._handle_generator_fatal,
                )
            else:
                self._runner, self._receiver, self._generator = _make_runner(
                    room,
                    self._config,
                    engine=engine,
                    on_engine_fatal=self._handle_generator_fatal,
                    **metering_kwargs,
                )
            _forward_playback_events(self._generator, self)
            self._caller_presence_handlers = _wire_caller_presence(
                room, self._config, self._generator.metering
            )
            try:
                self.on(
                    "playback_finished",
                    lambda _ev: self._playback_finished_seen.set(),
                )
            except Exception:
                pass
            await self._runner.start()
            self._started = True
            # Served-by reporting runs in the background, only after
            # the first picture and first sound are out (plus a quiet
            # moment when one comes soon): reading the prepared digest
            # file, any fallback hash, and the attribute round trip
            # must not delay the first picture, shift the film start
            # against the speech, or fail the call.
            self._start_served_by_publish(room)
        except BaseException:
            if self._generator is None:
                await _discard_generator_task(generator_task)
            await self.aclose()
            raise

    async def _publish_served_by_background(self, room: rtc.Room) -> None:
        """Waits for the call to be underway, then publishes served-by.

        Waits until the runner has pushed the first picture and the
        first sound (bounded by SERVED_BY_MEDIA_WAIT_S so a call
        without speech still publishes), then until the first
        playback-finished moment or SERVED_BY_QUIET_WAIT_S more,
        promptly after the start either way, and never before the
        first media is out. The publish itself never raises.
        """
        runner = self._runner
        video_ev = getattr(runner, "_first_video_pushed", None)
        audio_ev = getattr(runner, "_first_audio_pushed", None)
        waits = [ev.wait() for ev in (video_ev, audio_ev) if ev is not None]
        if waits:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*waits), timeout=SERVED_BY_MEDIA_WAIT_S
                )
            except TimeoutError:
                pass
        if not self._playback_finished_seen.is_set():
            try:
                await asyncio.wait_for(
                    self._playback_finished_seen.wait(),
                    timeout=SERVED_BY_QUIET_WAIT_S,
                )
            except TimeoutError:
                pass
        await _publish_served_by_attributes(room, self._config)

    def _start_served_by_publish(self, room: rtc.Room) -> None:
        """Starts the background served-by publish if it has not run yet."""
        if self._served_by_task is not None:
            return
        task = asyncio.ensure_future(self._publish_served_by_background(room))
        self._served_by_task = task

        def _done(done: asyncio.Task) -> None:
            if done.cancelled() or done.exception() is None:
                return
            log.warning(
                "served-by: background publish failed: %s", done.exception()
            )

        task.add_done_callback(_done)

    def _handle_generator_fatal(self) -> None:
        """Disconnects the worker room so `wait_closed()` returns promptly."""
        log.error("lingospeak avatar engine died; disconnecting the worker room")
        room = self._room

        async def _disconnect() -> None:
            try:
                if room is not None and room.isconnected():
                    await room.disconnect()
            except Exception:
                log.warning("worker room disconnect after engine death failed", exc_info=True)
            finally:
                if self._disconnected is not None:
                    self._disconnected.set()

        asyncio.get_running_loop().create_task(_disconnect())

    async def push_pcm(
        self, samples: PcmSamples, sample_rate: int, *, num_channels: int = 1
    ) -> None:
        """Feeds raw PCM to the started worker. See `LingospeakVideoGenerator.push_pcm`.

        Raises `RuntimeError` before `start()`."""
        if self._generator is None:
            raise RuntimeError("AvatarWorker is not started: call start() before push_pcm")
        await self._generator.push_pcm(samples, sample_rate, num_channels=num_channels)

    async def flush_segment(self) -> None:
        """Ends the current PCM reply segment. See `LingospeakVideoGenerator.flush_segment`.

        Raises `RuntimeError` before `start()`."""
        if self._generator is None:
            raise RuntimeError("AvatarWorker is not started: call start() before flush_segment")
        await self._generator.flush_segment()

    def clear(self) -> int:
        """Interrupts the current segment, returning heard milliseconds. See `LingospeakVideoGenerator.clear`.

        Raises `RuntimeError` before `start()`."""
        if self._generator is None:
            raise RuntimeError("AvatarWorker is not started: call start() before clear")
        return self._generator.clear()

    def set_state(self, state: AvatarState) -> None:
        """Sets the avatar state on the started worker. See `LingospeakVideoGenerator.set_state`.

        Raises `RuntimeError` before `start()`."""
        if self._generator is None:
            raise RuntimeError("AvatarWorker is not started: call start() before set_state")
        self._generator.set_state(state)

    async def wait_closed(self) -> None:
        """Waits until the worker's room connection drops."""
        if self._disconnected is None:
            raise RuntimeError("AvatarWorker is not started")
        await self._disconnected.wait()

    async def aclose(self) -> None:
        """Releases the runner, generator, engine helper and room connection.

        Every release step is attempted even when an earlier one fails,
        so the generator executor thread is joined and the room
        disconnects before the process exits; the first failure is
        re-raised after the last step.
        """
        _unwire_caller_presence(self._caller_presence_handlers)
        self._caller_presence_handlers = []
        runner, self._runner = self._runner, None
        generator, self._generator = self._generator, None
        self._receiver = None
        metering, self._metering = self._metering, None
        room, self._room = self._room, None
        self._started = False
        # BaseException, not Exception: a cancellation landing in an
        # early close step (job shutdown cancels its callbacks) must
        # not skip the later steps that collect the helper process.
        failure: BaseException | None = None
        if runner is not None:
            try:
                await runner.aclose()
            except BaseException as exc:
                if failure is None:
                    failure = exc
        if generator is not None:
            try:
                await generator.aclose()
            except BaseException as exc:
                if failure is None:
                    failure = exc
        if metering is not None:
            # Already closed by the generator when there was one.
            try:
                await metering.aclose()
            except BaseException as exc:
                if failure is None:
                    failure = exc
        served_by_task, self._served_by_task = self._served_by_task, None
        if served_by_task is not None and not served_by_task.done():
            served_by_task.cancel()
            try:
                await asyncio.gather(served_by_task, return_exceptions=True)
            except BaseException as exc:
                if failure is None:
                    failure = exc
        if room is not None and room.isconnected():
            try:
                await room.disconnect()
            except BaseException as exc:
                if failure is None:
                    failure = exc
        if failure is not None:
            raise failure


async def run_avatar_worker(
    config: LingospeakAvatarConfig | None = None,
    *,
    url: str | None = None,
    token: str | None = None,
    engine: Engine | None = None,
    **config_kwargs: Any,
) -> None:
    """Runs one `AvatarWorker` until its room disconnects, then releases everything.

    Keyword arguments build the config only when `config` is omitted
    (see `AvatarWorker`). A supplied `engine` is passed to `start()`."""
    worker = AvatarWorker(config, **config_kwargs)
    await worker.start(url=url, token=token, engine=engine)
    try:
        await worker.wait_closed()
    finally:
        await worker.aclose()
