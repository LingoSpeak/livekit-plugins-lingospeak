"""Customer playback: you play the voice, the avatar publishes video only.

Set `publish_audio=False` on `LingospeakAvatarConfig`. The avatar then
publishes video only and never publishes or captures its voice track, so
the avatar participant cannot play the voice a second time. That is the
whole double-playback guarantee: there is no second copy from the avatar
to hear. Playing the same speech twice through your own side (your
player plus another output) is still possible, so supported wiring uses
exactly one scheduled sink: your player.

In this mode the avatar emits one `playback_scheduled` event per yielded
speech frame. Each event carries `play_at_ms`, the absolute epoch
millisecond time the chunk belongs with the lip frame a subscriber sees.
It is scheduled `play_at_lead_ms` before that frame (200 ms by default),
which buys your audio path time to land with the lips. Give each chunk to
your player at its own `play_at_ms`: a time already in the past means
play immediately, never drop for lateness and never bunch catch-up. When
a segment is interrupted, `playback_finished` carries
`interrupted=True`: drop every unplayed chunk of that segment and stop
your sink. The default `AgentSession` audio output has no per-chunk
timing input and is not the supported sink in this mode.
"""

from __future__ import annotations

import asyncio
import logging
from array import array
from collections import deque
from collections.abc import AsyncIterable, Iterable
from typing import Any, Callable

from livekit import rtc
from livekit.agents.voice.io import AudioOutput, AudioOutputCapabilities

log = logging.getLogger(__name__)


async def speak_pcm_scheduled(
    avatar: Any,
    chunks: Iterable[Any] | AsyncIterable[Any],
    sample_rate: int,
    play: Callable[[array, int, int], None],
    *,
    stop: Callable[[], None] | None = None,
) -> None:
    """Pushes float mono PCM and plays each scheduled slice through `play`.

    For `push_pcm` users on a customer-mode avatar (`publish_audio=False`).
    This helper narrows the plugin contract for itself: chunks are float
    samples (`array("f")`, or any sequence `array("f", chunk)` accepts),
    mono, at one constant `sample_rate` for the segment, so scheduled
    slices can be cut from the buffered samples by `samples_per_frame`.
    Samples are buffered before each push, and `play(slice, sample_rate,
    play_at_ms)` is called per `playback_scheduled` event in order.
    `play` must be non-blocking and owns delaying the slice until
    `play_at_ms` in your own player.

    A scheduled event whose `sample_rate` differs from this helper's rate
    logs a warning and stops `play` calls for the rest of that segment.
    Slices resync from each event's `frame_index`: when a schedule event
    is lost, the gap samples are skipped so later slices keep their
    alignment, and an event beyond the buffered samples advances the
    position and plays nothing. If `playback_finished` arrives
    interrupted, buffered samples are discarded and `stop()` is called
    once if given. If the push loop raises, `stop()` is called once and
    the segment is interrupted with `clear()` before the error
    propagates, like `speak_pcm`. Cancelling this coroutine while it
    waits for `playback_finished` does the same (`stop()` once, then
    `clear()`) before the cancellation propagates. A raising `stop()` or
    `play()` is logged and never skips the cleanup or alignment that
    follows it.

    This coroutine waits for the segment's `playback_finished` before it
    returns and unregisters its handlers, so run it as a task while the
    avatar is being consumed. A started session or worker consumes its
    generator itself; a bare generator must be consumed concurrently.
    """
    buffer = array("f")
    position = 0
    seen_segment_seq: int | None = None
    segment_base = 0
    expected_index = 0
    mismatch_segment_seq: int | None = None
    stopped = False
    finished = asyncio.Event()

    def call_stop() -> None:
        nonlocal stopped
        if stop is None or stopped:
            return
        stopped = True
        try:
            stop()
        except Exception:
            log.warning("lingospeak customer playback: stop() failed", exc_info=True)

    def resync(event) -> bool:
        nonlocal position, seen_segment_seq, segment_base, expected_index
        if event.segment_seq != seen_segment_seq:
            segment_base = position if seen_segment_seq is not None else 0
            seen_segment_seq = event.segment_seq
            expected_index = 0
        if event.frame_index < expected_index:
            return False
        expected_index = event.frame_index + 1
        target = segment_base + event.frame_index * event.samples_per_frame
        if target > position:
            position = target
        return True

    def on_scheduled(event) -> None:
        nonlocal position, mismatch_segment_seq
        if not resync(event):
            return
        if event.sample_rate != sample_rate:
            if mismatch_segment_seq != event.segment_seq:
                mismatch_segment_seq = event.segment_seq
                log.warning(
                    "lingospeak customer playback: scheduled sample rate %s "
                    "does not match helper rate %s; not playing this segment",
                    event.sample_rate,
                    sample_rate,
                )
            return
        if mismatch_segment_seq == event.segment_seq:
            return
        end = position + event.samples_per_frame
        if end > len(buffer):
            return
        samples = buffer[position:end]
        position = end
        try:
            play(samples, event.sample_rate, event.play_at_ms)
        except Exception:
            log.warning(
                "lingospeak customer playback: play() failed", exc_info=True
            )

    def on_finished(event) -> None:
        nonlocal position
        try:
            if event.interrupted:
                del buffer[:]
                position = 0
                call_stop()
        finally:
            finished.set()

    avatar.on("playback_scheduled", on_scheduled)
    avatar.on("playback_finished", on_finished)
    pushed = 0
    try:
        try:
            if hasattr(chunks, "__aiter__"):
                async for chunk in chunks:
                    values = array("f", chunk)
                    buffer.extend(values)
                    pushed += len(values)
                    await avatar.push_pcm(values, sample_rate)
            else:
                for chunk in chunks:
                    values = array("f", chunk)
                    buffer.extend(values)
                    pushed += len(values)
                    await avatar.push_pcm(values, sample_rate)
            await avatar.flush_segment()
            if pushed:
                await finished.wait()
        except BaseException:
            try:
                call_stop()
            finally:
                avatar.clear()
            raise
    finally:
        avatar.off("playback_scheduled", on_scheduled)
        avatar.off("playback_finished", on_finished)


