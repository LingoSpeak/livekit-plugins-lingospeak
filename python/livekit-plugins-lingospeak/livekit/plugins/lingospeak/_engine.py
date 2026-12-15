"""The subprocess engine client: length-prefixed PCM in, frames out, over stdio.

The wire protocol is implemented by the `lingospeak-avatar-helper` binary in the
lingospeak-runtime repository (`crates/lingospeak-avatar/src/bin/lingospeak-avatar-helper.rs`
is the normative description). This module is its only Python mirror: one kind byte, a
little-endian `u32` payload length, then the payload. Feed, flush and interrupt are
fire-and-forget commands; a poke command is answered with zero or more frame messages, an
optional engine-error message, and one batch-end message, so a caller never waits on a
half-written batch.
"""

from __future__ import annotations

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
CMD_SHUTDOWN = 11

STATE_IDLE = 0
STATE_LISTENING = 1
STATE_THINKING = 2

MSG_FRAME = 7
MSG_BATCH_END = 8
MSG_ENGINE_ERROR = 9
MSG_READY = 10

FLAG_SPEECH = 1
FLAG_ENDS_REPLY = 2
FLAG_IDLE = 4

_FRAME_HEADER = struct.Struct("<IIIIB")
_HEADER = struct.Struct("<BI")


class EngineError(RuntimeError):
    """The helper reported an engine failure, or died while a command was in flight."""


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


class Engine(Protocol):
    """What the video generator needs from an engine, real helper or test fake alike."""

    def feed(self, samples: array, sample_rate: int) -> None: ...

    def flush_tail(self) -> None: ...

    def interrupt(self) -> None: ...

    def pump_frames(self) -> list[EngineFrame]: ...

    def idle_frame(self) -> EngineFrame: ...

    def set_state(self, state_code: int) -> None: ...

    def close(self) -> None: ...


def _parse_frame(payload: bytes) -> EngineFrame:
    width, height, audio_rate, count, flags = _FRAME_HEADER.unpack_from(payload, 0)
    offset = _FRAME_HEADER.size
    bgra = payload[offset : offset + width * height * 4]
    audio = array("f")
    audio.frombytes(payload[offset + width * height * 4 :])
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


class SubprocessEngine:
    """Owns one helper process. Every operation is serialized on one lock.

    The helper is the only thread that touches the Rust engine, which is exactly the
    confinement the cooperative engine wants: the Python side may call feed, flush,
    interrupt and pump from different threads (the generator serializes them onto one
    executor thread), and each call is a short pipe write or one bounded batch read.
    """

    def __init__(
        self,
        binary: str | Path,
        package: str | Path,
        encoder_resource: str | Path | None = None,
        *,
        startup_timeout: float = 60.0,
    ) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self._stderr_lines: deque[str] = deque(maxlen=50)
        args = [str(binary), "--package", str(package)]
        if encoder_resource is not None:
            args += ["--encoder-resource", str(encoder_resource)]
        try:
            self._proc = subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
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
            kind, _payload = self._read_message()
        except EngineError as e:
            raise EngineError(f"the helper exited before ready: {e}") from e
        if kind != MSG_READY:
            raise EngineError(f"the helper sent an unexpected first message (kind {kind})")

    def _drain_stderr(self) -> None:
        assert self._proc.stderr is not None
        for line in self._proc.stderr:
            self._stderr_lines.append(line.decode("utf-8", "replace").strip())

    def _stderr_tail(self) -> str:
        return "\n".join(list(self._stderr_lines)[-5:])

    def _read_message(self) -> tuple[int, bytes]:
        kind, length = _HEADER.unpack(self._read_exact(_HEADER.size))
        return kind, self._read_exact(length) if length else b""

    def _read_exact(self, count: int) -> bytes:
        assert self._proc.stdout is not None
        buffer = bytearray(count)
        view = memoryview(buffer)
        filled = 0
        while filled < count:
            chunk = self._proc.stdout.read(count - filled)
            if not chunk:
                tail = self._stderr_tail()
                suffix = f": {tail}" if tail else ""
                raise EngineError(f"the helper exited unexpectedly (EOF){suffix}")
            view[filled : filled + len(chunk)] = chunk
            filled += len(chunk)
        return bytes(buffer)

    def _write_message(self, kind: int, payload: bytes = b"") -> None:
        if self._closed:
            raise EngineError("the engine is closed")
        if self._proc.poll() is not None:
            tail = self._stderr_tail()
            suffix = f": {tail}" if tail else ""
            raise EngineError(f"the helper is not running (exit {self._proc.returncode}){suffix}")
        assert self._proc.stdin is not None
        try:
            self._proc.stdin.write(_HEADER.pack(kind, len(payload)) + payload)
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as e:
            raise EngineError(f"writing to the helper failed: {e}") from e

    def feed(self, samples: array, sample_rate: int) -> None:
        """Feeds mono float32 samples at their own rate to the current reply."""
        data = array("f", samples)
        if sys.byteorder == "big":
            data.byteswap()
        payload = struct.pack("<II", sample_rate, len(data)) + data.tobytes()
        with self._lock:
            self._write_message(CMD_FEED, payload)

    def flush_tail(self) -> None:
        with self._lock:
            self._write_message(CMD_FLUSH)

    def interrupt(self) -> None:
        with self._lock:
            self._write_message(CMD_INTERRUPT)

    def pump_frames(self) -> list[EngineFrame]:
        """Pokes the engine until it has nothing drawn, and returns every frame drawn."""
        with self._lock:
            self._write_message(CMD_POKE)
            frames: list[EngineFrame] = []
            error: str | None = None
            while True:
                kind, payload = self._read_message()
                if kind == MSG_BATCH_END:
                    break
                if kind == MSG_FRAME:
                    frames.append(_parse_frame(payload))
                elif kind == MSG_ENGINE_ERROR:
                    error = payload.decode("utf-8", "replace")
                else:
                    raise EngineError(f"the helper sent an unexpected message (kind {kind})")
            if error is not None:
                raise EngineError(error)
            return frames

    def idle_frame(self) -> EngineFrame:
        """Draws one idle frame (the avatar at rest, from the package alone)."""
        with self._lock:
            self._write_message(CMD_IDLE)
            frame: EngineFrame | None = None
            error: str | None = None
            while True:
                kind, payload = self._read_message()
                if kind == MSG_BATCH_END:
                    break
                if kind == MSG_FRAME:
                    frame = _parse_frame(payload)
                elif kind == MSG_ENGINE_ERROR:
                    error = payload.decode("utf-8", "replace")
                else:
                    raise EngineError(f"the helper sent an unexpected message (kind {kind})")
            if error is not None:
                raise EngineError(error)
            if frame is None:
                raise EngineError("the helper sent no idle frame")
            return frame

    def set_state(self, state_code: int) -> None:
        """Sends the avatar state (idle, listening, or thinking) as one u8 byte."""
        if state_code not in (STATE_IDLE, STATE_LISTENING, STATE_THINKING):
            raise ValueError(f"unknown avatar state code: {state_code!r}")
        with self._lock:
            self._write_message(CMD_STATE, bytes([state_code]))

    def close(self) -> None:
        """Shuts the helper down deterministically. Safe to call more than once."""
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        try:
            if proc.poll() is None:
                try:
                    assert proc.stdin is not None
                    proc.stdin.write(_HEADER.pack(CMD_SHUTDOWN, 0))
                    proc.stdin.flush()
                except (BrokenPipeError, OSError):
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=3)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            self._stderr_thread.join(timeout=2)
