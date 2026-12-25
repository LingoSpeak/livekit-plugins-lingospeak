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
post-interrupt closing frames (the cross-fade from the last speech
picture to the rest picture, bounded to five frames or 200 ms) as
video-only frames, so the presented picture fades to rest instead of
cutting from the last speech frame to a pure rest frame in one pair.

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
from typing import TYPE_CHECKING, Any, AsyncIterator, Literal, Protocol, TypeAlias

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
    EngineError,
    EngineFrame,
    SubprocessEngine,
    _parse_version_tuple,
)
from ._frame_tap import FrameTap, frame_tap_dir_from_env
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

log = logging.getLogger("livekit.plugins.lingospeak")

_REPORTER_NOT_CONFIGURED = (
    "hosted billing is enabled but no metering reporter is configured: set "
    "LingospeakAvatarConfig.interval_reporter or the "
    "LINGOSPEAK_BILLING_SERVICE_URL and LINGOSPEAK_SERVICE_TOKEN environment "
    "variables. Refusing to discard usage reports."
)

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
# a matching helper retune.
PRESENTATION_AUDIO_HOLD_MS = 0
ENGINE_ERROR_BUDGET = 3
OUTPUT_AUDIO_RATE = 48000
DEFAULT_AVATAR_IDENTITY = "lingospeak-avatar"
SEGMENT_END_IDLE_GRACE_FRAMES = 25
DATASTREAM_IDLE_TIMEOUT_SECONDS = 10.0
FEED_CREDIT_FRAMES = 25
# HELPER_FEED_HEADROOM chunks: the feeder submits a
# feed only while helper-fed minus helper-drawn stays within this, so
# one pump batch draws at most HEADROOM - ENGINE_LOOKAHEAD_FRAMES
# pictures (~4) and never occupies the executor for seconds.
HELPER_FEED_HEADROOM = 6
# A helper that skips pictures bounds its own poke batch, and holds a
# quiet stretch undrawn until it has heard well past it. A narrow
# window then binds the feeder before the helper can draw anything, and
# feeding crawls at the watchdog pace, so it gets a wide one.
SKIP_AHEAD_FEED_HEADROOM = 32
# The helper answers one poke with at most this many frames, holds
# included, so skipped slots queue up in front of the next drawn picture.
# While a full batch is nothing but holds, poke again (bounded) to drain
# them: at one batch per poke the backlog outruns the voice and never
# clears. A batch with a drawn picture ends the drain, so no newer picture
# is queued behind a slightly late one to get it dropped.
HELPER_POKE_BATCH_FRAMES = 4
HOLD_DRAIN_MAX_POKES = 16
# Draw-ahead buffer, in frames (~240 ms at 25 fps): drawn pictures are
# built up to this level before a reply's first word, and a background
# poke refills toward it in batches while the reply presents. Audio is
# the master clock and never waits on this buffer (see the audio-out
# path in `_generate_loop`); the buffer only keeps the mouth from
# falling behind when a draw stalls. Six frames bounds the first-word
# wait to the feed frontier below (11 chunks, 440 ms worst case when
# audio arrives in real time; with audio already buffered the first
# yield waits only for these six draws, ~160 ms at a 27 ms draw) while
# still covering a one-batch draw stall at reply start.
PRE_ROLL_FRAMES = 6
# A drawn picture more than this many frame periods behind the yielded
# audio is dropped instead of presented (80 ms at 25 fps), so the mouth
# catches up to the voice after a stall instead of trailing permanently;
# in between, the last picture is held.
VIDEO_LAG_TOLERANCE_FRAMES = 2
# Fed voice chunks buffered ahead of presentation before a segment's
# first word (~160 ms): presentation must not start on an empty voice
# queue, or bursty arrival (100 ms sender frames) paces the emits in
# bursts instead of on the 40 ms clock.
AUDIO_LEAD_FRAMES = 4
POKE_TOPUP_FRAMES = PRE_ROLL_FRAMES
# Engine lookahead mirrored plugin-side: a reply frame is drawable only
# once this many fed frames are ahead of it (3 on current helpers). The
# mid-segment wait below only decides
# between waiting for the pump and drawing a direct idle, so a stale
# mirror with an older helper self-corrects within
# MIDSEGMENT_PUMP_WAIT_MAX_FRAMES pace intervals.
ENGINE_LOOKAHEAD_FRAMES = 4
# Segment-start feed frontier, in fed 40 ms chunks: until a segment's
# first speech frame yields, the producer feeds the engine only this
# many chunks ahead. A poke draws every drawable frame before returning
# any of them, so fed-ahead at the first poke is the first presented
# frame's wait: ungated, the producer can be at the FEED_CREDIT_FRAMES
# bound and the first frame waits for that whole batch draw, which is
# where the segment-start wait sits, not in audio arrival. Capping
# the start feed at lookahead
# plus two bounds the first batch to the pre-roll buffer; the first
# yield lifts the gate and the normal feed credit applies while
# presentation runs from the queue. The gate is sticky-off per
# segment after SEGMENT_START_GATE_MAX_S (see `_wait_segment_start_gate`)
# so a helper whose real lookahead exceeds this frontier can never
# deadlock the producer against a poke that draws nothing.
SEGMENT_START_FEED_FRAMES = PRE_ROLL_FRAMES + ENGINE_LOOKAHEAD_FRAMES + 2
SEGMENT_START_GATE_MAX_S = 0.6
# Bounded producer-branch wait/retry while fed-ahead frames are merely in
# flight (see the producer branch in `_generate_loop`): at most this many
# pace intervals with no yield, under the 5-identical-pair frozen floor
# and well under SEGMENT_END_IDLE_GRACE_FRAMES of stall.
MIDSEGMENT_PUMP_WAIT_MAX_FRAMES = 4
# Per-yield INFO logging bounds, mirroring the helper-stderr forwarding
# budget in `_engine.py`: at most this many lines per window, overflow
# counted and summarized once when the next window opens.
_YIELD_LOG_BUDGET = 60
_YIELD_LOG_WINDOW_S = 10.0
# Closing-frame drain bounds: the helper's cross-fade is five frames, and
# the drain must never delay the interrupted segment's aftermath beyond
# that contract, whatever a misbehaving helper sends.
CLOSING_DRAIN_MAX_FRAMES = 5
CLOSING_DRAIN_MAX_SECONDS = 0.2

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
            f"unknown avatar state {state!r}: expected one of "
            "'idle', 'listening', 'thinking'"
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
                "LINGOSPEAK_AVATAR_VIDEO_MAX_BITRATE "
                f"{raw_bitrate!r} is not an integer bitrate"
            ) from None
        if not math.isfinite(max_bitrate) or max_bitrate <= 0:
            raise ValueError(
                "LINGOSPEAK_AVATAR_VIDEO_MAX_BITRATE must be positive and finite"
            )
    max_framerate = float(fps or 30)
    raw_framerate = os.environ.get("LINGOSPEAK_AVATAR_VIDEO_MAX_FRAMERATE")
    if raw_framerate is not None and raw_framerate.strip():
        try:
            max_framerate = float(raw_framerate)
        except ValueError:
            raise ValueError(
                "LINGOSPEAK_AVATAR_VIDEO_MAX_FRAMERATE "
                f"{raw_framerate!r} is not a number"
            ) from None
        if not math.isfinite(max_framerate) or max_framerate <= 0:
            raise ValueError(
                "LINGOSPEAK_AVATAR_VIDEO_MAX_FRAMERATE must be positive and finite"
            )
    return rtc.VideoEncoding(max_bitrate=max_bitrate, max_framerate=max_framerate)