class CustomerPlaybackAudioOutput(AudioOutput):
    """Forwards frames to an inner output and plays scheduled slices itself.

    For Agents users on a customer-mode avatar (`publish_audio=False`).
    Wrap the session's audio output, set the wrapper as the session
    output, and wire the schedule to `on_playback_scheduled` exactly
    once. The session route is the primary one and works in both modes
    (in-process and sender), because the session re-emits every accepted
    schedule as its own `playback_scheduled` event:

    ```python
    inner = avatar.create_audio_output(room)
    customer = CustomerPlaybackAudioOutput(inner, play, sample_rate=24000, stop=stop_sink)
    agent_session.output.audio = customer
    avatar.on("playback_scheduled", customer.on_playback_scheduled)
    ```

    In sender mode only, `inner.on_play_at = customer.on_playback_scheduled`
    is an alternative route that bypasses the session event. Do not use
    it in avatar-session mode: there the session forwards schedules
    itself and the inner output receives none, so that assignment is
    dead and also overwrites the session forwarding callback on the
    inner output, leaving your player silent with no error. Wiring both
    routes calls `on_playback_scheduled` twice per event in sender mode.
    The inner output's `playback_started` and `playback_finished` events
    are forwarded through this output with their fields preserved, so
    session waits such as `wait_for_playout()` complete as they would on
    the inner output alone. Frames must be mono: `capture_frame` raises
    `ValueError` otherwise and forwards nothing. Frames and schedule
    events must also carry the configured `sample_rate`: a mismatched
    frame raises `ValueError` before forwarding, and a mismatched
    schedule logs one warning per segment and plays nothing for that
    segment. Samples are buffered only after the inner output accepts
    a frame, so a schedule arriving while `capture_frame` awaits the
    inner output drops that one slice with a warning; the next slice
    resyncs from its `frame_index`. Captured int16 samples
    are buffered, and each scheduled event plays the next
    `samples_per_frame` slice through `play(slice, sample_rate,
    play_at_ms)`. Played samples are deleted from the buffer as the
    schedule advances, so only unplayed samples are retained. `play`
    must be non-blocking and owns delaying until `play_at_ms`. Slices
    resync from each event's `frame_index` within its segment: when a
    schedule event is lost, the gap samples are skipped so later slices
    keep their alignment, and an event beyond the buffered samples
    advances the position and plays nothing, and a raising `play()` is
    logged without disturbing that alignment. `clear_buffer()` drops
    every buffered sample (so stale chunks cannot play), remembers the
    cleared segment so in-flight schedule events from it are dropped
    even after new audio is captured, calls `stop()` if given, and
    delegates to the inner output; a raising `stop()` is logged and
    never skips the delegation. `flush()` must be called between
    segments (the framework calls it at each segment end): it records
    where the next segment's samples begin in the buffer, and without
    it a following segment can slice from the previous segment's
    unplayed tail. `flush()` delegates to the inner output and keeps
    the buffer: scheduled tail slices still arrive after it.
    """

    def __init__(
        self,
        inner: Any,
        play: Callable[[array, int, int], None],
        *,
        sample_rate: int,
        stop: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            label="CustomerPlayback",
            capabilities=AudioOutputCapabilities(pause=False),
            next_in_chain=None,
            sample_rate=sample_rate,
        )
        self._inner = inner
        self._play = play
        self._stop = stop
        self._buffer = array("h")
        self._dropped = 0
        self._position = 0
        self._captured_end = 0
        self._segment_seq: int | None = None
        self._cleared_segment_seq: int | None = None
        self._segment_base = 0
        self._expected_index = 0
        self._boundaries: deque[int] = deque()
        self._last_boundary = 0
        self._configured_sample_rate = sample_rate
        self._mismatch_segment_seq: int | None = None
        self._capture_in_flight = 0
        register = getattr(inner, "on", None)
        if callable(register):
            register("playback_started", self._forward_playback_started)
            register("playback_finished", self._forward_playback_finished)

    def _forward_playback_started(self, event) -> None:
        self.on_playback_started(created_at=event.created_at)

    def _forward_playback_finished(self, event) -> None:
        self.on_playback_finished(
            playback_position=event.playback_position,
            interrupted=event.interrupted,
            synchronized_transcript=event.synchronized_transcript,
        )

    async def capture_frame(self, frame: rtc.AudioFrame) -> None:
        await super().capture_frame(frame)
        if frame.num_channels != 1:
            raise ValueError(
                "CustomerPlaybackAudioOutput supports mono audio only, "
                f"got {frame.num_channels} channels"
            )
        if frame.sample_rate != self._configured_sample_rate:
            raise ValueError(
                "CustomerPlaybackAudioOutput requires frames at its "
                f"configured sample rate {self._configured_sample_rate}, "
                f"got {frame.sample_rate}"
            )
        self._capture_in_flight += 1
        try:
            await self._inner.capture_frame(frame)
        finally:
            self._capture_in_flight -= 1
        samples = array("h")
        samples.frombytes(bytes(frame.data)[: frame.samples_per_channel * 2])
        self._buffer.extend(samples)
        self._captured_end += len(samples)

    def _trim_to(self, upto: int) -> None:
        available = self._dropped + len(self._buffer)
        count = min(upto, available) - self._dropped
        if count > 0:
            del self._buffer[:count]
            self._dropped += count

    def on_playback_scheduled(self, event) -> None:
        """Plays the next scheduled slice from the captured buffer."""
        if (
            self._cleared_segment_seq is not None
            and event.segment_seq <= self._cleared_segment_seq
        ):
            return
        if self._segment_seq is not None and event.segment_seq < self._segment_seq:
            return
        if event.sample_rate != self._configured_sample_rate:
            if self._mismatch_segment_seq != event.segment_seq:
                self._mismatch_segment_seq = event.segment_seq
                if self._segment_seq != event.segment_seq:
                    if self._boundaries:
                        self._segment_base = self._boundaries.popleft()
                    else:
                        self._segment_base = self._position
                    self._segment_seq = event.segment_seq
                    self._expected_index = 0
                    if self._segment_base > self._position:
                        self._position = self._segment_base
                log.warning(
                    "lingospeak customer playback: scheduled sample rate %s "
                    "does not match output rate %s; not playing this segment",
                    event.sample_rate,
                    self._configured_sample_rate,
                )
            return
        if self._mismatch_segment_seq == event.segment_seq:
            return
        if event.segment_seq != self._segment_seq:
            if self._segment_seq is None:
                self._segment_base = self._position
            elif self._boundaries:
                self._segment_base = self._boundaries.popleft()
            else:
                self._segment_base = self._position
            self._segment_seq = event.segment_seq
            self._expected_index = 0
            if self._segment_base > self._position:
                self._position = self._segment_base
        if event.frame_index < self._expected_index:
            return
        self._expected_index = event.frame_index + 1
        target = self._segment_base + event.frame_index * event.samples_per_frame
        if target > self._position:
            self._position = target
        start = self._position - self._dropped
        end = start + event.samples_per_frame
        if end > len(self._buffer):
            if self._capture_in_flight:
                log.warning(
                    "lingospeak customer playback: schedule for "
                    "segment_seq=%s frame_index=%s arrived during "
                    "capture_frame; slice dropped and the next slice "
                    "resyncs from frame_index",
                    event.segment_seq,
                    event.frame_index,
                )
            self._trim_to(self._position)
            return
        samples = self._buffer[start:end]
        self._position += event.samples_per_frame
        self._trim_to(self._position)
        try:
            self._play(samples, event.sample_rate, event.play_at_ms)
        except Exception:
            log.warning(
                "lingospeak customer playback: play() failed", exc_info=True
            )

    def flush(self) -> None:
        super().flush()
        if self._captured_end > self._last_boundary:
            self._boundaries.append(self._captured_end)
            self._last_boundary = self._captured_end
        self._inner.flush()

    def clear_buffer(self) -> None:
        try:
            if self._segment_seq is not None:
                self._cleared_segment_seq = self._segment_seq
            del self._buffer[:]
            self._dropped = 0
            self._position = 0
            self._captured_end = 0
            self._segment_seq = None
            self._segment_base = 0
            self._expected_index = 0
            self._boundaries.clear()
            self._last_boundary = 0
            if self._stop is not None:
                self._stop()
        except Exception:
            log.warning(
                "lingospeak customer playback: stop() failed", exc_info=True
            )
        finally:
            self._inner.clear_buffer()
