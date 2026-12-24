"""The subprocess engine client: length-prefixed PCM in, frames out, over stdio.

The wire protocol is implemented by the `lingospeak-avatar-helper` binary, which
is distributed separately from this plugin. Use a helper build compatible with
this plugin version: the helper reports its version at startup, and newer
features are only used when the reported version supports them. This module is
its only Python mirror: one kind byte, a little-endian `u32` payload length, then
the payload. Feed, flush and interrupt are fire-and-forget commands; a poke
command is answered with zero or more frame messages, an optional engine-error
message, and one batch-end message, so a caller never waits on a half-written
batch.
"""

from __future__ import annotations

import json
import logging
import os
import select
import struct
import subprocess
import sys
import threading
import time
from array import array
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

CMD_FEED = 1
CMD_FLUSH = 2
CMD_INTERRUPT = 3
CMD_POKE = 4
CMD_IDLE = 5
CMD_STATE = 6
CMD_LAG = 13
CMD_SHUTDOWN = 11

log = logging.getLogger("livekit.plugins.lingospeak")

# Helper stderr forwarding bounds. The drain thread forwards each helper
# stderr line to this logger at INFO so helper decision lines (the
# avatar-anchor outcomes) reach the host process log that supervisors
# retain beside captures. Forwarding is capped per line and rate
# limited per window; overflow lines are counted and summarized once
# when the next window opens. Only decoded text is ever forwarded:
# stdout frame payload bytes never enter this path. The bounded
# stderr deque still feeds error tails exactly as before.
_HELPER_STDERR_LOG_MAX_CHARS = 512
_HELPER_STDERR_LOG_BUDGET = 60
_HELPER_STDERR_LOG_WINDOW_S = 10.0


def _cap_helper_stderr_line(text: str) -> str:
    if len(text) <= _HELPER_STDERR_LOG_MAX_CHARS:
        return text
    return text[:_HELPER_STDERR_LOG_MAX_CHARS] + "…[truncated]"


MIN_HELPER_VERSION_FOR_STATE = (0, 2, 8)
MIN_HELPER_VERSION_FOR_STATE_TEXT = "0.2.8"


def _parse_version_tuple(text) -> tuple[int, int, int] | None:
    if not isinstance(text, str):
        return None
    parts = text.strip().lstrip("v").split(".")
    if len(parts) != 3:
        return None
    try:
        return tuple(int(part) for part in parts)  # type: ignore[return-value]
    except ValueError:
        return None


def _ready_names_cap(payload: bytes, cap: str) -> bool:
    """True when the ready payload's `caps` list names `cap`."""
    try:
        parsed = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    caps = parsed.get("caps") if isinstance(parsed, dict) else None
    return isinstance(caps, list) and cap in caps


def _parse_ready_capability(payload: bytes) -> tuple[str | None, bool]:
    """Reads the helper's ready payload: UTF-8 JSON {"v": ..., "caps": [...]}.

    State support comes from `caps` containing "state" when a caps list
    is present, falling back to version >= 0.2.8. An empty or
    unparsable payload means no report: legacy mode, where state is
    never sent (an older helper treats command 6 as shutdown).
    """
    if not payload:
        return None, False
    try:
        parsed = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, False
    if not isinstance(parsed, dict):
        return None, False
    version = parsed.get("v")
    caps = parsed.get("caps")
    if isinstance(caps, list):
        return (version if isinstance(version, str) else None), "state" in caps
    parsed_version = _parse_version_tuple(version)
    return (
        version if isinstance(version, str) else None,
        parsed_version is not None and parsed_version >= MIN_HELPER_VERSION_FOR_STATE,
    )


STATE_IDLE = 0
STATE_LISTENING = 1
STATE_THINKING = 2

MSG_FRAME = 7
MSG_BATCH_END = 8
MSG_ENGINE_ERROR = 9
MSG_READY = 10
MSG_HOLD = 12

FLAG_SPEECH = 1
FLAG_ENDS_REPLY = 2
FLAG_IDLE = 4

_FRAME_HEADER = struct.Struct("<IIIIB")
_HOLD_HEADER = struct.Struct("<QIIB")
_HEADER = struct.Struct("<BI")

MAX_MESSAGE_BYTES = 64 * 1024 * 1024


class EngineError(RuntimeError):
    """The helper reported an engine failure, or died while a command was in flight."""


class _IoTimeout(EngineError):
    """An io deadline expired. The message names the phase and the actual bound."""