def _video_degradation_preference_from_env() -> rtc.DegradationPreference | None:
    """Avatar video degradation preference from the environment, or None.

    None means the publish options carry no preference (the standing
    behaviour); a set value is validated against the known names.
    """
    raw = (
        os.environ.get("LINGOSPEAK_AVATAR_VIDEO_DEGRADATION_PREFERENCE") or ""
    ).strip().lower()
    if not raw:
        return None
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
        urls = [
            url
            for url in server.urls
            if not url.strip().lower().startswith("turns:")
        ]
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


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _served_by_attributes(config: LingospeakAvatarConfig) -> dict[str, str]:
    """Participant attributes identifying the build serving this worker.

    The keys are the flat served-by names the quality gate reads back:
    `plugin_version` from this package, `helper_sha256` hashed from the
    resolved helper binary at startup, and `image_digest` from the
    `LINGOSPEAK_IMAGE_DIGEST` environment name when the deployment
    supplied one. A value that cannot be known is omitted, never
    invented, so a reader can refuse the call by the missing name.
    """
    attributes: dict[str, str] = {"plugin_version": __version__}
    try:
        helper = config.resolved_helper()
    except ValueError:
        helper = None
    if helper is not None:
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
    """
    setter = getattr(getattr(room, "local_participant", None), "set_attributes", None)
    if not callable(setter):
        return
    attributes = await asyncio.to_thread(_served_by_attributes, config)
    result = setter(attributes)
    if inspect.isawaitable(result):
        await result


def _start_generator_creation(
    config: LingospeakAvatarConfig,
    *,
    engine: Engine | None,
    on_engine_fatal=None,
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
        generator = LingospeakVideoGenerator(
            config,
            engine=None,
            on_engine_fatal=on_engine_fatal,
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
                generator._pre_warm_idle = generator._engine.idle_frame(
                    generator._idle_serial()
                )
            except EngineError:
                generator._pre_warm_idle_failed = True
        return generator

    if engine is not None:
        return None
    return asyncio.create_task(asyncio.to_thread(_create_and_warm))


async def _discard_generator_task(task: asyncio.Task | None) -> None:
    """Closes a generator created by a failed start, if the thread finished one."""
    if task is None:
        return
    try:
        generator = await asyncio.shield(task)
    except BaseException:
        return
    try:
        await generator.aclose()
    except Exception:
        log.warning("failed to close generator from a failed start", exc_info=True)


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
            raise ValueError(
                "LINGOSPEAK_HOSTED_LEASE_JSON is not a valid hosted lease"
            ) from exc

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
                "hosted billing is enabled but no hosted lease was provided: "
                "media will not start"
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
            log.warning(
                "hosted metering stopped: reason=%s lease_id=%s", reason, lease_id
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
                "environment variable, or put the binary on PATH"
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
        (
            0.0 if not math.isfinite(value) else max(-1.0, min(1.0, value))
            for value in values
        ),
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
            "push_pcm memoryview must have item format 'h', 'f' or 'd', "
            f"got {samples.format!r}"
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


def _validate_sample_rate(
    sample_rate: int, name: str = "sample_rate", *, min_rate: int = 1
) -> int:
    """Requires a real integer sample rate in a sane range."""
    if type(sample_rate) is not int or not (min_rate <= sample_rate <= 384000):
        raise ValueError(
            f"{name} must be an integer between {min_rate} and 384000, "
            f"got {sample_rate!r}"
        )
    return sample_rate


def _validate_lead_ms(play_at_lead_ms: int) -> int:
    """Requires a real integer lead in milliseconds between 0 and 5000."""
    if type(play_at_lead_ms) is not int or not (0 <= play_at_lead_ms <= 5000):
        raise ValueError(
            f"play_at_lead_ms must be an integer between 0 and 5000, "
            f"got {play_at_lead_ms!r}"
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
    fed_chunks: int = 0
    draw_s: float = 0.0
    draw_frames: int = 0
    late_waits: int = 0
    min_queue: int | None = None
    first_chunk_index: int | None = None
    start_gate_expired: bool = False
    pre_roll_done: bool = False
    heard_frames: int = 0
    finished_ms: int | None = None
    implicit: bool = False
    input_samples: int = 0
    schedule_anchor_epoch_ms: int | None = None
    schedule_anchor_mono_s: float | None = None
    last_play_at_ms: int | None = None


class LingospeakVideoGenerator(
    VideoGenerator,
    rtc.EventEmitter[
        Literal["playback_started", "playback_finished", "playback_scheduled"]
    ],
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
        self._engine = engine if engine is not None else config.create_engine()
        tap_root = frame_tap_dir if frame_tap_dir is not None else frame_tap_dir_from_env()
        self._tap: FrameTap | None = None
        if tap_root:
            tap = FrameTap(tap_root)
            self._tap = tap if tap.enabled else None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lingospeak-engine")
        # Feeder task: push_audio only enqueues voice chunks here;
        # _feed_loop owns engine feed/flush/interrupt submissions.
        self._feed_queue: asyncio.Queue | None = None
        self._feeder_task: asyncio.Task | None = None
        self._helper_fed_chunks = 0
        self._helper_drawn_chunks = 0
        self._helper_starved = False
        self._helper_fed_by_segment: dict[int, int] = {}
        self._on_engine_fatal = on_engine_fatal
        self._consecutive_engine_errors = 0
        self._fatal = False
        self._fatal_finished = False
        self._closed = False
        self._queue: deque = deque()
        self._pending: deque = deque()
        self._fed_chunks = 0
        self._credit_yielded = 0
        self._credit_event: asyncio.Event | None = None
        self._start_gate_event: asyncio.Event | None = None
        # Fed speech chunks awaiting presentation, in fed order, as
        # (global chunk index, segment seq, samples at the fed rate,
        # fed rate). This is the voice's own path: chunks land here the
        # moment they are cut from the input, before the engine feed,
        # so presentation audio never waits for a picture, a poke or
        # the engine executor. The drawn frame's copy of the same audio
        # is used only when this queue has no matching chunk.
        self._audio_out: deque = deque()
        self._audio_event: asyncio.Event | None = None
        self._next_chunk_index = 0
        self._next_drawn_index = 0
        self._draw_pending_s = 0.0
        self._draw_pending_n = 0
        self._next_audio_index = 0
        self._tail_run = 0
        self._reply_speech_seen = False
        self._last_yielded_chunk: int | None = None
        self._schedule_floor_ms: int | None = None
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
            "scheduled_frames": 0,
            "lease_stops": 0,
            "lease_dropped_audio": 0,
            "last_heard_ms": 0,
            "late_input_waits": 0,
            "late_input_seconds": 0.0,
            "late_video_dropped": 0,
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
        self._closing_tail: deque = deque()
        # True from an interrupt of a live reply until the engine's closing
        # picture (ends_reply) is in, however many pokes that takes.
        self._closing_expected = False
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
        self._cached_idle_frame: tuple[bytes, int, int] | None = None
        self._cached_idle_time = 0.0
        # The last yielded frame of any kind, repeated during the closing
        # drain while its poke draws: the hold stays on the last presented
        # picture (speech or fade) instead of cutting to an older rest pose.
        self._last_yielded_frame: tuple[bytes, int, int] | None = None
        self._yield_log_window_start = time.monotonic()
        self._yield_log_count = 0
        self._yield_log_suppressed = 0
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

    def _new_segment(
        self, *, count_stat: bool = True, implicit: bool = False
    ) -> _SegmentState:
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

    def _ensure_feeder(self) -> None:
        if self._feed_queue is None:
            self._feed_queue = asyncio.Queue()
        if self._feeder_task is None or self._feeder_task.done():
            if not self._closed:
                self._feeder_task = asyncio.create_task(self._feed_loop())

    def _enqueue_feed(self, piece, rate: int, segment) -> None:
        """Queues one chunk for the helper feed task; never waits."""
        self._ensure_feeder()
        if self._feed_queue is not None:
            self._feed_queue.put_nowait(
                ("feed", self._epoch, piece, rate, segment)
            )

    def _enqueue_interrupt(self) -> None:
        """Queues the engine interrupt behind already-queued feeds."""
        self._ensure_feeder()
        if self._feed_queue is not None:
            self._feed_queue.put_nowait(
                ("interrupt", self._epoch, self._interrupt_serial())
            )

    async def _feed_loop(self) -> None:
        """Owns every engine feed/flush/interrupt submission, in order.

        push_audio only enqueues and returns: submissions go
        to the single engine executor without awaiting each feed, so a
        slow drawing batch delays pictures only, never the voice
        entrance. Feeding is credit-gated (fed minus drawn within
        HELPER_FEED_HEADROOM) so one pump batch draws at most about 4
        pictures; the segment-start gate applies here, not at push.
        Flush is a barrier: later ops submit only after it completes.
        Stale-epoch ops (after an interrupt) are discarded unsubmitted.
        """
        while not self._closed:
            try:
                await self._feed_loop_inner()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Never let the feeder die silently: every later flush
                # would hang on its barrier (and push is already back).
                log.warning("lingospeak feeder failed", exc_info=True)
                self._interrupt_local()

    async def _feed_loop_inner(self) -> None:
        queue = self._feed_queue
        while not self._closed:
            op = await queue.get()
            kind = op[0]
            epoch = op[1]
            if kind == "feed":
                _, _, piece, rate, segment = op
                if epoch != self._epoch:
                    continue
                if (
                    self._generating
                    and segment is not None
                    and self._segment_frontier_blocks(segment)
                ):
                    await self._wait_segment_frontier(segment)
                    if self._closed or epoch != self._epoch:
                        continue
                _credit_wait_start = None
                while (
                    self._generating
                    and not self._closed
                    and epoch == self._epoch
                    # The start frontier (13 chunks) exceeds the credit
                    # headroom (6): while the head segment has not
                    # started, the frontier alone bounds feeding.
                    and (
                        segment is None
                        or segment.started
                        or self._producer_segment is not segment
                        or segment is not self._yield_segment()
                    )
                    and self._helper_fed_chunks - self._helper_drawn_chunks
                    > (
                        SKIP_AHEAD_FEED_HEADROOM
                        if getattr(self._engine, "_skip_supported", False)
                        or self._helper_starved
                        else HELPER_FEED_HEADROOM
                    )
                ):
                    # Watchdog: a consumer parked with no draws must not
                    # wedge the feeder (and with it the flush barrier)
                    # forever; the cap is a pacing bound, not correctness.
                    if _credit_wait_start is None:
                        _credit_wait_start = time.monotonic()
                    elif time.monotonic() - _credit_wait_start > 5.0:
                        break
                    if self._credit_event is None:
                        self._credit_event = asyncio.Event()
                    self._credit_event.clear()
                    try:
                        await asyncio.wait_for(
                            self._credit_event.wait(), timeout=0.25
                        )
                    except TimeoutError:
                        pass
                if self._closed or epoch != self._epoch:
                    continue
                fut = self._run_engine(self._engine.feed, piece, rate)
                self._helper_fed_chunks += 1
                if segment is not None:
                    self._helper_fed_by_segment[segment.seq] = (
                        self._helper_fed_by_segment.get(segment.seq, 0) + 1
                    )

                def _feed_done(fut, _epoch=epoch):
                    if fut.cancelled():
                        return
                    exc = fut.exception()
                    if exc is None:
                        self._note_engine_success()
                    elif isinstance(exc, EngineError):
                        self._note_engine_error(exc, "feed")
                        self._interrupt_local()

                fut.add_done_callback(_feed_done)
            elif kind == "flush":
                _, _, done, result = op
                try:
                    await self._run_engine(self._engine.flush_tail)
                    self._note_engine_success()
                    result.append(True)
                except EngineError as exc:
                    self._note_engine_error(exc, "flush")
                    result.append(False)
                finally:
                    done.set()
            elif kind == "interrupt":
                serial = op[2]
                fut = self._run_engine(self._engine.interrupt, serial)

                def _interrupt_done(fut):
                    if fut.cancelled():
                        return
                    exc = fut.exception()
                    if isinstance(exc, EngineError):
                        self._note_engine_error(exc, "interrupt")

                fut.add_done_callback(_interrupt_done)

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
        if (
            self.metering is not None
            and self.metering.enabled
            and not self.metering.guard.check()
        ):
            self.stats["lease_dropped_audio"] += 1
            return False
        return True

    async def push_audio(self, frame: rtc.AudioFrame | AudioSegmentEnd) -> None:
        """Feeds one audio frame, or flushes/interrupts the segment on its end marker.

        An audio frame's `sample_rate` must be an integer of at least 1000
        and at most 384000, or `ValueError` is raised. After close, or
        while a hosted lease is dead, audio is dropped silently instead
        of raised. Audio frames only enqueue voice chunks and return at
        once (push never awaits the engine executor); the
        feeder task owns helper feeds, and `flush_segment()` is the
        barrier that waits for queued feeds plus the engine tail flush.
        The interrupted end marker drops locally and queues the engine
        interrupt behind already-queued feeds, also without awaiting."""
        if not self._accepting_audio():
            return
        if isinstance(frame, AudioSegmentEnd):
            if frame.interrupted:
                # never await the executor here; the local drop
                # is synchronous and the engine interrupt follows queued
                # feeds in the feeder's order.
                self._interrupt_local()
                self._enqueue_interrupt()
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
        reply, and do not mix both paths inside one segment. Like
        `push_audio`, this only enqueues voice chunks and returns at
        once; `flush_segment()` is the barrier that waits until every
        queued chunk is fed to the helper and the tail is flushed.
        Chunking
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
            isinstance(samples, memoryview)
            and _memoryview_typecode(samples)[0] in ("B", "b", "h")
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
        self._flush_input_buffer()
        # Barrier: the flush submits behind every queued feed
        # on the feeder, so the engine tail lands after the segment's
        # last chunk; awaiting it here is bounded by the feeder credit
        # cap (one drawing batch), never by a whole reply's drawing.
        self._ensure_feeder()
        done = asyncio.Event()
        result: list[bool] = []
        flush_epoch = self._epoch
        if self._feed_queue is not None:
            self._feed_queue.put_nowait(("flush", flush_epoch, done, result))
        while not done.is_set():
            if self._closed or flush_epoch != self._epoch:
                return
            try:
                await asyncio.wait_for(done.wait(), timeout=0.25)
            except TimeoutError:
                pass
        if not result or not result[0]:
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
            self._signal_audio_available()
        elif segment is None:
            empty = self._new_segment(count_stat=False)
            empty.flushed = True
            empty.end_pending = True
        for pending in self._segments:
            if (
                pending.flushed
                and pending.ends_reply_yielded
                and not pending.end_pending
            ):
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
            self._enqueue_interrupt()
            return
        self._inbuf_rate = sample_rate
        self._inbuf.extend(samples)
        chunk = max(1, int(sample_rate * FRAME_SECONDS))
        # chunk, account and queue for playback synchronously;
        # the helper feed happens in the feeder task (credit and
        # segment-start gates live there), so push never waits behind a
        # drawing batch.
        while len(self._inbuf) >= chunk:
            piece = self._inbuf[:chunk]
            del self._inbuf[:chunk]
            self._fed_chunks += 1
            segment.fed_chunks += 1
            self._enqueue_audio_out(segment, piece, sample_rate)
            self._enqueue_feed(piece, sample_rate, segment)

    def _flush_input_buffer(self) -> None:
        if self._inbuf and self._inbuf_rate is not None:
            piece = self._inbuf[:]
            rate = self._inbuf_rate
            self._inbuf = array("f")
            fed = max(1, len(piece) // max(1, int(rate * FRAME_SECONDS)))
            self._fed_chunks += fed
            producer = self._producer_segment
            if producer is not None:
                producer.fed_chunks += fed
            self._enqueue_flush_audio_out(piece, rate)
            # One queued feed for the remainder, as before; a feed
            # failure is handled by the feeder (it interrupts locally).
            self._enqueue_feed(piece, rate, producer)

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

    def _segment_frontier_blocks(self, segment: _SegmentState) -> bool:
        """True while the feeder may not feed `segment` past the start frontier.

        Applies only to the segment at the head of the yield queue: a
        pipelined producer behind a presenting segment feeds under the
        normal credit bound, exactly as before this gate existed. The
        frontier counts chunks actually submitted to the helper
        (push enqueues ungated since the feeder design, so the enqueued count
        no longer measures feeding).
        """
        if self._frames_carry_chunks():
            # Such a helper bounds its own poke batch, and its silent lead-in
            # pictures use up fed chunks: a frontier here would hold back the
            # very chunks the first pictures need until the gate expires.
            return False
        return (
            self._producer_segment is segment
            and segment is self._yield_segment()
            and not segment.started
            and not segment.flushed
            and not segment.end_pending
            and not segment.start_gate_expired
            and self._helper_fed_by_segment.get(segment.seq, 0)
            >= SEGMENT_START_FEED_FRAMES
        )

    async def _wait_segment_frontier(self, segment: _SegmentState) -> None:
        """Waits until `segment` starts (its first speech frame yields).

        Released by the first yield, interrupts, fatal ends and close;
        the timeout is a recheck fallback so a missed release can never
        hang the feeder. If the segment still has not started after
        SEGMENT_START_GATE_MAX_S, the gate expires for this segment
        (sticky) and feeding proceeds ungated: a helper whose real
        lookahead exceeds the frontier draws nothing at the frontier,
        and the producer must be allowed to feed past it.
        """
        if self._start_gate_event is None:
            self._start_gate_event = asyncio.Event()
        event = self._start_gate_event
        deadline = time.monotonic() + SEGMENT_START_GATE_MAX_S
        while (
            not self._closed
            and self._generating
            and self._segment_frontier_blocks(segment)
        ):
            event.clear()
            if (
                self._closed
                or not self._generating
                or not self._segment_frontier_blocks(segment)
            ):
                break
            try:
                await asyncio.wait_for(event.wait(), timeout=0.05)
            except TimeoutError:
                pass
            if (
                time.monotonic() >= deadline
                and self._segment_frontier_blocks(segment)
            ):
                segment.start_gate_expired = True
                break

    def _frames_carry_chunks(self) -> bool:
        """True for a helper whose every reply picture, the silent lead-in
        included, is the picture of one fed chunk, in order."""
        return bool(getattr(self._engine, "_skip_supported", False))

    def _reset_feed_credit(self) -> None:
        self._fed_chunks = 0
        self._credit_yielded = 0
        self._helper_fed_chunks = 0
        self._helper_drawn_chunks = 0
        self._helper_fed_by_segment: dict[int, int] = {}
        self._release_feed_credit()


    def _signal_audio_available(self) -> None:
        if self._audio_event is not None:
            self._audio_event.set()

    def _enqueue_audio_out(
        self, segment: _SegmentState, piece: array, rate: int
    ) -> None:
        """Queues one fed chunk on the voice's own path, before its feed."""
        if segment.first_chunk_index is None:
            segment.first_chunk_index = self._next_chunk_index
        self._audio_out.append(
            (self._next_chunk_index, segment.seq, array("f", piece), rate)
        )
        self._next_chunk_index += 1
        self._signal_audio_available()

    def _enqueue_flush_audio_out(self, piece: array, rate: int) -> None:
        """Queues the flush-time remainder on the voice path, padded like the engine pad."""
        segment = self._producer_segment
        if segment is None:
            return
        chunk = max(1, int(rate * FRAME_SECONDS))
        rest = piece
        while rest:
            part = rest[:chunk]
            del rest[:chunk]
            if len(part) < chunk:
                part.extend([0.0] * (chunk - len(part)))
            self._enqueue_audio_out(segment, part, rate)

    def _resync_chunk_counters(self) -> None:
        """Drops undpresented fed audio and restarts chunk indices together.

        Called wherever the drawn queues are cleared wholesale (interrupt,
        engine-error clear): both index spaces restart at zero so the next
        segment's fed chunks and drawn frames align again.
        """
        self._audio_out.clear()
        self._next_chunk_index = 0
        self._next_drawn_index = 0
        self._draw_pending_s = 0.0
        self._draw_pending_n = 0
        self._next_audio_index = 0
        self._tail_run = 0
        self._reply_speech_seen = False
        self._last_yielded_chunk = None
        self._signal_audio_available()

    def _effective_segment(self, segment: _SegmentState) -> _SegmentState:
        """The segment a not-yet-started yield segment's speech belongs to.

        An implicit segment created by early idle yields heads the queue
        ahead of the first real producer segment; pre-roll and its
        flushed checks belong to the producer.
        """
        if segment.implicit and self._producer_segment is not None:
            return self._producer_segment
        return segment

    def _audio_out_head_for(self, segment: _SegmentState) -> bool:
        """True when the next voice chunk belongs to `segment`'s presentation."""
        if not self._audio_out:
            return False
        head_seq = self._audio_out[0][1]
        if head_seq == segment.seq:
            return True
        return bool(
            segment.implicit
            and self._producer_segment is not None
            and head_seq == self._producer_segment.seq
        )

    def _audio_lead_count(self, segment: _SegmentState) -> int:
        """Fed voice chunks for `segment` not yet presented."""
        return sum(1 for entry in self._audio_out if entry[1] == segment.seq)

    def _drawn_buffered_count(self) -> int:
        """Drawn reply pictures queued ahead of presentation right now.

        Rest lead-ins of an older helper hand their chunk indexes back, so
        they buffer nothing there and only speech pictures count.
        """
        rest_counts = self._frames_carry_chunks()
        return sum(
            1
            for f in (*self._queue, *self._pending)
            if not f.idle and (rest_counts or f.is_speech)
        )

    def _drawn_ahead_count(self) -> int:
        """Drawn pictures whose audio has not been presented yet."""
        return sum(
            1
            for f in (*self._queue, *self._pending)
            if not f.idle
            and getattr(f, "_lingospeak_chunk", None) is not None
            and f._lingospeak_chunk >= self._next_audio_index
        )

    def _pop_audio_out_frame(
        self, segment: _SegmentState
    ) -> rtc.AudioFrame | None:
        """Pops and converts the next voice chunk for `segment`, if present.

        Mirrors the queue path's speech accounting exactly (playback
        started, scheduled events, heard count, feed credit), so heard
        time stays exact whichever path presents a chunk.
        """
        if not self._audio_out_head_for(segment):
            return None
        chunk_index, _seq, samples, rate = self._audio_out.popleft()
        self._next_audio_index = chunk_index + 1
        is_last = segment.flushed and all(
            entry[1] != segment.seq for entry in self._audio_out
        )
        audio = self._samples_to_audio_frame(samples, rate, finish=is_last)
        self.stats["audio_frames_yielded"] += 1
        self.stats["audio_samples_yielded"] += audio.samples_per_channel
        if self._tap is not None:
            self._tap.audio(audio, segment_seq=segment.seq)
        if not segment.started:
            segment.started = True
            self._release_segment_start_gate()
            self.emit(
                "playback_started",
                PlaybackStartedEvent(created_at=time.time()),
            )
        if not self._config.publish_audio:
            self._emit_playback_scheduled(
                segment, None, audio_rate=rate, audio_len=len(samples)
            )
        segment.heard_frames += 1
        segment.idle_after_reply_end = 0
        self._credit_yielded += 1
        if self._fed_ahead() < FEED_CREDIT_FRAMES:
            self._release_feed_credit()
        return audio

    async def _pre_roll_cover(self, segment: _SegmentState):
        """Builds the draw-ahead buffer before a segment's first word.

        Pokes in the background until PRE_ROLL_FRAMES drawn pictures are
        buffered, the segment flushes or ends, or nothing fed remains
        undrawn (speech arrival is then the limiter and presentation
        proceeds: audio never waits on pictures). Paced idle-cover
        repeats keep capture cadence while waiting. One attempt per
        segment; the deadline only bounds a misbehaving helper whose
        real lookahead exceeds the mirrored one.
        """
        segment.pre_roll_done = True
        epoch = self._epoch
        deadline = time.monotonic() + SEGMENT_START_GATE_MAX_S
        interval = 1.0 / self._config.fps if self._config.fps > 0 else FRAME_SECONDS
        while (
            not self._closed
            and epoch == self._epoch
            and not segment.flushed
            and not segment.end_pending
            and time.monotonic() < deadline
        ):
            self._top_up_queue()
            if (
                self._drawn_buffered_count() >= PRE_ROLL_FRAMES
                and self._audio_lead_count(segment) >= AUDIO_LEAD_FRAMES
            ):
                return
            undrawn = self._next_chunk_index - self._next_drawn_index
            if undrawn <= 0 and self._running_poke_task() is None:
                if (
                    segment.flushed
                    or self._audio_lead_count(segment) >= AUDIO_LEAD_FRAMES
                ):
                    return
                await self._wait_audio_event(interval)
                continue
            self._start_topup_poke()
            task = self._running_poke_task()
            landed = True
            if task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=interval)
                except TimeoutError:
                    landed = False
                except Exception:  # noqa: BLE001 - poke errors surface via counters
                    pass
            self._top_up_queue()
            if (
                (
                    self._drawn_buffered_count() >= PRE_ROLL_FRAMES
                    and self._audio_lead_count(segment) >= AUDIO_LEAD_FRAMES
                )
                or segment.flushed
                or segment.end_pending
                or epoch != self._epoch
                or time.monotonic() >= deadline
            ):
                return
            if self._queue and (
                self._queue[0].idle
                or (not self._queue[0].is_speech and not self._frames_carry_chunks())
            ):
                # Idle pictures and rest lead-ins move and belong to no
                # voice chunk: show each one instead of holding one still
                # until the first word.
                still = self._queue.popleft()
                self._cached_idle_frame = (still.bgra, still.width, still.height)
                self._cached_idle_time = time.monotonic()
                self._note_yielded(still)
                cached = self._cached_idle_frame
            else:
                cached = self._cover_source()
            if cached is None:
                await self._wait_audio_event(interval)
                continue
            # The first word waits for this buffer, so no voice here.
            stop, item = await self._repeat_frame_paced(
                cached, "repeat-pre-roll", voice=False
            )
            if item is not None:
                yield item
            if stop:
                return

    async def _audio_master_items(
        self, segment: _SegmentState
    ) -> tuple[bool, list]:
        """One paced slot with no drawn picture ready: voice first, picture held.

        Called when the drawn queue is empty but the fed voice queue has
        the next chunk for `segment`. The audio presents on the audio
        clock; the last picture repeats video-only (no silence samples
        are ever added). Drawn pictures that arrive later already stale
        are dropped in the queue path. Returns `(lease_stopped, items)`.
        """
        await self._pace()
        if self._drawn_ahead_count() < POKE_TOPUP_FRAMES:
            self._start_topup_poke()
        if self.metering is not None:
            ok = self.metering.record_frame(speech=True, idle=False)
            if not ok:
                lease_segment = await self._lease_stop_pending_end()
                if lease_segment is None:
                    return True, []
                self._emit_playback_finished(lease_segment, True)
                return True, [AudioSegmentEnd(interrupted=True)]
        cached = self._cover_source()
        if (
            segment.first_chunk_index is not None
            and (
                self._last_yielded_chunk is None
                or self._last_yielded_chunk < segment.first_chunk_index
            )
            and self._cached_idle_frame is not None
        ):
            # No picture of this segment has presented yet: hold the
            # rest picture, not the previous segment's last pose.
            cached = self._cached_idle_frame
        audio = self._pop_audio_out_frame(segment)
        if audio is None:
            return False, []
        self.stats["frames_yielded"] += 1
        items: list = [audio]
        if cached is not None:
            self.stats["idle_frames"] += 1
            repeat = self._repeat_frame(cached)
            if self._tap is not None:
                self._tap.video(repeat, idle=True, segment_seq=None)
            items.append(repeat)
        return False, items

    async def _wait_audio_event(self, timeout: float) -> None:
        """Waits briefly for voice-path arrival (chunk, flush, interrupt, close)."""
        if self._audio_event is None:
            self._audio_event = asyncio.Event()
        event = self._audio_event
        event.clear()
        if self._closed or self._audio_out:
            return
        # Re-check after clearing so an arrival between the caller's
        # check and the clear is not lost; the caller rechecks state on
        # every wake and pokes at least once per interval regardless.
        if self._audio_out:
            event.set()
            return
        _t0 = time.monotonic()
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except TimeoutError:
            pass

    def _interrupt_local(self) -> None:
        """Drops all queued and partial audio locally. The engine interrupt is separate."""
        # atomically drop unsubmitted feeder work (event-loop
        # thread); the epoch bump below invalidates anything in flight.
        queue = self._feed_queue
        if queue is not None:
            while not queue.empty():
                try:
                    discarded = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if discarded[0] == "flush":
                    # Release any flush barrier waiter (the feeder design review):
                    # a discarded flush must never wedge _flush_segment.
                    discarded[2].set()
        self._epoch += 1
        self._closing_drain_pending = True
        # A reply flushed before this interrupt has its cross-fade tail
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
        self._resync_chunk_counters()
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
            self._closing_expected = True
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
        was already handed to the engine before the interruption. Feeds the
        feeder task has not yet submitted sit in its queue, which
        `_interrupt_local` clears atomically here (and the epoch bump
        discards any survivor), so no stale feed can land after this
        interrupt; unsubmitted work is dropped, never reordered. Must be
        called on the event-loop thread: it mutates iterator state
        synchronously with no lock, so calling it from another thread
        races the iterator.
        """
        if self._closed:
            return
        self._interrupt_local()
        future = self._executor.submit(
            self._engine.interrupt, self._interrupt_serial()
        )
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

    def _emit_playback_scheduled(
        self,
        segment: _SegmentState,
        frame,
        *,
        audio_rate: int | None = None,
        audio_len: int | None = None,
    ) -> None:
        """Emits `playback_scheduled` for one yielded speech frame.

        Anchors the segment at its first yielded speech frame. Must be
        called before `heard_frames` is incremented for this frame, so
        `heard_frames` is the 0-based frame index within the segment.
        Play times are clamped non-decreasing within the segment.
        """
        # Presented-audio time is by chunk index from the anchor, not
        # the emit wall time: with the voice presenting on its own path
        # ahead of (or behind) its pictures, emit wall times jitter by
        # whole frame periods at the segment head, while the presented
        # audio position advances exactly one chunk period per frame.
        if segment.schedule_anchor_epoch_ms is None:
            segment.schedule_anchor_epoch_ms = int(time.time() * 1000)
            segment.schedule_anchor_mono_s = time.monotonic()
        play_at_ms = (
            segment.schedule_anchor_epoch_ms
            + segment.heard_frames * int(round(FRAME_SECONDS * 1000))
            + PRESENTATION_AUDIO_HOLD_MS
            - self._config.play_at_lead_ms
        )
        if segment.last_play_at_ms is not None and play_at_ms < segment.last_play_at_ms:
            play_at_ms = segment.last_play_at_ms
        if (
            self._schedule_floor_ms is not None
            and play_at_ms <= self._schedule_floor_ms
        ):
            # Attribution switched segments mid-reply (implicit head
            # segment handing over to the producer): the new segment's
            # index anchor would step the schedule backwards. Keep the
            # customer schedule monotonic across segments.
            play_at_ms = self._schedule_floor_ms + int(round(FRAME_SECONDS * 1000))
        self._schedule_floor_ms = play_at_ms
        segment.last_play_at_ms = play_at_ms
        self.stats["scheduled_frames"] += 1
        self.emit(
            "playback_scheduled",
            PlaybackScheduledEvent(
                play_at_ms=play_at_ms,
                segment_seq=segment.seq,
                frame_index=segment.heard_frames,
                sample_rate=frame.audio_rate if audio_rate is None else audio_rate,
                samples_per_frame=len(frame.audio) if audio_len is None else audio_len,
            ),
        )

    def _emit_playback_finished(
        self, segment: _SegmentState | None, interrupted: bool
    ) -> None:
        """Emits `playback_finished` once per started segment."""
        if segment is None or not segment.started:
            return
        log.info(
            "lingospeak reply seg=%d draw_avg_ms=%.2f draw_frames=%d late_input=%d min_queue=%s",
            segment.seq,
            segment.draw_s * 1000.0 / segment.draw_frames
            if segment.draw_frames
            else 0.0,
            segment.draw_frames,
            segment.late_waits,
            segment.min_queue if segment.min_queue is not None else -1,
        )
        position_ms = (
            segment.finished_ms
            if segment.finished_ms is not None
            else int(round(segment.heard_frames * FRAME_SECONDS * 1000))
        )
        self.stats["last_heard_ms"] = position_ms
        self.emit(
            "playback_finished",
            PlaybackFinishedEvent(
                playback_position=position_ms / 1000.0, interrupted=interrupted
            ),
        )

    async def _lease_stop_pending_end(self) -> _SegmentState | None:
        """Stops locally for a dead lease and returns the segment owed an end."""
        self.stats["lease_stops"] += 1
        segment = self._yield_segment()
        was_segment_open = segment is not None and (
            self._producer_segment is not None
            or any(s.flushed for s in self._segments)
        )
        self._interrupt_local()
        future = self._executor.submit(
            self._engine.interrupt, self._interrupt_serial()
        )
        future.add_done_callback(_log_future_error)
        if self.metering is not None:
            self.metering.flush(final=True)
        return segment if was_segment_open else None

    async def aclose(self) -> None:
        """Closes the engine and its executor thread. Safe to call more than once."""
        if self._closed:
            return
        self._closed = True
        self._closing_tail.clear()
        sender = getattr(self, "_schedule_sender", None)
        if sender is not None:
            sender.close()
        self._queue.clear()
        self._pending.clear()
        self._resync_chunk_counters()
        self._release_feed_credit()
        if self._tap is not None:
            self._tap.close()
        try:
            if self.metering is not None:
                try:
                    await self.metering.aclose()
                except Exception as exc:
                    log.warning("hosted metering close failed: %s", exc)
            task = self._topup_task
            self._topup_task = None
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            feeder = self._feeder_task
            self._feeder_task = None
            if feeder is not None and not feeder.done():
                feeder.cancel()
                await asyncio.gather(feeder, return_exceptions=True)
            await self._run_engine(self._engine.close)
        finally:
            self._executor.shutdown(wait=True)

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
            _draw_t0 = time.monotonic()
            frames = await self._run_engine(self._engine.pump_frames)
            self._draw_pending_s += time.monotonic() - _draw_t0
            self._draw_pending_n += sum(
                1 for f in frames if not getattr(f, "idle", False)
            )
        idle = None
        if self._pre_warm_idle is not None:
            idle = self._pre_warm_idle
            self._pre_warm_idle = None
            return frames, idle
        try:
            idle = await self._run_engine(
                self._engine.idle_frame, self._idle_serial()
            )
        except EngineError as exc:
            # Warmth only: a failed warmup idle draw must not count
            # toward the fatal budget or kill a session whose pump
            # path works. A genuinely broken idle path fails again,
            # counted, at its first loop draw.
            log.debug("lingospeak warmup idle draw failed: %s", exc)
        return frames, idle

    async def _generate_loop(self) -> AsyncIterator[rtc.VideoFrame | rtc.AudioFrame | AudioSegmentEnd]:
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
                # (prod never-resume jobs, 2026-12-18: first draws took
                # seconds and the lease ended before presentation
                # recovered). The synchronizer clock starts at the
                # first captured frame, so paying both draws here keeps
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
                if warmed_idle is not None:
                    # Seed the cover picture: paced repeats before the
                    # first yielded frame (pre-roll, late input) hold
                    # this rest picture instead of having nothing to show.
                    self._cached_idle_frame = (
                        warmed_idle.bgra,
                        warmed_idle.width,
                        warmed_idle.height,
                    )
                    self._cached_idle_time = time.monotonic()
                if frames and epoch == self._epoch:
                    self._queue_pumped(frames)
        idle_failures = 0
        while not self._closed:
            self._top_up_queue()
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
                interrupted = segment.end_interrupted
                self._out_resampler = None
                self._out_rate = None
                self._emit_playback_finished(segment, interrupted)
                self._submit_pending_state()
                yield AudioSegmentEnd(interrupted=interrupted)
                if self._fatal:
                    await self._finish_fatal()
                    return
                # Drain after the segment end, not before it: the runner
                # drops held video and clears its queues at an interrupted
                # end, so closing frames yielded before the end would be
                # truncated there (the presented fade cut to rest). After
                # the end they present in full before the next idle frame.
                if interrupted and self._closing_drain_pending:
                    async for closing_frame in self._drain_closing_frames():
                        if self._tap is not None:
                            self._tap.video(
                                closing_frame, idle=False, segment_seq=segment.seq
                            )
                        yield closing_frame
                if self._closing_lease_stopped:
                    return
                continue
            if self._fatal and not self._queue and not self._pending:
                unended = [s for s in self._segments if not s.end_pending]
                if unended:
                    # A background poke can exhaust the error budget
                    # without the inline-pump clear that marks segments
                    # interrupted; mark them here so the segment-end
                    # block above yields each one's interrupted end
                    # before the fatal finish.
                    for pending_segment in unended:
                        pending_segment.end_pending = True
                        pending_segment.end_interrupted = True
                        pending_segment.end_after_frame = False
                    self._resync_chunk_counters()
                    continue
                await self._finish_fatal()
                return
            if (
                self._queue
                and self._drawn_ahead_count() < POKE_TOPUP_FRAMES
                and (self._producer_segment is not None or self._segments)
            ):
                # Top up in the background and yield a queued frame now:
                # awaiting the poke inline starved presentation for the
                # whole batch draw (the presented picture repeated the
                # last frame while the engine drew).
                self._start_topup_poke()
            # Drop already-stale speech pictures in one pass, without
            # burning a pace slot per frame: the voice has moved past
            # them by more than the lag tolerance, so presenting them
            # would only trail the mouth behind the voice. A late
            # picture is skipped ONLY when a newer speech picture is
            # already queued behind it: when the head is the newest
            # speech picture available (a draw burst lands whole after
            # its voice time), presenting it late keeps the mouth on
            # speech while later draws catch up; sweeping it too hands
            # the slot to idle fallback and loses the mouth for the
            # whole burst).
            while self._queue:
                stale = self._queue[0]
                stale_chunk = getattr(stale, "_lingospeak_chunk", None)
                # non-speech lead-in/tail pictures whose chunk
                # the voice has already passed are stale too; presenting
                # them burns pace slots with no audio (voice stalls).
                passed_hold = (
                    getattr(stale, "hold", False)
                    and stale_chunk is not None
                    and stale_chunk < self._next_audio_index
                )
                if not passed_hold and not (
                    not stale.idle
                    and stale_chunk is not None
                    and stale_chunk
                    < self._next_audio_index - VIDEO_LAG_TOLERANCE_FRAMES
                ):
                    break
                if not passed_hold and not any(
                    not queued.idle
                    and (queued_chunk := getattr(queued, "_lingospeak_chunk", None))
                    is not None
                    and queued_chunk > stale_chunk
                    for queued in self._queue
                ):
                    break
                self._queue.popleft()
                if not passed_hold:
                    self.stats["frames_dropped"] += 1
                    self.stats["late_video_dropped"] += 1
                if stale.ends_reply:
                    stale_segment = self._yield_segment()
                    if stale_segment is None:
                        stale_segment = self._new_segment(
                            count_stat=False, implicit=True
                        )
                    stale_segment.ends_reply_yielded = True
                    if stale_segment.flushed:
                        stale_segment.end_pending = True
                        stale_segment.end_interrupted = False
                        stale_segment.end_after_frame = True
            if self._queue:
                head_segment = self._yield_segment()
                pre_segment = (
                    self._effective_segment(head_segment)
                    if head_segment is not None
                    else None
                )
                if (
                    pre_segment is not None
                    and pre_segment.first_chunk_index is not None
                    and self._next_audio_index == pre_segment.first_chunk_index
                    and not pre_segment.pre_roll_done
                    and not pre_segment.flushed
                    and not pre_segment.end_pending
                    and (
                        self._drawn_buffered_count() < PRE_ROLL_FRAMES
                        or self._audio_lead_count(pre_segment) < AUDIO_LEAD_FRAMES
                    )
                    and (
                        self._next_chunk_index - self._next_drawn_index > 0
                        or self._running_poke_task() is not None
                    )
                ):
                    async for _pre_item in self._pre_roll_cover(pre_segment):
                        yield _pre_item
                        if isinstance(_pre_item, AudioSegmentEnd):
                            return
                    continue
                frame = self._queue.popleft()
                # pace only at yield points below. Pacing here
                # charged stale-drop iterations a presentation slot each
                # with no yield, pushing the schedule floor ahead of the
                # wall clock and stalling voice supply by whole batches.
                self.stats["frames_yielded"] += 1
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
                _depth = len(self._queue) + len(self._pending)
                if segment.min_queue is None or _depth < segment.min_queue:
                    segment.min_queue = _depth
                # Speech accounting (started, scheduled, heard, feed
                # credit) runs where the chunk's voice is actually
                # yielded: the audio-out pop below, or the drawn-frame
                # fallback when no voice chunk matches. A chunk whose
                # voice already went out on the audio path is counted
                # there, never twice.
                chunk_index = getattr(frame, "_lingospeak_chunk", None)
                audio_already_out = (
                    not frame.idle
                    and chunk_index is not None
                    and chunk_index < self._next_audio_index
                )
                if self._debug_frames:
                    log.debug(
                        "lingospeak frame yield t=%.3f kind=%s queue=%d idle_after=%d",
                        time.monotonic(),
                        "idle"
                        if frame.idle
                        else ("ends_reply" if frame.ends_reply else "speech"),
                        len(self._queue),
                        segment.idle_after_reply_end,
                    )
                if not getattr(frame, "hold", False):
                    self._last_yielded_frame = (frame.bgra, frame.width, frame.height)
                if frame.idle or not frame.is_speech:
                    self._cached_idle_frame = (frame.bgra, frame.width, frame.height)
                    self._cached_idle_time = time.monotonic()
                if frame.idle and not segment.implicit and not segment.started:
                    # Hold an idle-fallback frame queued ahead of a real
                    # segment's first presented frame: yielding the frame
                    # itself presents video for the segment before its
                    # first audio frame and moves the segment's presented
                    # base one frame period ahead of the canonical
                    # first-pair anchoring. The frame itself is dropped,
                    # not yielded, so it takes no yielded serial and the
                    # bookkeeping above stands (its idle picture is the
                    # cover source). The pace slot has already run, so
                    # fill it with a cover repeat instead of dropping
                    # silently: each held frame otherwise burns one pace
                    # slot with no yield and stalls presentation for
                    # (held + 1) slots until the first speech pair. The
                    # voice chunk, when already fed, presents in this
                    # slot ahead of its picture (below); the repeat
                    # itself carries no audio and no heard count.
                    cached = self._cover_source()
                    if cached is None:
                        continue
                    # The voice is the master clock: if the first fed
                    # chunk is already here it presents now, ahead of
                    # its picture, and the held idle picture covers the
                    # slot - no silence is ever added inside a reply.
                    voice = self._pop_audio_out_frame(segment)
                    await self._pace()
                    if voice is not None:
                        yield voice
                    repeat_frame = self._repeat_frame(cached)
                    if self._tap is not None:
                        self._tap.video(repeat_frame, idle=True, segment_seq=None)
                    yield repeat_frame
                    continue
                # Lateness is judged against the voice before this slot's
                # chunk goes out with the picture.
                voice_index = self._next_audio_index
                audio = None
                if audio_already_out:
                    # This chunk's voice already went out on the audio
                    # path; only its picture may still be owed (and may
                    # be dropped as stale below). Its slot still carries the
                    # next due chunk: a slot without voice is silence.
                    audio = self._pop_audio_out_frame(segment)
                elif (
                    not frame.idle
                    and chunk_index is not None
                    and self._audio_out
                    and self._audio_out[0][0] == chunk_index
                    and self._audio_out_head_for(segment)
                ):
                    audio = self._pop_audio_out_frame(segment)
                elif frame.idle or not frame.is_speech:
                    # Idle/rest pictures never block the voice: present
                    # the next fed chunk with this slot if one is due.
                    audio = self._pop_audio_out_frame(segment)
                if audio is None and not frame.idle and not audio_already_out:
                    # Fallback: no matching voice chunk (helper audio
                    # only, or an attribution the voice queue does not
                    # match) - present the drawn frame's own audio with
                    # the original accounting. The voice entries this
                    # chunk supersedes are dropped unpresented, never
                    # yielded again later: a helper whose first reply
                    # frames are non-speech lead-ins shifts drawn
                    # indexes by their count, and leaving the shifted
                    # entries queued would present those chunks twice.
                    if frame.is_speech and chunk_index is not None:
                        while (
                            self._audio_out
                            and self._audio_out[0][0] <= chunk_index
                        ):
                            dropped = self._audio_out.popleft()
                            self._next_audio_index = dropped[0] + 1
                        if self._next_audio_index < chunk_index + 1:
                            self._next_audio_index = chunk_index + 1
                    if not segment.started:
                        segment.started = True
                        self._release_segment_start_gate()
                        self.emit(
                            "playback_started",
                            PlaybackStartedEvent(created_at=time.time()),
                        )
                    if not self._config.publish_audio:
                        self._emit_playback_scheduled(segment, frame)
                    segment.heard_frames += 1
                    segment.idle_after_reply_end = 0
                    self._credit_yielded += 1
                    if self._fed_ahead() < FEED_CREDIT_FRAMES:
                        self._release_feed_credit()
                    audio = self._to_audio_frame(frame)
                    if audio is not None:
                        self.stats["audio_frames_yielded"] += 1
                        self.stats["audio_samples_yielded"] += audio.samples_per_channel
                        if self._tap is not None:
                            self._tap.audio(audio, segment_seq=segment.seq)
                # Drop a late picture only when a newer speech picture
                # is already queued to take its place (same rule as the
                # head sweep above): the newest available picture
                # presents even when late, so a draw burst never hands
                # the mouth to idle fallback.
                _late_drop = (
                    not frame.idle
                    and chunk_index is not None
                    and chunk_index < voice_index - VIDEO_LAG_TOLERANCE_FRAMES
                    and any(
                        not queued.idle
                        and (queued_chunk := getattr(queued, "_lingospeak_chunk", None))
                        is not None
                        and queued_chunk > chunk_index
                        for queued in (*self._queue, *self._pending)
                    )
                )
                if audio is not None or not _late_drop:
                    await self._pace()
                if audio is not None:
                    yield audio
                if _late_drop:
                    # Late picture: the voice has already moved past
                    # this mouth shape by more than the tolerance.
                    # Drop it so the mouth catches up instead of
                    # trailing the voice for the rest of the reply.
                    self.stats["frames_dropped"] += 1
                    self.stats["late_video_dropped"] += 1
                    if frame.ends_reply:
                        segment.ends_reply_yielded = True
                        if segment.flushed:
                            segment.end_pending = True
                            segment.end_interrupted = False
                            segment.end_after_frame = True
                    continue
                if not getattr(frame, "hold", False):
                    # A hold names no delivered picture, so it never anchors.
                    self._note_yielded(frame)
                self._last_yielded_chunk = chunk_index
                self._log_frame_yield(self._yield_kind(frame), frame)
                if getattr(frame, "hold", False):
                    # Skipped picture: no picture was drawn for this slot; repeat
                    # the last presented one (this slot's voice already
                    # presented above). With no picture to hold yet the
                    # slot presents audio only.
                    cached = self._cover_source()
                    video_frame = (
                        self._repeat_frame(cached) if cached is not None else None
                    )
                else:
                    video_frame = self._to_video_frame(frame)
                if video_frame is not None:
                    if self._tap is not None:
                        self._tap.video(
                            video_frame, idle=bool(frame.idle), segment_seq=segment.seq
                        )
                    yield video_frame
                if frame.ends_reply:
                    segment.ends_reply_yielded = True
                    if segment.flushed:
                        segment.end_pending = True
                        segment.end_interrupted = False
                        segment.end_after_frame = True
                continue
            master_segment = self._yield_segment()
            if (
                master_segment is not None
                and not master_segment.end_pending
                and self._audio_out_head_for(master_segment)
            ):
                # No drawn picture is ready, but the voice chunk is:
                # audio is the master clock, so it presents now and
                # the last picture is held; late pictures are dropped
                # in the queue path once they are stale. The segment's
                # first word waits for the draw-ahead buffer first.
                pre_master = self._effective_segment(master_segment)
                if (
                    pre_master.first_chunk_index is not None
                    and self._next_audio_index == pre_master.first_chunk_index
                    and not pre_master.pre_roll_done
                    and not pre_master.flushed
                    and not pre_master.end_pending
                    and (
                        self._drawn_buffered_count() < PRE_ROLL_FRAMES
                        or self._audio_lead_count(pre_master) < AUDIO_LEAD_FRAMES
                    )
                    and (
                        self._next_chunk_index - self._next_drawn_index > 0
                        or self._running_poke_task() is not None
                    )
                ):
                    async for _pre_item in self._pre_roll_cover(pre_master):
                        yield _pre_item
                        if isinstance(_pre_item, AudioSegmentEnd):
                            return
                    continue
                stop, master_items = await self._audio_master_items(master_segment)
                for _master_item in master_items:
                    yield _master_item
                if stop:
                    return
                continue
            if self._producer_segment is not None:
                segment = self._yield_segment()
                if (
                    segment is not None
                    and segment is self._producer_segment
                    and not segment.end_pending
                    and not segment.flushed
                    and not segment.ends_reply_yielded
                    and not self._audio_out_head_for(segment)
                ):
                    # Speech itself has not arrived (no fed chunk to
                    # present): hold the last picture paced while
                    # waiting for the next arrival, flush, interrupt
                    # or close. The wait is counted separately as late
                    # input - never filled with our silence.
                    self._start_topup_poke()
                    segment.late_waits += 1
                    wait_started = time.monotonic()
                    late_cached = self._cover_source()
                    if late_cached is not None:
                        stop, late_item = await self._repeat_frame_paced(
                            late_cached, "repeat-late-input"
                        )
                        self.stats["late_input_waits"] += 1
                        self.stats["late_input_seconds"] += (
                            time.monotonic() - wait_started
                        )
                        if late_item is not None:
                            for _paired in late_item if isinstance(late_item, tuple) else (late_item,):
                                if self._tap is not None and isinstance(_paired, rtc.VideoFrame):
                                    self._tap.video(_paired, idle=True, segment_seq=None)
                                yield _paired
                        if stop:
                            return
                    else:
                        await self._wait_audio_event(
                            1.0 / self._config.fps
                            if self._config.fps > 0
                            else FRAME_SECONDS
                        )
                        self.stats["late_input_waits"] += 1
                        self.stats["late_input_seconds"] += (
                            time.monotonic() - wait_started
                        )
                    continue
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
                    # until the poke queues real frames. Repeats carry
                    # no audio: the voice presents from the fed audio
                    # path above, never waiting on this poke, and a
                    # picture drawn after its chunk's voice slot is
                    # dropped as stale in the queue path. No playback
                    # event or heard count is charged to the repeats.
                    # This cover applies mid-segment too, not only before
                    # the first frame: awaiting the poke inline there
                    # queued a second pump behind the already-running
                    # top-up poke on the single engine executor, which
                    # stalled capture for the poke's whole draw (300-850 ms
                    # behind-schedule lines on prod, 2026-12-18 sweep).
                    # A poke that lands empty still falls through to the
                    # segment-end checks and idle path below.
                    self._start_topup_poke()
                    task = self._topup_task
                    if task is not None and await self._wait_poke_lands(task):
                        if self._queue or self._pending:
                            continue
                    elif task is not None:
                        stop, item = await self._repeat_frame_paced(
                            self._cover_source(),
                            f"repeat-speech-start seg={segment.seq}",
                        )
                        if item is not None:
                            for _paired in item if isinstance(item, tuple) else (item,):
                                if self._tap is not None and isinstance(_paired, rtc.VideoFrame):
                                    self._tap.video(_paired, idle=True, segment_seq=None)
                                yield _paired
                        if stop:
                            return
                        continue
                if self._last_yielded_frame is not None:
                    # Background the poke like the cover above: an inline
                    # await here stalls capture for the whole draw when
                    # the host is slow (prod 300-850 ms lines, and worse
                    # under concurrent leases). Repeats keep the cadence
                    # until the poke lands; an empty landing still falls
                    # through to the segment-end checks below.
                    pump_task = asyncio.ensure_future(
                        self._pump_pending(reset_idle=True)
                    )
                    while not pump_task.done():
                        if await self._wait_poke_lands(pump_task):
                            break
                        stop, item = await self._repeat_frame_paced(
                            self._cover_source(),
                            "repeat-pump-wait",
                        )
                        if item is not None:
                            for _paired in item if isinstance(item, tuple) else (item,):
                                if self._tap is not None and isinstance(_paired, rtc.VideoFrame):
                                    self._tap.video(_paired, idle=True, segment_seq=None)
                                yield _paired
                        if stop:
                            return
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
                    await self._pace()
                    continue
                epoch = self._epoch
                try:
                    if self._last_yielded_frame is not None:
                        # Background the idle draw like the poke above: an
                        # inline await stalls capture for the whole draw
                        # on a slow or contended host, with nothing
                        # yielded in between (prod never-resume jobs,
                        # 2026-12-18 sweep: the first idle draws after
                        # worker start took seconds and the lease ended
                        # before the 10 s helper IO timeout could fire).
                        idle_task = asyncio.ensure_future(
                            self._run_engine(
                                self._engine.idle_frame, self._idle_serial()
                            )
                        )
                        while not idle_task.done():
                            if await self._wait_poke_lands(idle_task):
                                break
                            stop, item = await self._repeat_frame_paced(
                                self._cover_source(),
                                "repeat-idle-draw",
                            )
                            if item is not None:
                                for _paired in item if isinstance(item, tuple) else (item,):
                                    if self._tap is not None and isinstance(_paired, rtc.VideoFrame):
                                        self._tap.video(_paired, idle=True, segment_seq=None)
                                    yield _paired
                            if stop:
                                return
                        idle = await idle_task
                    else:
                        idle = await self._run_engine(
                            self._engine.idle_frame, self._idle_serial()
                        )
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
                        self._resync_chunk_counters()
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
                if segment is not None and (
                    segment.flushed or segment.ends_reply_yielded
                ):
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
                    while not pump_task.done():
                        if await self._wait_poke_lands(pump_task):
                            break
                        # A presenting or head-pending tail segment still
                        # owes its frames; repeats covering this pump
                        # carry no audio (the voice path above presents
                        # fed chunks without waiting on the pump).
                        tail_segment = self._yield_segment()
                        if (
                            tail_segment is not None
                            and (tail_segment.started or not tail_segment.implicit)
                            and not tail_segment.end_pending
                        ):
                            stop, item = await self._repeat_frame_paced(
                                self._repeat_source()
                                if tail_segment.started
                                else self._cover_source(),
                                "repeat-pump-wait",
                            )
                        else:
                            stop, item = await self._repeat_frame_paced(
                                self._cover_source(), "repeat-pump-wait"
                            )
                        if item is not None:
                            for _paired in item if isinstance(item, tuple) else (item,):
                                if self._tap is not None and isinstance(_paired, rtc.VideoFrame):
                                    self._tap.video(_paired, idle=True, segment_seq=None)
                                yield _paired
                        if stop:
                            return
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
                    stop, item = await self._repeat_frame_paced(
                        self._cover_source(), "repeat-idle"
                    )
                    if item is not None:
                        for _paired in item if isinstance(item, tuple) else (item,):
                            if self._tap is not None and isinstance(_paired, rtc.VideoFrame):
                                self._tap.video(_paired, idle=True, segment_seq=None)
                            yield _paired
                    if stop:
                        return
                    continue
            epoch = self._epoch
            try:
                if self._last_yielded_frame is not None:
                    # Background the idle draw and present paced repeats
                    # while it runs, for the same reason as the producer
                    # branch above: an inline await stalls capture for
                    # the draw's whole duration on a slow host, which at
                    # job start is every frame the caller ever sees
                    # (prod never-resume jobs, 2026-12-18 sweep).
                    idle_task = asyncio.ensure_future(
                        self._run_engine(
                            self._engine.idle_frame, self._idle_serial()
                        )
                    )
                    while not idle_task.done():
                        if await self._wait_poke_lands(idle_task):
                            break
                        # Same rule as the tail pump above: idle-draw
                        # cover repeats carry no audio; the voice path
                        # presents fed chunks without waiting on draws.
                        tail_segment = self._yield_segment()
                        if (
                            tail_segment is not None
                            and (tail_segment.started or not tail_segment.implicit)
                            and not tail_segment.end_pending
                        ):
                            stop, item = await self._repeat_frame_paced(
                                self._repeat_source()
                                if tail_segment.started
                                else self._cover_source(),
                                "repeat-idle-draw",
                            )
                        else:
                            stop, item = await self._repeat_frame_paced(
                                self._cover_source(), "repeat-idle-draw"
                            )
                        if item is not None:
                            for _paired in item if isinstance(item, tuple) else (item,):
                                if self._tap is not None and isinstance(_paired, rtc.VideoFrame):
                                    self._tap.video(_paired, idle=True, segment_seq=None)
                                yield _paired
                        if stop:
                            return
                    idle = await idle_task
                else:
                    idle = await self._run_engine(
                        self._engine.idle_frame, self._idle_serial()
                    )
            except EngineError as e:
                if getattr(self._engine, "broken", False):
                    if not self._note_engine_error(e, "idle"):
                        self._fatal = True
                        self.stats["engine_fatal"] += 1
                    await self._finish_fatal()
                    return
                idle_failures += 1
                if self._note_engine_error(e, "idle"):
                    await self._finish_fatal()
                    return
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
        instead, and the closing morph then continues from it. Frames
        yielded in the current epoch repeat as before (they present in
        order after the repeat-freeze), as does everything when no
        runner has presented a frame yet.
        """
        if (
            self._last_presented_frame is not None
            and self._last_yielded_epoch != self._epoch
        ):
            return self._last_presented_frame
        return self._last_yielded_frame

    def _cover_source(self):
        """The picture a paced repeat holds while no segment presents.

        Repeats covering a draw wait before the yield segment has
        started presenting (true silence between segments, or before
        the first segment) hold the cached idle picture when one
        exists, not the last yielded frame: the last frame of the
        previous segment is a speech pose held for the whole wait,
        mouth open in silence. Once a segment has started
        presenting, repeats keep holding the last yielded picture so
        the speech pose does not flash to rest mid-segment; their
        silence pairing is unchanged. The single engine executor is
        busy with the draw being covered, so no live idle frame can
        land during the cover; live idle frames resume the moment a
        draw lands, as before.
        """
        segment = self._yield_segment()
        if segment is not None and segment.started:
            return self._repeat_source()
        if self._cached_idle_frame is not None:
            return self._cached_idle_frame
        return self._repeat_source()

    def note_presented_frame(self, video_frame) -> None:
        """Records a video frame the runner pushed to the synchronizer.

        The runner calls this on every synchronizer push, so the serial
        and picture kept here lag the last yielded frame by exactly the
        runner hold and synchronizer queue that a clear drops: what the
        viewer last saw, which is what an anchored interrupt closes from
        and what the closing drain repeats while its poke draws. Repeat
        frames carry no serial stamp and leave both unchanged.
        """
        serial = getattr(video_frame, "_lingospeak_serial", None)
        if serial is None:
            return
        self._last_presented_serial = serial
        self._last_presented_frame = (
            video_frame.data,
            video_frame.width,
            video_frame.height,
        )

    def _yield_kind(self, frame) -> str:
        if getattr(frame, "_lingospeak_direct_idle", False):
            return "direct-idle"
        if frame.idle:
            return "idle-fallback"
        if frame.is_speech:
            return "speech"
        return "tail"

    def _log_frame_yield(self, kind: str, frame) -> None:
        """Logs one yield at INFO under the per-window rate limit.

        Carries the frame kind, handout serial, queue depths and producer
        state so a presented-order locus can be identified from the host
        log alone (no frame-kind record existed at INFO before).
        """
        now = time.monotonic()
        if now - self._yield_log_window_start >= _YIELD_LOG_WINDOW_S:
            if self._yield_log_suppressed:
                log.info(
                    "lingospeak frame yield: suppressed %d lines in the "
                    "previous %.0fs rate window",
                    self._yield_log_suppressed,
                    _YIELD_LOG_WINDOW_S,
                )
            self._yield_log_window_start = now
            self._yield_log_count = 0
            self._yield_log_suppressed = 0
        if self._yield_log_count >= _YIELD_LOG_BUDGET:
            self._yield_log_suppressed += 1
            return
        self._yield_log_count += 1
        producer = self._producer_segment
        producer_state = (
            "none"
            if producer is None
            else f"seg{producer.seq}/{'flushed' if producer.flushed else 'open'}"
        )
        log.info(
            "lingospeak frame yield kind=%s serial=%s queue=%d pending=%d producer=%s",
            kind,
            getattr(frame, "_lingospeak_serial", None),
            len(self._queue),
            len(self._pending),
            producer_state,
        )

    def _helper_anchored(
        self, min_version: tuple[int, int, int] = (0, 2, 18)
    ) -> bool:
        """Whether the connected helper supports anchoring at `min_version`."""
        version = _parse_version_tuple(
            getattr(self._engine, "helper_version", None) or ""
        )
        return version is not None and version >= min_version

    def _interrupt_serial(self) -> int | None:
        """The presented serial an interrupt sends, or None when unanchored.

        Anchored helpers close from the last picture the runner actually
        presented (its synchronizer push), or the last picture this
        generator yielded when no runner has presented yet, instead of
        the newest handed out, which presentation lags by the whole
        queue depth; that lag is what turned a clear into a pose jump in
        the diag52 captures. Older helpers get the legacy empty payload
        and keep the preserved-tail behaviour.
        """
        if not self._helper_anchored():
            return None
        if self._last_presented_serial is not None:
            return self._last_presented_serial
        return self._last_yielded_serial

    def _idle_serial(self) -> int | None:
        """The presented serial an idle draw sends, or None when unanchored.

        Helpers from 0.2.19 anchor a direct idle draw at the last picture
        presented (see `_interrupt_serial`), instead of the newest handed
        out, which presentation lags by the whole queue depth. Pokes
        send the empty payload instead: a poke's idle-fallback frame
        queues behind any speech still buffered, so it must fade from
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
        if self._draw_pending_n or self._draw_pending_s:
            _draw_segment = self._yield_segment() or self._producer_segment
            if _draw_segment is not None:
                _draw_segment.draw_s += self._draw_pending_s
                _draw_segment.draw_frames += self._draw_pending_n
            self._draw_pending_s = 0.0
            self._draw_pending_n = 0
        for frame in frames:
            if self._closing_expected:
                # Closing pictures the drain did not get belong to the
                # interrupted reply: video only, never a new segment's
                # silence or playback start.
                if frame.is_speech:
                    self._closing_expected = False
                else:
                    frame.idle = True
                    self._closing_expected = not frame.ends_reply
            if not frame.idle and getattr(frame, "_lingospeak_chunk", None) is None:
                # Non-speech lead-in frames before a reply's first speech
                # frame, and rest-tail frames past its last chunk,
                # consume no fed-chunk index: hand their indexes back
                # (lead-ins at the first speech frame, tail frames at
                # ends_reply; a quiet mid-reply frame keeps its index,
                # forgiven when the next speech frame resets the run),
                # so drawn indexes stay aligned with fed chunks.
                if frame.is_speech and not self._reply_speech_seen:
                    if not self._frames_carry_chunks():
                        self._next_drawn_index -= self._tail_run
                    self._reply_speech_seen = True
                frame._lingospeak_chunk = self._next_drawn_index
                self._next_drawn_index += 1
                if frame.is_speech:
                    self._tail_run = 0
                else:
                    self._tail_run += 1
                if frame.ends_reply:
                    if self._tail_run:
                        self._next_drawn_index -= self._tail_run
                        self._tail_run = 0
                    self._reply_speech_seen = False
        self._pending.extend(frames)
        self._top_up_queue()
        # Feeder credit: drawn index (net of lead-in/tail
        # handbacks) releases feeder headroom; counting received frames
        # would drift negative across replies and disable the cap.
        self._helper_drawn_chunks = self._next_drawn_index
        self._release_feed_credit()

    def _top_up_queue(self) -> None:
        """Moves pending frames into the yield queue up to its cap."""
        cap = max(1, self._config.max_queued_frames)
        while self._pending and len(self._queue) < cap:
            self._queue.append(self._pending.popleft())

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

    async def _drain_closing_frames(self) -> AsyncIterator[rtc.VideoFrame]:
        """Yields the engine's post-interrupt closing frames as video-only frames.

        The helper answers an interrupt with closing frames: its last
        speech picture cross-faded to the rest picture over a few
        frames, carrying silence. They sit in the engine queue until
        pumped, and nothing pumps after an interrupt until the next
        reply, so without this drain they are stranded and the first
        idle frame cuts straight from the last presented speech frame
        to the pure rest picture in one pair — a jump several times
        the normal per-frame change. The closing frames are yielded
        here, paced like idle frames and with no audio (their silence
        is no segment audio), after the interrupted segment end (the
        runner clears its queues at that end, which would truncate a
        fade yielded before it). The drain is bounded by
        `CLOSING_DRAIN_MAX_FRAMES` frames and `CLOSING_DRAIN_MAX_SECONDS`
        seconds, whichever comes first, so a misbehaving helper cannot
        delay the aftermath; anything beyond the bound, and anything
        else in a pumped batch (a reply fed during the drain), is
        queued back for the normal yield path.
        """
        deadline = time.monotonic() + CLOSING_DRAIN_MAX_SECONDS
        yielded = 0
        while self._closing_drain_pending and time.monotonic() < deadline:
            self._closing_drain_pending = False
            epoch = self._epoch
            if self._closing_tail:
                # Fade-tail frames pumped before the interrupt (see
                # _interrupt_local): present them first, in order, ahead
                # of anything the engine still hands out.
                frames = list(self._closing_tail)
                self._closing_tail.clear()
            else:
                # Awaited inline, this poke would starve capture behind
                # every executor item already queued ahead of it (the
                # anchored interrupt, an in-flight top-up draw) plus its
                # own pulls. Run it
                # as a task and present the last yielded picture paced while
                # it draws, bounded by the same drain deadline; a poke the
                # deadline beats queues its frames when it lands (tagged,
                # marked idle like deferred frames) so the fade is kept.
                poke = asyncio.ensure_future(
                    self._run_engine(
                        self._engine.pump_frames,
                        self._last_presented_serial
                        if self._helper_anchored((0, 2, 20))
                        else None,
                    )
                )
                self._closing_poke_task = poke

                def _queue_late_poke(done, _epoch=epoch) -> None:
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
                    if _epoch != self._epoch or self._closed:
                        return
                    for late_frame in late:
                        if not late_frame.is_speech:
                            late_frame.idle = True
                    self._queue_pumped(late)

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
                        or epoch != self._epoch
                        or time.monotonic() >= deadline
                    ):
                        break
                    await self._pace()
                    self.stats["idle_frames"] += 1
                    if self.metering is not None:
                        ok = self.metering.record_frame(speech=False, idle=True)
                        if not ok:
                            self._closing_lease_stopped = True
                            self.stats["lease_stops"] += 1
                            poke.add_done_callback(_queue_late_poke)
                            return
                    if self._debug_frames:
                        log.debug(
                            "lingospeak frame yield t=%.3f kind=repeat-closing",
                            time.monotonic(),
                        )
                    yield self._repeat_frame(self._repeat_source())
                if not poke.done() and self._last_yielded_frame is not None:
                    poke.add_done_callback(_queue_late_poke)
                    return
                try:
                    frames = await poke
                except EngineError as exc:
                    self._note_engine_error(exc, "closing pump")
                    return
                self._note_engine_success()
                self._tag_received(frames)
            if epoch != self._epoch:
                continue
            closing = []
            remainder = []
            for index, frame in enumerate(frames):
                if frame.is_speech or frame.idle:
                    remainder = frames[index:]
                    break
                closing.append(frame)
                if frame.ends_reply:
                    self._closing_expected = False
                    remainder = frames[index + 1:]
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
                self.stats["idle_frames"] += 1
                yielded += 1
                if self.metering is not None:
                    ok = self.metering.record_frame(speech=False, idle=True)
                    if not ok:
                        self._closing_lease_stopped = True
                        self.stats["lease_stops"] += 1
                        return
                if self._debug_frames:
                    log.debug(
                        "lingospeak frame yield t=%.3f kind=closing queue=%d",
                        time.monotonic(),
                        len(self._queue),
                    )
                self._last_yielded_frame = (frame.bgra, frame.width, frame.height)
                self._cached_idle_frame = (frame.bgra, frame.width, frame.height)
                self._cached_idle_time = time.monotonic()
                self._note_yielded(frame)
                self._log_frame_yield("closing", frame)
                yield self._to_video_frame(frame)
            if deferred or remainder:
                # Deferred closing frames belong to the closed segment:
                # mark them idle so the normal yield path presents them
                # video-only, with no playback start and no heard count
                # charged to whatever segment yields them next.
                for frame in deferred:
                    frame.idle = True
                self._queue_pumped(deferred + remainder)
            if not closing:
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
        _draw_t0 = time.monotonic()
        try:
            # Anchored poke (0.2.20+): the helper's idle fallback still
            # prefers the stall window/newest handed-out picture; the
            # serial additionally lets it jump ahead past pictures
            # presentation has passed. Older helpers get the legacy
            # empty payload.
            frames = await self._run_engine(
                self._pump_with_lag,
                self._voice_lag(),
                self._last_presented_serial
                if self._helper_anchored((0, 2, 20))
                else None,
            )
        except EngineError as exc:
            self._note_engine_error(exc, "pump")
            if clear_on_error:
                self._queue.clear()
                self._pending.clear()
                self._resync_chunk_counters()
                self._reset_feed_credit()
                for pending in self._segments:
                    pending.end_pending = True
                    pending.end_interrupted = True
                    pending.end_after_frame = False
                self._producer_segment = None
            return None
        self._note_engine_success()
        self._draw_pending_s += time.monotonic() - _draw_t0
        self._draw_pending_n += sum(
            1 for f in frames if not getattr(f, "idle", False)
        )
        # Tag before the epoch check: a batch a racing interrupt discards
        # still consumed handed-out serials on the helper side.
        self._tag_received(frames)
        if epoch != self._epoch:
            return None
        # A helper may hold a quiet stretch undrawn until it has heard well
        # past it: a poke with no reply picture widens the feed window, or
        # the narrow one would keep from it the audio it is waiting for.
        self._helper_starved = not any(not f.idle for f in frames)
        if self._helper_starved:
            self._release_feed_credit()
        if not frames:
            return False
        if reset_idle:
            segment = self._yield_segment()
            if segment is not None:
                segment.idle_after_reply_end = 0
        self._midsegment_waits = 0
        self._queue_pumped(frames)
        return True

    def _voice_lag(self) -> int | None:
        """Pictures the presented voice is past the newest picture received,
        while a segment is presenting; None otherwise."""
        segment = self._yield_segment()
        if segment is None or not segment.started or segment.first_chunk_index is None:
            return None
        return self._next_audio_index - self._next_drawn_index

    def _pump_with_lag(self, lag: int | None, presented: int | None) -> list:
        """Engine-thread poke: reports the voice lag, then pumps."""
        report = getattr(self._engine, "report_lag", None)
        if lag is not None and report is not None:
            report(lag)
        frames = batch = self._engine.pump_frames(presented)
        for _ in range(HOLD_DRAIN_MAX_POKES):
            if (
                len(batch) < HELPER_POKE_BATCH_FRAMES
                or batch[-1].ends_reply
                or not all(getattr(frame, "hold", False) for frame in batch)
            ):
                break
            batch = self._engine.pump_frames(presented)
            frames = [*frames, *batch]
        return frames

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

    async def _repeat_frame_paced(
        self, cached, kind: str, *, voice: bool = True
    ) -> tuple[bool, rtc.VideoFrame | tuple | AudioSegmentEnd | None]:
        """Paces one repeat of `cached` while an engine draw runs.

        Returns `(lease_stopped, item)`: item is the repeat VideoFrame,
        `(AudioFrame, VideoFrame)` when the reply's next voice chunk
        is due in this slot, or the interrupted AudioSegmentEnd (or
        None) when the hosted lease stopped the generator mid-repeat,
        in which case the caller yields the item if present and
        returns. Audio is the master clock: a slot inside a reply
        that carried only a picture would put silence into the voice,
        so the chunk goes out with it unless `voice` is false (before
        the first word). Callers guard on a picture existing.
        """
        await self._pace()
        segment = self._yield_segment() if voice else None
        due = (
            segment is not None
            and not segment.end_pending
            and (segment.started or segment.pre_roll_done)
            and self._audio_out_head_for(segment)
        )
        self.stats["idle_frames"] += 1
        if self.metering is not None:
            ok = self.metering.record_frame(speech=due, idle=not due)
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
        repeat = self._repeat_frame(cached)
        if due:
            self.stats["frames_yielded"] += 1
            return False, (self._pop_audio_out_frame(segment), repeat)
        return False, repeat

    def _repeat_frame(
        self, cached: tuple[bytes, int, int] | None = None
    ) -> rtc.VideoFrame:
        """A fresh video frame repeating a cached picture.

        Callers guard on the cache being set (and, for the rest cache,
        fresh) and use this only while no speech audio is owed
        presentation (before a segment's first frame, during the closing
        drain, or while an idle draw waits behind a poke), so the repeat
        carries no audio, no serial and no playback accounting.
        """
        if cached is None:
            cached = self._cached_idle_frame
        assert cached is not None
        bgra, width, height = cached
        return rtc.VideoFrame(width, height, rtc.VideoBufferType.BGRA, bgra)

    def _to_video_frame(self, frame) -> rtc.VideoFrame:
        video = rtc.VideoFrame(
            frame.width, frame.height, rtc.VideoBufferType.BGRA, frame.bgra
        )
        if not frame.idle and not frame.is_speech:
            # A rest-drawn reply frame: a cross-fade tail frame past the
            # last audible chunk, or a closing frame. Tagging it lets the
            # runner tell these apart from stale speech when a clear
            # lands after this generator already yielded them.
            setattr(video, "_lingospeak_fade_tail", True)
        serial = getattr(frame, "_lingospeak_serial", None)
        if serial is not None:
            setattr(video, "_lingospeak_serial", serial)
        return video

    def _samples_to_audio_frame(
        self, samples_in: array, rate: int, *, finish: bool
    ) -> rtc.AudioFrame:
        """Converts fed-rate samples to one published audio frame."""
        if self._out_resampler is None or rate != self._out_rate:
            self._out_resampler = Resampler(rate, self._config.audio_rate)
            self._out_rate = rate
        samples = self._out_resampler.process(samples_in)
        if finish:
            samples.extend(self._out_resampler.finish())
        data = float_to_int16_bytes(samples)
        return rtc.AudioFrame(
            data,
            self._config.audio_rate,
            self._config.audio_channels,
            len(samples),
        )

    def _to_audio_frame(self, frame) -> rtc.AudioFrame | None:
        if frame.idle:
            return None
        return self._samples_to_audio_frame(
            frame.audio, frame.audio_rate, finish=frame.ends_reply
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

    def __init__(
        self, *args, codec: str = "h264", publish_audio: bool = True, **kwargs
    ) -> None:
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
        self._held_audio_rate = 0
        self._held_audio_channels = 0
        self._cleared_tail_frames: deque = deque()
        self._sync_clear_task = None
        self._debug_frames = log.isEnabledFor(logging.DEBUG)
        self._debug_forward_counts: dict[str, int] = {
            "video_received": 0,
            "video_pushed": 0,
            "video_flushed": 0,
            "video_dropped_held": 0,
        }

    async def _forward_video(self) -> None:
        """The framework forwarding loop, with video held behind its audio.

        Audio frames go straight to the synchronizer as in 1.9.2. Video
        frames wait in a small hold queue and are pushed to the
        synchronizer only once more than the delay count is buffered, so
        each frame is presented that many frame periods after the audio
        it was paired with by the generator. A normally ended segment
        flushes the held frames before the playback-finished
        notification; an interrupted segment drops them and clears the
        synchronizer queues, so no stale speech frame presents after the
        interrupt and the next presented frame is the generator's next
        idle rest frame. In customer playback (`publish_audio=False`)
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
                if frame.interrupted:
                    self._stash_cleared_tail_frames()
                    await self._clear_synchronizer_queues()
                    self._debug_count("video_dropped_held", len(self._held_video_frames))
                    self._held_video_frames.clear()
                    self._drop_held_audio()
                    await self._flush_cleared_tail_frames()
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
                        interrupted=frame.interrupted
                        if not self._publish_audio
                        else False,
                    )
                    self._audio_playing = False
                    self._playback_position = 0.0
                    if asyncio.iscoroutine(notify_task):
                        task = asyncio.create_task(notify_task)
                        self._tasks.add(task)
                        task.add_done_callback(self._tasks.discard)
                continue

            if self._cleared_tail_frames_stash():
                # A clear landed after the segment end was already
                # processed: present the preserved fade tail before this
                # frame, so rest does not cut in ahead of it.
                await self._flush_cleared_tail_frames()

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
                    if self._playback_position == 0.0 and frame.duration > 0.0:
                        notify_task = self._audio_recv.notify_playback_started()
                        if asyncio.iscoroutine(notify_task):
                            task = asyncio.create_task(notify_task)
                            self._tasks.add(task)
                            task.add_done_callback(self._tasks.discard)
                    self._playback_position += frame.duration
                    self._audio_playing = True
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
            self._held_audio_rate != frame.sample_rate
            or self._held_audio_channels != channels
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
        await self._av_sync.push(frame)
        if self._playback_position == 0.0 and frame.duration > 0.0:
            notify_task = self._audio_recv.notify_playback_started()
            if asyncio.iscoroutine(notify_task):
                task = asyncio.create_task(notify_task)
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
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
        note = getattr(self._video_gen, "note_presented_frame", None)
        if callable(note):
            note(frame)

    async def _flush_held_video(self) -> None:
        """Pushes every held video frame to the synchronizer, in order."""
        while self._held_video_frames:
            await self._push_video_frame(self._held_video_frames.popleft())
            self._debug_count("video_flushed")

    def _cleared_tail_frames_stash(self) -> deque:
        stash = getattr(self, "_cleared_tail_frames", None)
        if stash is None:
            stash = deque()
            self._cleared_tail_frames = stash
        return stash

    def _stash_cleared_tail_frames(self) -> None:
        """Keeps yielded fade-tail frames that a clear is about to drop.

        A flushed reply's rest-drawn tail frames are not stale speech:
        they are the cross-fade to the rest picture, already yielded by
        the generator into this runner's hold queue or the
        synchronizer's queue, so the generator-side preservation in
        `_interrupt_local` cannot see them. Stale speech frames are
        still dropped; only frames the generator tagged as fade tail
        are kept, in presentation order (synchronizer queue first,
        then the hold queue), to be pushed back after the clear.
        """
        # An anchored helper (0.2.18+) closes from the last yielded picture
        # itself, so the preserved tail would only reintroduce the
        # queue-lag jump it was kept to avoid; drop it with the rest.
        anchored = getattr(self._video_gen, "_helper_anchored", None)
        if callable(anchored) and anchored():
            return
        stash = self._cleared_tail_frames_stash()
        seen = {id(frame) for frame in stash}
        queue = getattr(self._av_sync, "_video_queue", None)
        pending = getattr(queue, "_queue", None)
        if pending is not None:
            for item in list(pending):
                frame = item[0] if isinstance(item, tuple) else item
                if getattr(frame, "_lingospeak_fade_tail", False) and id(frame) not in seen:
                    stash.append(frame)
                    seen.add(id(frame))
        for frame in list(self._held_video_frames):
            if getattr(frame, "_lingospeak_fade_tail", False) and id(frame) not in seen:
                stash.append(frame)
                seen.add(id(frame))

    async def _flush_cleared_tail_frames(self) -> None:
        """Pushes the preserved fade tail to the synchronizer, in order.

        Waits for a pending synchronizer clear first: that clear drains
        the synchronizer queue, so pushing ahead of it would drop the
        tail it is meant to present.
        """
        stash = self._cleared_tail_frames_stash()
        if not stash:
            return
        clear_task = getattr(self, "_sync_clear_task", None)
        if clear_task is not None and not clear_task.done():
            await clear_task
        frames = list(stash)
        stash.clear()
        for frame in frames:
            await self._push_video_frame(frame)
            self._debug_count("video_pushed")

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
                "video_dropped_held": 0,
            }
        counts[key] = counts.get(key, 0) + delta

    async def _clear_synchronizer_queues(self) -> None:
        """Clears queued synchronizer frames so stale speech never presents after an interrupt.

        The framework clear drops generator frames only; frames already
        pushed to the synchronizer would otherwise present after the
        clear. Clearing here makes the next presented frame the
        generator's next idle rest frame.
        """
        clear_queue = getattr(self._av_sync, "clear_queue", None)
        if clear_queue is not None:
            await clear_queue()

    def _on_clear_buffer(self) -> None:
        """Drops held video, clears synchronizer queues, then the framework step."""
        self._stash_cleared_tail_frames()
        self._debug_count("video_dropped_held", len(self._held_video_frames))
        self._held_video_frames.clear()
        self._drop_held_audio()
        clear_task = asyncio.create_task(self._clear_synchronizer_queues())
        self._sync_clear_task = clear_task
        self._tasks.add(clear_task)
        clear_task.add_done_callback(self._tasks.discard)
        super()._on_clear_buffer()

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
                audio_track = rtc.LocalAudioTrack.create_audio_track("avatar_audio", self._audio_source)
                audio_options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
                self._audio_publication = await self._room.local_participant.publish_track(
                    audio_track, audio_options
                )
                await self._audio_publication.wait_for_subscription()

            video_track = rtc.LocalVideoTrack.create_video_track("avatar_video", self._video_source)
            codec = rtc.VideoCodec.H264 if self._codec_name == "h264" else rtc.VideoCodec.VP8
            encoding = _video_encoding_from_env(self._options.video_fps)
            degradation_preference = _video_degradation_preference_from_env()
            publish_kwargs = {}
            if degradation_preference is not None:
                publish_kwargs["degradation_preference"] = degradation_preference
            video_options = rtc.TrackPublishOptions(
                source=rtc.TrackSource.SOURCE_CAMERA,
                simulcast=False,
                video_codec=codec,
                video_encoding=encoding,
                **publish_kwargs,
            )
            log.info(
                "avatar video encoding max_bitrate=%s max_framerate=%s "
                "degradation_preference=%s",
                encoding.max_bitrate,
                encoding.max_framerate,
                degradation_preference.name
                if degradation_preference is not None
                else "default",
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
    local_identity = getattr(
        getattr(room, "local_participant", None), "identity", None
    )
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
    remotes = (
        list(remote_participants.values())
        if isinstance(remote_participants, Mapping)
        else []
    )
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
                "lingospeak playback_scheduled queue full: dropped "
                "segment_seq=%s frame_index=%s",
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

    def enqueue_playback_finished(
        self, playback_position: float, interrupted: bool
    ) -> bool:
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
                "lingospeak playback_scheduled segment_seq=%s frame_index=%s "
                "to %s dropped: %s",
                event.segment_seq,
                event.frame_index,
                self._config.sender_identity,
                exc,
            )
            return
        if result != "ok":
            log.debug(
                "lingospeak playback_scheduled segment_seq=%s frame_index=%s "
                "to %s rejected",
                event.segment_seq,
                event.frame_index,
                self._config.sender_identity,
            )

    async def _send_finished(
        self, playback_position: float, interrupted: bool
    ) -> None:
        payload = json.dumps(
            {
                "playback_position": playback_position,
                "interrupted": interrupted,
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
                    "lingospeak playback_finished to %s retrying after "
                    "attempt %s failed: %s",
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

    def notify_playback_finished(
        self, playback_position: float, interrupted: bool
    ) -> None:
        sender = self._playback_schedule_sender
        if sender is not None and sender.enqueue_playback_finished(
            playback_position, interrupted
        ):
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
                    samples_per_channel=int(
                        math.ceil(sample_rate * self._frame_size_ms / 1000)
                    ),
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
) -> tuple[AvatarRunner, DataStreamAudioReceiver, LingospeakVideoGenerator]:
    """Assembles the receiver, generator, RPC registrations, and runner.

    A pre-created `generator` (built off-loop while the room connected)
    is used as-is and `engine` is ignored; otherwise the generator is
    created here from `engine`."""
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
        generator = LingospeakVideoGenerator(
            config, engine=engine, on_engine_fatal=on_engine_fatal
        )
    _register_set_state_rpc(room, config, generator)
    if (
        schedule_rpc
        and not config.publish_audio
        and config.sender_identity
        != getattr(room.local_participant, "identity", None)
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
    _playback_scheduled_dispatchers: dict[
        rtc.Room, Callable[[rtc.RpcInvocationData], str]
    ] = {}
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
                if position != float(raw_position):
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
                    "playback scheduled callback cancelled for segment_seq=%s "
                    "frame_index=%s: %s",
                    segment_seq,
                    frame_index,
                    exc,
                )
            except Exception as exc:
                log.warning(
                    "playback scheduled callback failed for segment_seq=%s "
                    "frame_index=%s: %s",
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
        if any(
            registered is room
            for registered, _identity in cls._playback_scheduled_handlers
        ):
            return
        if cls._playback_scheduled_dispatchers.pop(room, None) is None:
            return
        if not unregister:
            return
        unregister_rpc = getattr(
            room.local_participant, "unregister_rpc_method", None
        )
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
        if dispatcher is not None and rpc_handlers.get(
            RPC_PLAYBACK_SCHEDULED
        ) is dispatcher:
            return
        if dispatcher is None:

            def _new_dispatcher(data, _room=room):
                if routed := cls._playback_scheduled_handlers.get(
                    (_room, data.caller_identity)
                ):
                    return routed(data)
                log.warning(
                    "playback scheduled event received from unexpected participant: %s",
                    getattr(data, "caller_identity", None),
                )
                return "reject"

            dispatcher = _new_dispatcher
            cls._playback_scheduled_dispatchers[room] = dispatcher
        room.local_participant.register_rpc_method(
            RPC_PLAYBACK_SCHEDULED, dispatcher
        )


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

    def __init__(
        self, config: LingospeakAvatarConfig | None = None, **config_kwargs: Any
    ) -> None:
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
            disconnect_handler = getattr(
                output, "_schedule_room_disconnect_handler", None
            )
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
        self._agent_state = (
            getattr(agent_session, "agent_state", "initializing") or "initializing"
        )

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

    async def push_pcm(self, samples: PcmSamples, sample_rate: int, *, num_channels: int = 1) -> None:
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
        self._config = _bind_agents_sender(
            self._config, room.local_participant.identity
        )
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
        failure: Exception | None = None
        if runner is not None:
            try:
                await runner.aclose()
            except Exception as exc:
                if failure is None:
                    failure = exc
        if generator is not None:
            try:
                await generator.aclose()
            except Exception as exc:
                if failure is None:
                    failure = exc
        if worker_room is not None and worker_room.isconnected():
            try:
                await worker_room.disconnect()
            except Exception as exc:
                if failure is None:
                    failure = exc
        if failure is not None:
            raise failure


class AvatarWorker(
    rtc.EventEmitter[
        Literal["playback_started", "playback_finished", "playback_scheduled"]
    ]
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

    def __init__(
        self, config: LingospeakAvatarConfig | None = None, **config_kwargs: Any
    ) -> None:
        """Takes a ready `LingospeakAvatarConfig`, or builds one from
        keyword arguments when `config` is omitted. Keyword arguments are
        ignored when `config` is given."""
        super().__init__()
        self._config = config if config is not None else LingospeakAvatarConfig(**config_kwargs)
        self._room: rtc.Room | None = None
        self._runner: AvatarRunner | None = None
        self._generator: LingospeakVideoGenerator | None = None
        self._receiver: DataStreamAudioReceiver | None = None
        self._disconnected: asyncio.Event | None = None
        self._started = False
        self._caller_presence_handlers: list = []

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
        generator_task = _start_generator_creation(
            self._config,
            engine=engine,
            on_engine_fatal=self._handle_generator_fatal,
        )
        try:
            await _connect_worker_room(room, resolved_url, resolved_token, self._config)
            await _publish_served_by_attributes(room, self._config)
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
                )
            _forward_playback_events(self._generator, self)
            self._caller_presence_handlers = _wire_caller_presence(
                room, self._config, self._generator.metering
            )
            await self._runner.start()
            self._started = True
        except BaseException:
            if self._generator is None:
                await _discard_generator_task(generator_task)
            await self.aclose()
            raise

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

    async def push_pcm(self, samples: PcmSamples, sample_rate: int, *, num_channels: int = 1) -> None:
        """Feeds raw PCM to the started worker. See `LingospeakVideoGenerator.push_pcm`.

        Raises `RuntimeError` before `start()`."""
        if self._generator is None:
            raise RuntimeError("AvatarWorker is not started: call start() before push_pcm")
        await self._generator.push_pcm(samples, sample_rate, num_channels=num_channels)

    async def flush_segment(self) -> None:
        """Ends the current PCM reply segment. See `LingospeakVideoGenerator.flush_segment`.

        Raises `RuntimeError` before `start()`."""
        if self._generator is None:
            raise RuntimeError(
                "AvatarWorker is not started: call start() before flush_segment"
            )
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
        room, self._room = self._room, None
        self._started = False
        failure: Exception | None = None
        if runner is not None:
            try:
                await runner.aclose()
            except Exception as exc:
                if failure is None:
                    failure = exc
        if generator is not None:
            try:
                await generator.aclose()
            except Exception as exc:
                if failure is None:
                    failure = exc
        if room is not None and room.isconnected():
            try:
                await room.disconnect()
            except Exception as exc:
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