DEFAULT_IO_TIMEOUT = 10.0


@dataclass
class EngineFrame:
    """One frame drawn by the engine: BGRA picture plus its 40 ms of aligned reply audio."""

    bgra: bytes
    width: int
    height: int
    audio_rate: int
    audio: array
    is_speech: bool = False
    ends_reply: bool = False
    idle: bool = False
    hold: bool = False


class Engine(Protocol):
    """What the video generator needs from an engine, real helper or test fake alike.

    Implementations raise `EngineError` when the helper reports a
    failure or dies mid-command. `presented`, where taken, is the
    handed-out serial of the last frame the caller presented, or
    `None` for the legacy empty payload.
    """

    def feed(self, samples: array, sample_rate: int) -> None:
        """Feeds mono float samples at their own rate to the current reply."""
        ...

    def flush_tail(self) -> None:
        """Ends the current reply so its drawn tail can be pumped."""
        ...

    def interrupt(self, presented: int | None = None) -> None:
        """Interrupts the current reply, closing from `presented`."""
        ...

    def pump_frames(self, presented: int | None = None) -> list[EngineFrame]:
        """Pokes the engine until it has nothing drawn; returns every frame drawn."""
        ...

    def idle_frame(self, presented: int | None = None) -> EngineFrame:
        """Draws one idle frame (the avatar at rest, from the package alone)."""
        ...

    def set_state(self, state_code: int) -> None:
        """Sends the avatar state as one u8 byte (0 idle, 1 listening, 2 thinking)."""
        ...

    @property
    def broken(self) -> bool:
        """True once a failed io operation has desynchronized the helper stream."""
        ...

    def close(self) -> None:
        """Shuts the engine down. Safe to call more than once."""
        ...


def _parse_frame(payload: bytes) -> EngineFrame:
    if len(payload) < _FRAME_HEADER.size:
        raise EngineError("the helper sent a malformed frame")
    width, height, audio_rate, count, flags = _FRAME_HEADER.unpack_from(payload, 0)
    offset = _FRAME_HEADER.size
    bgra = payload[offset : offset + width * height * 4]
    audio = array("f")
    try:
        audio.frombytes(payload[offset + width * height * 4 :])
    except ValueError as exc:
        raise EngineError("the helper sent a malformed frame: partial audio sample") from exc
    if sys.byteorder == "big":
        audio.byteswap()
    if len(audio) != count or len(bgra) != width * height * 4:
        raise EngineError("the helper sent a malformed frame")
    return EngineFrame(
        bgra=bgra,
        width=width,
        height=height,
        audio_rate=audio_rate,
        audio=audio,
        is_speech=bool(flags & FLAG_SPEECH),
        ends_reply=bool(flags & FLAG_ENDS_REPLY),
        idle=bool(flags & FLAG_IDLE),
    )


def _parse_hold(payload: bytes) -> EngineFrame:
    """One hold mark (kind 12): a skipped picture slot, audio only.

    The picture is a repeat of the previous one; the slot's own audio
    rides along so the caller can present it on the sound clock (the
    fed voice queue carries the same chunk, matched by chunk index;
    this copy only backs the fallback path).
    """
    if len(payload) < _HOLD_HEADER.size:
        raise EngineError("the helper sent a malformed hold mark")
    _seq, audio_rate, count, flags = _HOLD_HEADER.unpack_from(payload, 0)
    audio = array("f")
    audio.frombytes(payload[_HOLD_HEADER.size :])
    if sys.byteorder == "big":
        audio.byteswap()
    if len(audio) != count:
        raise EngineError("the helper sent a malformed hold mark")
    return EngineFrame(
        bgra=b"",
        width=0,
        height=0,
        audio_rate=audio_rate,
        audio=audio,
        is_speech=bool(flags & FLAG_SPEECH),
        ends_reply=bool(flags & FLAG_ENDS_REPLY),
        idle=False,
        hold=True,
    )


class SubprocessEngine:
    """Owns one helper process. Every operation is serialized on one lock.

    The helper is the only thread that touches the renderer, which is exactly the
    confinement the cooperative engine wants: the Python side may call feed, flush,
    interrupt and pump from different threads (the generator serializes them onto one
    executor thread), and each call is a short pipe write or one bounded batch read.
    """

    _broken: bool = False
    _io_timeout: float = DEFAULT_IO_TIMEOUT

    def __init__(
        self,
        binary: str | Path,
        package: str | Path,
        encoder_resource: str | Path | None = None,
        *,
        startup_timeout: float = 60.0,
        io_timeout: float = DEFAULT_IO_TIMEOUT,
    ) -> None:
        """Starts the helper subprocess for `package` and waits for ready.

        `encoder_resource` is passed to the helper when given.
        `startup_timeout` (default 60.0 seconds) bounds the wait for
        the helper's ready message; `io_timeout` (default
        `DEFAULT_IO_TIMEOUT`, 10.0 seconds) bounds each later command.
        Raises `EngineError` when the binary cannot start, exits
        before ready, or does not become ready in time.
        """
        self._lock = threading.Lock()
        self._closed = False
        self._io_timeout = io_timeout
        self._broken = False
        self.helper_version: str | None = None
        self._state_supported = False
        self._skip_supported = False
        self._warned_legacy_state = False
        self._stderr_lines: deque[str] = deque(maxlen=50)
        self._stderr_log_window_start = time.monotonic()
        self._stderr_log_count = 0
        self._stderr_log_suppressed = 0
        args = [str(binary), "--package", str(package)]
        if encoder_resource is not None:
            args += ["--encoder-resource", str(encoder_resource)]
        try:
            self._proc = subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except OSError as e:
            raise EngineError(f"cannot start the helper binary {binary}: {e}") from e
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, name="lingospeak-helper-stderr", daemon=True
        )
        self._stderr_thread.start()
        try:
            self._await_ready(startup_timeout)
        except BaseException:
            self.close()
            raise

    def _await_ready(self, timeout: float) -> None:
        assert self._proc.stdout is not None
        deadline = time.monotonic() + timeout
        fd = self._proc.stdout.fileno()
        while True:
            if self._proc.poll() is not None:
                tail = self._stderr_tail()
                suffix = f": {tail}" if tail else ""
                raise EngineError(
                    f"the helper exited before ready (exit {self._proc.returncode}){suffix}"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise EngineError(f"the helper did not become ready within {timeout:.0f} s")
            readable, _, _ = select.select([fd], [], [], min(remaining, 0.5))
            if readable:
                break
        try:
            kind, payload = self._read_message(
                deadline,
                "waiting for the startup ready message from the helper",
                timeout,
            )
        except _IoTimeout:
            raise
        except EngineError as e:
            raise EngineError(f"the helper exited before ready: {e}") from e
        if kind != MSG_READY:
            raise EngineError(f"the helper sent an unexpected first message (kind {kind})")
        self.helper_version, self._state_supported = _parse_ready_capability(payload)
        self._skip_supported = _ready_names_cap(payload, "skip_ahead")

    def _drain_stderr(self) -> None:
        assert self._proc.stderr is not None
        for line in self._proc.stderr:
            text = line.decode("utf-8", "replace").strip()
            self._stderr_lines.append(text)
            if text:
                self._log_helper_stderr_line(text)

    def _log_helper_stderr_line(self, text: str) -> None:
        now = time.monotonic()
        if now - self._stderr_log_window_start >= _HELPER_STDERR_LOG_WINDOW_S:
            if self._stderr_log_suppressed:
                log.info(
                    "lingospeak helper stderr: suppressed %d lines in the "
                    "previous %.0fs rate window",
                    self._stderr_log_suppressed,
                    _HELPER_STDERR_LOG_WINDOW_S,
                )
            self._stderr_log_window_start = now
            self._stderr_log_count = 0
            self._stderr_log_suppressed = 0
        if self._stderr_log_count >= _HELPER_STDERR_LOG_BUDGET:
            self._stderr_log_suppressed += 1
            return
        self._stderr_log_count += 1
        log.info("lingospeak helper stderr: %s", _cap_helper_stderr_line(text))

    def _stderr_tail(self) -> str:
        return "\n".join(list(self._stderr_lines)[-5:])

    def _read_message(self, deadline: float, phase: str, bound: float) -> tuple[int, bytes]:
        kind, length = _HEADER.unpack(self._read_exact(_HEADER.size, deadline, phase, bound))
        if length > MAX_MESSAGE_BYTES:
            self._broken = True
            raise EngineError(
                f"the helper sent a message of {length} bytes, "
                f"over the {MAX_MESSAGE_BYTES} byte bound"
            )
        return kind, self._read_exact(length, deadline, phase, bound) if length else b""

    def _timeout_error(self, phase: str, bound: float) -> _IoTimeout:
        self._broken = True
        return _IoTimeout(f"the helper timed out after {bound:g}s {phase}")

    def _read_exact(self, count: int, deadline: float, phase: str, bound: float) -> bytes:
        assert self._proc.stdout is not None
        fd = self._proc.stdout.fileno()
        buffer = bytearray(count)
        view = memoryview(buffer)
        filled = 0
        while filled < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise self._timeout_error(phase, bound)
            readable, _, _ = select.select([fd], [], [], remaining)
            if not readable:
                raise self._timeout_error(phase, bound)
            chunk = os.read(fd, count - filled)
            if not chunk:
                self._broken = True
                tail = self._stderr_tail()
                suffix = f": {tail}" if tail else ""
                raise EngineError(f"the helper exited unexpectedly (EOF){suffix}")
            view[filled : filled + len(chunk)] = chunk
            filled += len(chunk)
        return bytes(buffer)

    def _write_message(
        self, kind: int, payload: bytes = b"", deadline: float | None = None
    ) -> float:
        if self._closed:
            raise EngineError("the engine is closed")
        if self._broken:
            raise EngineError("the helper is broken after a timed-out or failed io operation")
        if self._proc.poll() is not None:
            self._broken = True
            tail = self._stderr_tail()
            suffix = f": {tail}" if tail else ""
            raise EngineError(f"the helper is not running (exit {self._proc.returncode}){suffix}")
        assert self._proc.stdin is not None
        fd = self._proc.stdin.fileno()
        view = memoryview(_HEADER.pack(kind, len(payload)) + payload)
        if deadline is None:
            deadline = time.monotonic() + self._io_timeout
        try:
            while view:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise self._timeout_error(
                        "waiting to write to the helper", self._io_timeout
                    )
                _, writable, _ = select.select([], [fd], [], remaining)
                if not writable:
                    raise self._timeout_error(
                        "waiting to write to the helper", self._io_timeout
                    )
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short write to the helper")
                view = view[written:]
        except EngineError:
            raise
        except (BrokenPipeError, OSError) as e:
            self._broken = True
            raise EngineError(f"writing to the helper failed: {e}") from e
        return deadline

    def feed(self, samples: array, sample_rate: int) -> None:
        """Feeds mono float32 samples at their own rate to the current reply."""
        data = array("f", samples)
        if sys.byteorder == "big":
            data.byteswap()
        payload = struct.pack("<II", sample_rate, len(data)) + data.tobytes()
        with self._lock:
            self._write_message(CMD_FEED, payload)

    def flush_tail(self) -> None:
        """Ends the current reply so its drawn tail can be pumped."""
        with self._lock:
            self._write_message(CMD_FLUSH)

    def interrupt(self, presented: int | None = None) -> None:
        """Interrupts the current reply, closing from `presented` when given."""
        # An anchored interrupt carries the handed-out serial of the last
        # frame this caller actually presented (8-byte little-endian). The
        # legacy empty payload asks for the unanchored form, and helpers
        # older than 0.2.18 ignore the payload entirely.
        payload = b"" if presented is None else struct.pack("<Q", presented)
        with self._lock:
            self._write_message(CMD_INTERRUPT, payload)

    def report_lag(self, lag: int) -> None:
        """Tells a helper that supports it how many pictures the voice is past
        the newest picture received (negative while pictures are ahead), so it
        skips pictures the voice has passed instead of drawing them late."""
        if not self._skip_supported:
            return
        with self._lock:
            self._write_message(CMD_LAG, struct.pack("<q", lag))

    def pump_frames(self, presented: int | None = None) -> list[EngineFrame]:
        """Pokes the engine until it has nothing drawn, and returns every frame drawn.

        `presented` is the handed-out serial of the last frame this caller
        actually presented (8-byte little-endian), or None for the empty
        payload. An empty payload means unanchored: a poke can draw an
        idle-fallback frame, and it queues behind any speech already
        handed out, so it must fade from the newest handed-out picture,
        not the last presented one. This plugin therefore pairs with
        helper 0.2.20 or later, where an empty poke payload is
        unanchored; older helpers reuse a stale serial or ignore the
        payload.
        """
        payload = b"" if presented is None else struct.pack("<Q", presented)
        with self._lock:
            # One deadline covers the poke write plus the batch read, so a slow
            # write cannot buy a second io_timeout window for the read.
            deadline = time.monotonic() + self._io_timeout
            self._write_message(CMD_POKE, payload, deadline=deadline)
            frames: list[EngineFrame] = []
            error: str | None = None
            while True:
                kind, payload = self._read_message(
                    deadline,
                    "waiting for a response from the helper",
                    self._io_timeout,
                )
                if kind == MSG_BATCH_END:
                    break
                if kind == MSG_FRAME:
                    try:
                        frames.append(_parse_frame(payload))
                    except EngineError:
                        self._broken = True
                        raise
                elif kind == MSG_HOLD:
                    try:
                        frames.append(_parse_hold(payload))
                    except EngineError:
                        self._broken = True
                        raise
                elif kind == MSG_ENGINE_ERROR:
                    error = payload.decode("utf-8", "replace")
                else:
                    self._broken = True
                    raise EngineError(f"the helper sent an unexpected message (kind {kind})")
            if error is not None:
                raise EngineError(error)
            return frames

    def idle_frame(self, presented: int | None = None) -> EngineFrame:
        """Draws one idle frame (the avatar at rest, from the package alone).

        `presented` carries the same anchored-idle serial as `pump_frames`:
        the last presented frame's serial as 8-byte little-endian, or None
        for the legacy empty payload.
        """
        payload = b"" if presented is None else struct.pack("<Q", presented)
        with self._lock:
            # One deadline covers the idle write plus the batch read (see pump_frames).
            deadline = time.monotonic() + self._io_timeout
            self._write_message(CMD_IDLE, payload, deadline=deadline)
            frame: EngineFrame | None = None
            error: str | None = None
            while True:
                kind, payload = self._read_message(
                    deadline,
                    "waiting for a response from the helper",
                    self._io_timeout,
                )
                if kind == MSG_BATCH_END:
                    break
                if kind == MSG_FRAME:
                    try:
                        frame = _parse_frame(payload)
                    except EngineError:
                        self._broken = True
                        raise
                elif kind == MSG_ENGINE_ERROR:
                    error = payload.decode("utf-8", "replace")
                else:
                    self._broken = True
                    raise EngineError(f"the helper sent an unexpected message (kind {kind})")
            if error is not None:
                raise EngineError(error)
            if frame is None:
                raise EngineError("the helper sent no idle frame")
            return frame

    @property
    def broken(self) -> bool:
        """True once a failed io operation has desynchronized the helper stream."""
        return self._broken

    def set_state(self, state_code: int) -> None:
        """Sends the avatar state as one u8 byte, unless the helper is legacy.

        A helper with no reported state capability (empty ready payload
        or version below 0.2.8) treats command 6 as shutdown, so state
        is never sent to it: one warning names the minimum helper
        version, then this is a no-op. It must not raise, because the
        Agents auto-wiring calls it on every state change.
        """
        if state_code not in (STATE_IDLE, STATE_LISTENING, STATE_THINKING):
            raise ValueError(f"unknown avatar state code: {state_code!r}")
        if not self._state_supported:
            if not self._warned_legacy_state:
                self._warned_legacy_state = True
                log.warning(
                    "lingospeak helper %s does not report the state capability: "
                    "avatar state is disabled; upgrade the helper to "
                    ">= %s for listening state",
                    self.helper_version or "with no reported version",
                    MIN_HELPER_VERSION_FOR_STATE_TEXT,
                )
            return
        with self._lock:
            self._write_message(CMD_STATE, bytes([state_code]))

    def close(self) -> None:
        """Shuts the helper down deterministically. Safe to call more than once.

        A live helper is always terminated, even when the engine is broken: the
        shutdown write is skipped then because the stream is desynchronized, but
        the terminate and kill fallback still run. The wait ladder is bounded by
        the 1 s shutdown select, a 5 s graceful wait, a 3 s terminate wait, a 3 s
        kill wait, and the 2 s stderr join in the finally block (8 s worst case
        for a broken engine, which skips the shutdown write and graceful wait).
        """
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        try:
            if proc.poll() is None and not self._broken:
                try:
                    assert proc.stdin is not None
                    fd = proc.stdin.fileno()
                    _, writable, _ = select.select([], [fd], [], 1.0)
                    if writable:
                        if self._state_supported:
                            os.write(fd, _HEADER.pack(CMD_SHUTDOWN, 0))
                        else:
                            os.write(fd, _HEADER.pack(CMD_STATE, 0))
                except (BrokenPipeError, OSError, ValueError):
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            self._stderr_thread.join(timeout=2)
